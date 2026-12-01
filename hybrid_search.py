"""
hybrid_search.py

Hybrid Search Engine combining Dense Vector Retrieval (Pinecone) + Exact BM25 Keyword Matching (SQLite FTS5)
via Reciprocal Rank Fusion (RRF).

Solves the exact statutory terminology challenge:
- Pinecone Dense Cosine search retrieves semantic concept matches.
- SQLite FTS5 retrieves exact statutory sections (e.g. 'Section 44AD', 'Section 68', '115BAC', 'Ind AS 109', 'SA 240').
- Reciprocal Rank Fusion (RRF) scores each document:
    RRF(d) = (w_dense / (k + rank_dense(d))) + (w_fts / (k + rank_fts(d)))
- Output candidates are passed to FlashRank / local cross-encoder for precision reranking.
"""
import os
import re
import sqlite3
import traceback
import asyncio
import structlog
from typing import List, Dict, Any, Optional, Tuple
import db

logger = structlog.get_logger("excel_ai.hybrid_search")

_fts_initialized = False

def is_toc_or_junk_chunk(doc_name: str, content: str) -> Tuple[bool, str]:
    """
    Excludes files ending '-ip.pdf', 'test.pdf', and chunks matching TOC heuristics:
    - Files ending with -ip.pdf (initial pages/prefaces)
    - File named test.pdf (temporary unit tests)
    - Dotted leaders (e.g. 'Chapter 1 ............ 1.1' or multiple lines with '.... <number>')
    - Repeated index lines ('Unit - X', 'Chapter - X', 'Part - X' or lines ending with page numbers)
    - High index line density (>45% short lines ending with page numbers)
    - Very low prose sentence density (many short lines, no standard sentences, with contents/index keywords)
    """
    d_lower = (doc_name or "").lower().strip()
    if re.search(r'[-_]ip([-_].*)?\.pdf$', d_lower) or "-ip.pdf" in d_lower or "initial_pages" in d_lower or "index" in d_lower:
        return True, "initial_pages_file"
    if "test.pdf" in d_lower:
        return True, "test_pdf_file"

    text = (content or "").strip()
    if not text or len(text) < 30:
        return True, "too_short"

    # Dotted leaders (e.g., 'Chapter 1 ........... 1.1' or '......... 45')
    if len(re.findall(r'\.{3,}\s*\d+', text)) >= 2:
        return True, "dotted_leaders"

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if len(lines) >= 3:
        index_line_count = 0
        for line in lines:
            if re.search(r'^(unit|chapter|part|module|paper|section|annexure)\s*[-:]?\s*\d+', line, re.I):
                index_line_count += 1
            elif re.search(r'\b(page|pg\.?)\s*\d+$', line, re.I) or re.search(r'\s+\d{1,4}\s*$', line):
                if len(line.split()) <= 10:
                    index_line_count += 1
        if (index_line_count / len(lines)) >= 0.45 and len(lines) >= 4:
            return True, f"index_line_density_{index_line_count}/{len(lines)}"

    words = text.split()
    if len(words) >= 35:
        sentences = [s for s in re.split(r'[.!?]\s+', text) if len(s.split()) >= 6]
        if len(sentences) <= 1 and re.search(r'\b(contents|index|table of contents|syllabus mapping)\b', text, re.I):
            return True, "contents_low_sentence_density"

    return False, ""

def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    target_path = db_path or db.get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
    conn = sqlite3.connect(target_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn

def init_fts_index(db_path: Optional[str] = None, force: bool = False):
    """Initializes the FTS5 full-text search table if not already created."""
    global _fts_initialized
    if _fts_initialized and not force:
        return

    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
                    chunk_id UNINDEXED,
                    namespace,
                    course,
                    level,
                    subject,
                    section_or_standard,
                    doc_name,
                    page_start UNINDEXED,
                    page_end UNINDEXED,
                    content,
                    tokenize = 'porter unicode61'
                );
            """)
        _fts_initialized = True
        logger.info("Initialized SQLite FTS5 table 'chunk_fts'", db_path=db_path or db.get_db_path())
    except Exception as e:
        logger.error("Error initializing FTS5 table", error=str(e))
    finally:
        conn.close()

def index_chunks(chunks: List[Dict[str, Any]], namespace: str = "", db_path: Optional[str] = None):
    """Indexes chunks into the SQLite FTS5 full-text index."""
    if not chunks:
        return
    init_fts_index(db_path)
    conn = get_connection(db_path)
    try:
        with conn:
            for c in chunks:
                chunk_id = c.get("id") or ""
                course = c.get("course") or ""
                level = c.get("level") or ""
                subject = c.get("subject") or "General"
                sec_std = c.get("section_or_standard") or c.get("section") or ""
                doc_name = c.get("doc_name") or ""
                page_start = str(c.get("page_start", ""))
                page_end = str(c.get("page_end", ""))
                content = c.get("content") or c.get("text") or ""

                # Delete existing row if chunk_id already exists to prevent duplication
                conn.execute("DELETE FROM chunk_fts WHERE chunk_id = ?", (chunk_id,))
                conn.execute(
                    """
                    INSERT INTO chunk_fts(chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (chunk_id, namespace, course, level, subject, sec_std, doc_name, page_start, page_end, content)
                )
        logger.info("Indexed chunks into FTS5", count=len(chunks), namespace=namespace)
    except Exception as e:
        logger.error("Error indexing chunks into FTS5", error=str(e))
    finally:
        conn.close()

def clean_fts_query(query: str) -> str:
    """Extracts high-signal statutory and keyword terms for FTS5 syntax."""
    # Look for exact section patterns like "Section 68", "Sec. 44AD", "Ind AS 109", "SA 240"
    sec_patterns = re.findall(r'\b(?:SECTION|SEC\.?|IND\s+AS|AS|SA|RULE)\s+[0-9]+[A-Z]*\b', query, re.IGNORECASE)
    cleaned_terms = []

    for sp in sec_patterns:
        cleaned_terms.append(f'"{sp}"')

    # Add other alphanumeric tokens (length >= 3)
    words = re.findall(r'[a-zA-Z0-9]{3,}', query)
    stop_words = {
        "what", "are", "the", "and", "for", "under", "with", "from", "explain",
        "describe", "give", "how", "can", "analyse", "analyze", "discuss", "evaluate",
        "state", "mention", "marks", "per", "their", "this", "that", "there", "some",
        "into", "been", "have", "more", "also", "about", "which", "over"
    }
    for w in words:
        w_lower = w.lower()
        if w_lower not in stop_words and not any(w_lower in sp.lower() for sp in sec_patterns):
            safe_w = re.sub(r'[^a-zA-Z0-9]', '', w)
            if len(safe_w) >= 3:
                cleaned_terms.append(f"{safe_w}*")

    if not cleaned_terms:
        fallback_words = [re.sub(r'[^a-zA-Z0-9]', '', w) for w in words if len(w) >= 3]
        return " OR ".join([f"{w}*" for w in fallback_words[:10]])

    # Combine with OR, supporting up to 20 high-signal keyword terms
    return " OR ".join(cleaned_terms[:20])

def fts_search(
    query: str,
    namespace: str = "",
    level: Optional[str] = None,
    top_k: int = 18,
    db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Performs BM25-ranked full-text keyword search in SQLite FTS5."""
    init_fts_index(db_path)
    fts_q = clean_fts_query(query)
    if not fts_q:
        return []

    conn = get_connection(db_path)
    results = []
    try:
        sql = """
            SELECT chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content,
                   bm25(chunk_fts) as rank_score
            FROM chunk_fts
            WHERE chunk_fts MATCH ?
        """
        params: List[Any] = [fts_q]
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        if level:
            sql += " AND LOWER(level) = LOWER(?)"
            params.append(level)

        sql += " ORDER BY rank_score ASC LIMIT ?"
        params.append(top_k)

        cursor = conn.execute(sql, params)
        rows = cursor.fetchall()

        for idx, row in enumerate(rows):
            doc_name = row["doc_name"] or ""
            content = row["content"] or ""
            is_junk, reason = is_toc_or_junk_chunk(doc_name, content)
            if is_junk:
                logger.debug("Excluded junk/TOC chunk from FTS", doc_name=doc_name, reason=reason)
                continue

            # bm25 rank_score in SQLite is negative where lower (more negative) is better
            raw_bm25 = float(row["rank_score"])
            norm_score = round(1.0 - (1.0 / (1.0 + max(0.0, -raw_bm25))), 4)
            page_start = row["page_start"] or ""
            page_end = row["page_end"] or ""
            page_str = f"Page {page_start}" if page_start == page_end else f"Pages {page_start}-{page_end}"

            results.append({
                "id": row["chunk_id"],
                "doc_name": doc_name,
                "section": f"{row['section_or_standard']} ({page_str})" if row["section_or_standard"] else page_str,
                "section_or_standard": row["section_or_standard"],
                "subject": row["subject"],
                "course": row["course"] if "course" in row.keys() else "",
                "level": row["level"] if "level" in row.keys() else "",
                "page_start": row["page_start"],
                "page_end": row["page_end"],
                "content": content,
                "score": norm_score,
                "fts_score": raw_bm25,
                "fts_rank": idx + 1
            })
    except Exception as e:
        logger.warning(
            "FTS search error",
            query=fts_q,
            error_type=type(e).__name__,
            error=repr(e),
            traceback=traceback.format_exc()
        )
    finally:
        conn.close()

    return results

def reciprocal_rank_fusion(
    dense_chunks: List[Dict[str, Any]],
    fts_chunks: List[Dict[str, Any]],
    k: int = 60,
    weight_dense: float = 1.0,
    weight_fts: float = 1.0
) -> List[Dict[str, Any]]:
    """
    Combines dense vector search results and BM25 keyword search results
    using Reciprocal Rank Fusion (RRF).
    """
    scores: Dict[str, float] = {}
    doc_map: Dict[str, Dict[str, Any]] = {}

    # 1. Process dense candidates
    for rank, chunk in enumerate(dense_chunks, start=1):
        cid = chunk.get("id") or chunk.get("doc_name", "") + "_" + str(rank)
        doc_map[cid] = chunk
        scores[cid] = scores.get(cid, 0.0) + weight_dense * (1.0 / (k + rank))

    # 2. Process BM25 FTS candidates
    for rank, chunk in enumerate(fts_chunks, start=1):
        cid = chunk.get("id") or chunk.get("doc_name", "") + "_fts_" + str(rank)
        if cid in doc_map:
            # Preserve existing dense score and backfill missing metadata
            doc_map[cid]["fts_score"] = chunk.get("fts_score")
            for meta_key in ("page_start", "page_end", "doc_name", "subject", "section", "section_or_standard"):
                if not doc_map[cid].get(meta_key) and chunk.get(meta_key):
                    doc_map[cid][meta_key] = chunk.get(meta_key)
        else:
            doc_map[cid] = chunk
        scores[cid] = scores.get(cid, 0.0) + weight_fts * (1.0 / (k + rank))

    # Sort all documents by fused RRF score descending
    sorted_cids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)
    merged_results = []
    for cid in sorted_cids:
        chunk = doc_map[cid]
        chunk["rrf_score"] = round(scores[cid], 5)
        # Keep highest base score for display / debugging
        if "score" not in chunk or chunk.get("score", 0.0) == 0.0:
            chunk["score"] = round(scores[cid], 4)
        merged_results.append(chunk)

    return merged_results

async def hybrid_retrieve(
    query: str,
    cloud_store,
    namespace: str = "",
    level: Optional[str] = None,
    top_k: int = 18,
    db_path: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """
    Orchestrates dense Pinecone retrieval + local BM25 FTS retrieval concurrently,
    fusing them via Reciprocal Rank Fusion (RRF).
    Guarantees that FTS candidates are preserved even if dense vector retrieval times out or hits 429.
    Tracks retrieval health and degraded status via optional meta dict.
    """
    dense_results: List[Dict[str, Any]] = []
    dense_error: Optional[Exception] = None
    fts_error: Optional[Exception] = None

    async def _fetch_dense() -> List[Dict[str, Any]]:
        nonlocal dense_error
        if not cloud_store or not cloud_store.is_ready():
            return []
        try:
            # 8.0s timeout for remote embedding + Pinecone query
            raw_dense = await asyncio.wait_for(
                cloud_store.query(
                    query_text=query,
                    namespace=namespace,
                    top_k=top_k
                ),
                timeout=8.0
            )
            filtered = []
            for c in raw_dense:
                doc_name = c.get("doc_name") or c.get("source_file") or ""
                content = c.get("content") or c.get("text") or ""
                is_junk, reason = is_toc_or_junk_chunk(doc_name, content)
                if not is_junk:
                    filtered.append(c)
                else:
                    logger.debug("Excluded junk/TOC chunk from Dense", doc_name=doc_name, reason=reason)
            return filtered
        except Exception as e:
            dense_error = e
            logger.warning(
                "Dense vector retrieval notice",
                namespace=namespace,
                error_type=type(e).__name__,
                error=repr(e)
            )
            return []

    def _fetch_fts() -> List[Dict[str, Any]]:
        nonlocal fts_error
        try:
            return fts_search(
                query=query,
                namespace=namespace,
                level=level,
                top_k=top_k,
                db_path=db_path
            )
        except Exception as e:
            fts_error = e
            logger.warning(
                "FTS retrieval error",
                error_type=type(e).__name__,
                error=repr(e),
                traceback=traceback.format_exc()
            )
            return []

    # Run dense retrieval and fast local SQLite FTS retrieval in parallel
    loop = asyncio.get_running_loop()
    dense_task = asyncio.create_task(_fetch_dense())
    fts_task = loop.run_in_executor(None, _fetch_fts)

    dense_results, fts_results = await asyncio.gather(dense_task, fts_task)

    if meta is not None:
        meta["dense_ok"] = dense_error is None
        meta["fts_ok"] = fts_error is None
        meta["dense_error"] = str(dense_error) if dense_error else None
        meta["fts_error"] = str(fts_error) if fts_error else None
        meta["dense_count"] = len(dense_results)
        meta["fts_count"] = len(fts_results)
        meta["retrieval_degraded"] = (dense_error is not None) and (len(fts_results) > 0)

    if not dense_results and not fts_results:
        return []

    if dense_results and not fts_results:
        return dense_results

    if fts_results and not dense_results:
        return fts_results

    # Reciprocal Rank Fusion
    fused_candidates = reciprocal_rank_fusion(
        dense_chunks=dense_results,
        fts_chunks=fts_results,
        k=60,
        weight_dense=1.0,
        weight_fts=1.0
    )

    logger.info("Hybrid search fused candidates",
                dense_count=len(dense_results),
                fts_count=len(fts_results),
                total_fused=len(fused_candidates))

    return fused_candidates
