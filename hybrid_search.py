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
import gzip
import json
import hashlib
import sqlite3
import traceback
import asyncio
import structlog
from typing import List, Dict, Any, Optional, Tuple
import db

logger = structlog.get_logger("excel_ai.hybrid_search")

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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FTS_DB_PATH = os.path.join(BASE_DIR, "data", "fts_index.db")
FTS_BUNDLE_DIR = os.path.join(BASE_DIR, "data", "fts")


def get_fts_db_path() -> str:
    """
    Path of the SQLite file holding the keyword (FTS5) index.
    Kept separate from the app DB (chat logs, materials) so it can be rebuilt from the
    committed bundles in data/fts/*.jsonl.gz on every deploy (Render disks are ephemeral).
    """
    return os.getenv("FTS_DB_PATH", "").strip() or DEFAULT_FTS_DB_PATH


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    target_path = db_path or get_fts_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
    conn = sqlite3.connect(target_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


_fts_initialized_paths: set = set()


def init_fts_index(db_path: Optional[str] = None, force: bool = False):
    """Initializes the FTS5 full-text search table (once per DB file) if not already created."""
    target = os.path.abspath(db_path or get_fts_db_path())
    if target in _fts_initialized_paths and not force and os.path.exists(target):
        return

    conn = get_connection(target)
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
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fts_bundle_meta (bundle TEXT PRIMARY KEY, sha256 TEXT, namespaces TEXT, rows INTEGER, loaded_at TEXT)"
            )
        _fts_initialized_paths.add(target)
        logger.info("Initialized SQLite FTS5 table 'chunk_fts'", db_path=target)
    except Exception as e:
        logger.error("Error initializing FTS5 table", error=str(e))
    finally:
        conn.close()


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_fts_bundle(bundle_path: str, db_path: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """
    Loads one gzipped JSONL bundle (one chunk per line) into chunk_fts.
    Only the namespaces present in the bundle are replaced; other namespaces are untouched.
    Skips work when the bundle's sha256 matches what was last loaded.
    """
    target = db_path or get_fts_db_path()
    init_fts_index(target)
    bundle_name = os.path.basename(bundle_path)
    sha = _file_sha256(bundle_path)

    conn = get_connection(target)
    try:
        row = conn.execute("SELECT sha256, rows FROM fts_bundle_meta WHERE bundle = ?", (bundle_name,)).fetchone()
        if row and row["sha256"] == sha and not force:
            return {"bundle": bundle_name, "status": "up_to_date", "rows": row["rows"]}

        records: List[Tuple] = []
        namespaces: set = set()
        with gzip.open(bundle_path, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                ns = r.get("namespace") or ""
                namespaces.add(ns)
                records.append((
                    r.get("chunk_id") or "", ns, r.get("course") or "", r.get("level") or "",
                    r.get("subject") or "General", r.get("section_or_standard") or "",
                    r.get("doc_name") or "", str(r.get("page_start", "")), str(r.get("page_end", "")),
                    r.get("content") or "",
                ))

        with conn:
            for ns in namespaces:
                conn.execute("DELETE FROM chunk_fts WHERE namespace = ?", (ns,))
            conn.executemany(
                "INSERT INTO chunk_fts(chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                records,
            )
            conn.execute(
                "INSERT OR REPLACE INTO fts_bundle_meta(bundle, sha256, namespaces, rows, loaded_at) VALUES (?, ?, ?, ?, datetime('now'))",
                (bundle_name, sha, ",".join(sorted(namespaces)), len(records)),
            )
        logger.info("Loaded FTS bundle", bundle=bundle_name, rows=len(records), namespaces=sorted(namespaces))
        return {"bundle": bundle_name, "status": "loaded", "rows": len(records), "namespaces": sorted(namespaces)}
    finally:
        conn.close()


def ensure_fts_bundles_loaded(bundle_dir: Optional[str] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Loads every data/fts/*.jsonl.gz bundle whose content changed since the last load."""
    if os.getenv("FTS_BUNDLE_AUTOLOAD", "true").strip().lower() in ("false", "0", "no"):
        return []
    directory = bundle_dir or FTS_BUNDLE_DIR
    if not os.path.isdir(directory):
        return []
    results = []
    for name in sorted(os.listdir(directory)):
        if name.endswith(".jsonl.gz"):
            try:
                results.append(load_fts_bundle(os.path.join(directory, name), db_path=db_path))
            except Exception as e:
                logger.error("Failed to load FTS bundle", bundle=name, error=repr(e))
                results.append({"bundle": name, "status": "error", "error": repr(e)})
    return results


def fts_row_counts(db_path: Optional[str] = None) -> Dict[str, int]:
    """Returns {namespace: rows} for health checks."""
    init_fts_index(db_path)
    conn = get_connection(db_path)
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT namespace, count(*) FROM chunk_fts GROUP BY namespace").fetchall()}
    except Exception:
        return {}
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

_FTS_STOP_WORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "at", "by", "is", "it", "be", "as", "if",
    "what", "which", "when", "where", "who", "whom", "why", "how", "does", "did", "do", "done",
    "are", "was", "were", "will", "shall", "should", "would", "could", "can", "may", "might", "must",
    "for", "under", "with", "from", "into", "about", "also", "their", "there", "this", "that", "these",
    "those", "have", "has", "had", "been", "being", "more", "some", "any", "all", "its", "his", "her",
    "our", "your", "you", "they", "them", "per", "over", "than", "then", "such", "other", "only", "not",
    "explain", "describe", "discuss", "define", "definition", "meaning", "mean", "means", "meant", "state",
    "list", "briefly", "brief", "short", "note", "notes", "write", "give", "provide", "tell", "show",
    "example", "examples", "answer", "question", "questions", "marks", "mark", "analyse", "analyze",
    "evaluate", "examine", "elaborate", "please", "according", "icai", "study", "material", "module",
    "chapter", "act", "acts", "section", "sections", "rule", "rules", "provisions", "provision", "relevant",
    "applicable", "required", "requirement", "requirements", "conditions", "condition", "treatment",
    "treated", "case", "cases", "point", "points", "between", "difference", "distinguish", "regarding",
    "related", "relating", "within", "without", "after", "before", "while", "during", "both", "each",
    "every", "way", "ways", "need", "needs", "important", "importance", "concept", "concepts",
}

_STAT_NORMALISE = [
    (re.compile(r"\bu\s*/\s*s\.?\s*", re.I), "section "),
    (re.compile(r"\bsecs?\.?\s*(?=\d)", re.I), "section "),
    (re.compile(r"\bs\.\s*(?=\d)", re.I), "section "),
    (re.compile(r"\bindas\s*(?=\d)", re.I), "ind as "),
]
_STAT_REF_RE = re.compile(
    r"\b(section|rule|ind\s+as|as|sa|sqc|sre|sae|srs|article|form)\s*[-:]?\s*(\d{1,4}[a-z]{0,6})\b((?:\s*\(\s*[0-9a-z]{1,4}\s*\))*)",
    re.I,
)
_SCHEDULE_RE = re.compile(r"\bschedule\s+([ivx]{1,5}|\d{1,2})\b", re.I)

# bm25 column weights in table column order:
# chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content
_BM25_WEIGHTS = "0.0, 0.0, 0.0, 0.0, 0.5, 4.0, 0.0, 0.0, 0.0, 1.0"
_MATCH_COLUMNS = "{section_or_standard subject content}"


def _normalise_statutory_text(query: str) -> str:
    text = query or ""
    for pattern, repl in _STAT_NORMALISE:
        text = pattern.sub(repl, text)
    return text


def build_fts_queries(query: str) -> Tuple[str, str]:
    """
    Builds two FTS5 MATCH expressions:
      1. statutory: exact phrases for section / standard references ("section 44ad", "as 22", "sa 230")
         plus bare alphanumeric section codes (44ad, 115bac, 80c) that carry a letter suffix.
      2. keyword: OR of distinctive content words (porter-stemmed by FTS5, no prefix wildcards,
         generic exam/question words removed).
    Both are restricted to the section heading, subject and content columns.
    """
    text = _normalise_statutory_text(query)
    stat_terms: List[str] = []
    stat_tokens: set = set()
    for kind, num, subparts in _STAT_REF_RE.findall(text):
        kind_norm = re.sub(r"\s+", " ", kind.strip().lower())
        num_norm = num.lower()
        sub_tokens = re.findall(r"[0-9a-z]+", (subparts or "").lower())
        # "as" followed by a bare number is too ambiguous unless written in caps ("AS 22")
        if kind_norm == "as" and not re.search(r"\bAS\s*[-:]?\s*" + re.escape(num), text):
            continue
        if sub_tokens:
            # "section 16(2)" is tokenised by FTS5 as: section 16 2 -> the more specific phrase ranks higher
            sub_phrase = f'"{kind_norm} {num_norm} {" ".join(sub_tokens)}"'
            if sub_phrase not in stat_terms:
                stat_terms.append(sub_phrase)
            stat_tokens.update(sub_tokens)
        phrase = f'"{kind_norm} {num_norm}"'
        if phrase not in stat_terms:
            stat_terms.append(phrase)
        stat_tokens.update(kind_norm.split())
        stat_tokens.add(num_norm)
        if re.search(r"[a-z]", num_norm) and re.match(r"\d", num_norm) and num_norm not in stat_terms:
            stat_terms.append(num_norm)
    for roman in _SCHEDULE_RE.findall(text):
        phrase = f'"schedule {roman.lower()}"'
        if phrase not in stat_terms:
            stat_terms.append(phrase)
        stat_tokens.update({"schedule", roman.lower()})

    keyword_terms: List[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}|\d+[A-Za-z]+", text):
        wl = w.lower()
        if wl in _FTS_STOP_WORDS or wl in stat_tokens:
            continue
        if wl not in keyword_terms:
            keyword_terms.append(wl)
    keyword_terms = keyword_terms[:12]

    stat_q = f"{_MATCH_COLUMNS} : ({' OR '.join(stat_terms)})" if stat_terms else ""
    kw_q = f"{_MATCH_COLUMNS} : ({' OR '.join(keyword_terms)})" if keyword_terms else ""
    return stat_q, kw_q


def clean_fts_query(query: str) -> str:
    """Backward-compatible single MATCH expression (statutory phrases OR keywords)."""
    stat_q, kw_q = build_fts_queries(query)
    if stat_q and kw_q:
        return f"({stat_q}) OR ({kw_q})"
    return stat_q or kw_q


def _run_fts_match(
    conn: sqlite3.Connection,
    match_expr: str,
    namespace: str,
    level: Optional[str],
    limit: int,
) -> List[sqlite3.Row]:
    sql = f"""
        SELECT chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content,
               bm25(chunk_fts, {_BM25_WEIGHTS}) as rank_score
        FROM chunk_fts
        WHERE chunk_fts MATCH ?
    """
    params: List[Any] = [match_expr]
    if namespace:
        sql += " AND namespace = ?"
        params.append(namespace)
    if level:
        sql += " AND LOWER(level) = LOWER(?)"
        params.append(level)
    sql += " ORDER BY rank_score ASC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def fts_search(
    query: str,
    namespace: str = "",
    level: Optional[str] = None,
    top_k: int = 18,
    db_path: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    BM25 keyword search in SQLite FTS5.
    Statutory matches (exact section / standard phrases) are ranked first, then keyword matches
    fill the remaining slots, so 'Section 44AD' is never drowned out by generic tax vocabulary.
    """
    init_fts_index(db_path)
    stat_q, kw_q = build_fts_queries(query)
    if not stat_q and not kw_q:
        return []

    conn = get_connection(db_path)
    results: List[Dict[str, Any]] = []
    seen: set = set()
    try:
        ordered_rows: List[sqlite3.Row] = []
        # Tier 1: section reference AND topic words (e.g. "section 16" + cgst -> GST, not Income-tax s.16)
        # Tier 2: section reference alone; Tier 3: topic words alone.
        tiers = [f"({stat_q}) AND ({kw_q})" if (stat_q and kw_q) else "", stat_q, kw_q]
        for expr in tiers:
            if not expr:
                continue
            try:
                rows = _run_fts_match(conn, expr, namespace, level, top_k * 2)
            except sqlite3.OperationalError as op_err:
                logger.warning("FTS MATCH expression rejected", query=expr, error=str(op_err))
                continue
            for row in rows:
                if row["chunk_id"] in seen:
                    continue
                seen.add(row["chunk_id"])
                ordered_rows.append(row)

        for row in ordered_rows:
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
                "fts_rank": len(results) + 1
            })
            if len(results) >= top_k:
                break
    except Exception as e:
        logger.warning(
            "FTS search error",
            query=query[:200],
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
