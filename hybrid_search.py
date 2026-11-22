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
import structlog
from typing import List, Dict, Any, Optional
import db

logger = structlog.get_logger("excel_ai.hybrid_search")

def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    target_path = db_path or db.get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
    conn = sqlite3.connect(target_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn

def init_fts_index(db_path: Optional[str] = None):
    """Initializes the FTS5 full-text search table if not already created."""
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
                    chunk_id UNINDEXED,
                    namespace,
                    subject,
                    section_or_standard,
                    doc_name,
                    page_start UNINDEXED,
                    page_end UNINDEXED,
                    content,
                    tokenize = 'porter unicode61'
                );
            """)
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
                    INSERT INTO chunk_fts(chunk_id, namespace, subject, section_or_standard, doc_name, page_start, page_end, content)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (chunk_id, namespace, subject, sec_std, doc_name, page_start, page_end, content)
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
    stop_words = {"what", "are", "the", "and", "for", "under", "with", "from", "explain", "describe", "give", "how", "can"}
    for w in words:
        w_lower = w.lower()
        if w_lower not in stop_words and not any(w_lower in sp.lower() for sp in sec_patterns):
            cleaned_terms.append(f"{w}*")

    if not cleaned_terms:
        return query.strip().replace('"', '')

    # Combine with OR or AND
    return " OR ".join(cleaned_terms[:8])

def fts_search(
    query: str,
    namespace: str = "",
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
            SELECT chunk_id, namespace, subject, section_or_standard, doc_name, page_start, page_end, content,
                   bm25(chunk_fts) as rank_score
            FROM chunk_fts
            WHERE chunk_fts MATCH ?
        """
        params: List[Any] = [fts_q]
        if namespace:
            sql += " AND (namespace = ? OR namespace = '')"
            params.append(namespace)

        sql += " ORDER BY rank_score ASC LIMIT ?"
        params.append(top_k)

        cursor = conn.execute(sql, params)
        rows = cursor.fetchall()

        for idx, row in enumerate(rows):
            # bm25 rank_score in SQLite is negative where lower (more negative) is better
            raw_bm25 = float(row["rank_score"])
            norm_score = round(1.0 / (1.0 + max(0.0, -raw_bm25)), 4)
            page_start = row["page_start"] or ""
            page_end = row["page_end"] or ""
            page_str = f"Page {page_start}" if page_start == page_end else f"Pages {page_start}-{page_end}"

            results.append({
                "id": row["chunk_id"],
                "doc_name": row["doc_name"],
                "section": f"{row['section_or_standard']} ({page_str})" if row["section_or_standard"] else page_str,
                "section_or_standard": row["section_or_standard"],
                "subject": row["subject"],
                "content": row["content"],
                "score": norm_score,
                "fts_score": raw_bm25,
                "fts_rank": idx + 1
            })
    except Exception as e:
        logger.warning("FTS search notice", query=fts_q, error=str(e))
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
            # Preserve existing dense score
            doc_map[cid]["fts_score"] = chunk.get("fts_score")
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
    top_k: int = 18,
    db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Orchestrates dense Pinecone retrieval + local BM25 FTS retrieval,
    fusing them via Reciprocal Rank Fusion (RRF).
    """
    dense_results: List[Dict[str, Any]] = []
    if cloud_store and cloud_store.is_ready():
        try:
            raw_dense = await cloud_store.query(
                query_text=query,
                namespace=namespace,
                top_k=top_k
            )
            dense_results = list(raw_dense)
        except Exception as e:
            logger.warning("Dense vector retrieval notice", namespace=namespace, error=str(e))

    # Run local SQLite BM25 FTS query
    fts_results = fts_search(
        query=query,
        namespace=namespace,
        top_k=top_k,
        db_path=db_path
    )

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
