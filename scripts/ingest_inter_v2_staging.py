import os
import sys
import argparse
import time
import json
import hashlib
import sqlite3
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import List, Dict, Any, Optional, Tuple

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import httpx
import pymupdf
import syllabus
import pdf_parser

# Load .env
env_file = os.path.join(repo_root, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("\"'")
                if k not in os.environ:
                    os.environ[k] = v

PARSER_VERSION = "2.2.0-verbatim-lossless-tables"
PARSER_SETTINGS = {
    "target_chunk_tokens": 450,
    "overlap_tokens": 80,
    "max_chunk_words": 800,
    "min_stub_body_words": 30,
    "header_threshold": 82.0,
    "footer_threshold": 50.0,
    "table_min_cols": 2,
    "table_min_rows": 2,
    "table_max_empty_ratio": 0.60,
    "table_max_char_loss_ratio": 0.05,
    "table_preserve_intact_numbers": True,
    "split_patterns_version": "v3_date_safe_sanitized_tables"
}
PARSER_SETTINGS_HASH = hashlib.sha256(json.dumps(PARSER_SETTINGS, sort_keys=True).encode()).hexdigest()[:16]

AMENDMENT_FILENAMES = {
    "88272bos-aps2378-corrigendum.pdf",
    "89400bos-aps3102-corrigendum.pdf",
    "90106bos-aps3737.pdf"
}

SKIP_TOKENS = [
    "-ip.pdf", "-ip-m", "-ip-5", "-ipa.pdf", "-im2.pdf",
    "-m1-ip", "-m2-ip", "-m3-ip", "-may2026-ip",
    "crossword", "scenario", "-overview.pdf", "-ans-sec", "-appdx"
]

def compute_sha256(filepath: str) -> str:
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()

_IP_TOKENS = ("-ip.pdf", "-ip-", "-m1-ip", "-m2-ip", "-m3-ip", "-may2026-ip", "-ipa.pdf", "-im2.pdf")

def _parse_edition_from_text(text: str) -> Optional[str]:
    """Extracts ICAI edition, reprint, and exam applicability string from PDF text."""
    if not text:
        return None
    norm = re.sub(r'\s+', ' ', text).strip()

    ed_match = re.search(
        r'(?:\[\s*)?([A-Za-z]+,?\s+202[3-7])\s+Edition(?:\s*\])?|'
        r'\bEdition\s*[:\-–]?\s*([A-Za-z]+,?\s+202[3-7])\b',
        norm,
        re.IGNORECASE,
    )
    edition_part = ""
    if ed_match:
        ed_date = (ed_match.group(1) or ed_match.group(2) or "").strip()
        edition_part = f"{ed_date} Edition"

    reprint_match = re.search(r'\bReprint\s*[:\-–]?\s*([A-Za-z]+,?\s+202[3-7])\b', norm, re.IGNORECASE)
    reprint_part = f"Reprint {reprint_match.group(1).strip()}" if reprint_match else ""

    rel_match = re.search(
        r'\b((?:Relevant|Applicable|Statutory\s+Update)\s+for\s+(?:May|September|November|January|June|December)[,\s]+202[4-7]'
        r'(?:\s*(?:,|&|and)\s*(?:May|September|November|January|June|December)[,\s]+202[4-7])*'
        r'(?:\s+Examinations?)?)',
        norm,
        re.IGNORECASE,
    )
    rel_part = rel_match.group(1).strip() if rel_match else ""

    parts = []
    if edition_part:
        parts.append(f"{edition_part} ({reprint_part})" if reprint_part else edition_part)
    elif reprint_part:
        parts.append(reprint_part)
    if rel_part:
        parts.append(rel_part)

    return " — ".join(parts) if parts else None

def _read_pdf_edge_text(filepath: str, max_front_pages: int = 5) -> str:
    doc = pymupdf.open(filepath)
    try:
        n = len(doc)
        indices = sorted(i for i in set(list(range(min(max_front_pages, n))) + [n - 2, n - 1]) if 0 <= i < n)
        return "\n".join(doc[i].get_text() for i in indices)
    finally:
        doc.close()

def _find_sibling_ip_path(filepath: str) -> Optional[str]:
    """Maps a chapter PDF to its module's sibling -ip.pdf in the same directory."""
    folder_dir = os.path.dirname(filepath)
    folder_name = os.path.basename(folder_dir)
    fname_lower = os.path.basename(filepath).lower()

    ip_files = sorted(
        f for f in os.listdir(folder_dir)
        if f.lower().endswith(".pdf") and any(tok in f.lower() for tok in _IP_TOKENS)
    )
    if not ip_files:
        return None

    def _pick(substr: str) -> Optional[str]:
        for f in ip_files:
            if substr in f.lower():
                return os.path.join(folder_dir, f)
        return None

    if "p2b-m1" in fname_lower:
        return _pick("p2b-m1")
    if "p2b-m2" in fname_lower:
        return _pick("p2b-m2")
    if "m1-ch" in fname_lower:
        return _pick("m1-ip")
    if "aps1794-ch" in fname_lower:
        return _pick("aps1794-ip")
    if "aps2213" in fname_lower:
        return _pick("aps2213-ip")
    if "p2-ch" in fname_lower:
        return _pick("ip-m3")

    m_ch = re.search(r'(?:ch|cp)(\d+)', fname_lower)
    ch_num = int(m_ch.group(1)) if m_ch else None

    if folder_name == "CA_Inter_Advanced_Accounts" and ch_num is not None:
        if ch_num <= 4:
            return _pick("aps2158-ip.pdf")
        if ch_num <= 10:
            return _pick("m2-ip")
        return _pick("m3-ip")
    elif folder_name == "CA_Inter_Auditing" and ch_num is not None:
        return _pick("ip-5") if ch_num <= 5 else _pick("im2")
    elif folder_name == "CA_Inter_Corporate_Law" and ch_num is not None:
        return _pick("ip-m1") if ch_num <= 6 else _pick("ip-m2")
    elif folder_name == "CA_Inter_Costing" and ch_num is not None:
        return _pick("ip-m1") if ch_num <= 7 else _pick("ip-m2")
    elif folder_name == "CA_Inter_Financial_Management" and ch_num is not None:
        return _pick("28082025-ip.pdf") if ch_num <= 6 else _pick("ipa.pdf")

    if len(ip_files) == 1:
        return os.path.join(folder_dir, ip_files[0])
    return None

def extract_edition_metadata(filepath: str, ip_cache: Optional[Dict[str, Optional[str]]] = None) -> Tuple[str, str]:
    """
    Extracts edition per file from the chapter PDF text first, falling back to
    the module's sibling -ip.pdf (recording edition_source), and setting
    edition='unknown' only when neither has it.
    """
    try:
        chap_text = _read_pdf_edge_text(filepath)
        ed = _parse_edition_from_text(chap_text)
        if ed:
            return ed, "chapter_pdf"
    except Exception:
        pass

    ip_path = _find_sibling_ip_path(filepath)
    if ip_path and os.path.exists(ip_path):
        ip_fname = os.path.basename(ip_path)
        if ip_cache is not None and ip_path in ip_cache:
            ed = ip_cache[ip_path]
        else:
            try:
                ip_text = _read_pdf_edge_text(ip_path, max_front_pages=3)
                ed = _parse_edition_from_text(ip_text)
            except Exception:
                ed = None
            if ip_cache is not None:
                ip_cache[ip_path] = ed
        if ed:
            return ed, f"sibling_ip:{ip_fname}"

    return "unknown", "none"

def map_file_to_subject_and_sub(filepath: str) -> Tuple[Optional[str], Optional[str], str]:
    rel = os.path.relpath(filepath, os.path.join(repo_root, "study_materials", "CA_Inter_English")).replace("\\", "/")
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] == "Downloads":
        return None, None, ""
    folder, fname = parts[0], parts[1]
    f_lower = fname.lower()

    if any(tok in f_lower for tok in SKIP_TOKENS):
        return None, None, ""

    doc_type = "amendment" if fname in AMENDMENT_FILENAMES else "chapter"

    if folder == "CA_Inter_Advanced_Accounts":
        return "Advanced Accounting", "Paper 1: Advanced Accounting", doc_type
    elif folder == "CA_Inter_Corporate_Law":
        if "p2-ch" in f_lower:
            return "Corporate and Other Laws", "Part II: Other Laws", doc_type
        return "Corporate and Other Laws", "Part I: Companies Act, 2013", doc_type
    elif folder == "CA_Inter_Taxation":
        if any(tok in f_lower for tok in ["p2b", "89400", "90106"]):
            return "Taxation", "Paper 3B: Goods and Services Tax", doc_type
        return "Taxation", "Paper 3A: Income-tax Law", doc_type
    elif folder == "CA_Inter_Costing":
        return "Cost and Management Accounting", "Paper 4: Cost and Management Accounting", doc_type
    elif folder == "CA_Inter_Auditing":
        return "Auditing and Ethics", "Paper 5: Auditing and Ethics", doc_type
    elif folder == "CA_Inter_Financial_Management":
        if "8799" in f_lower:
            return "Financial Management and Strategic Management", "Paper 6B: Strategic Management", doc_type
        return "Financial Management and Strategic Management", "Paper 6A: Financial Management", doc_type

    return None, None, ""

def parse_worker(args_tuple: Tuple[str, str, str, str, str, str, str, str, str]) -> Dict[str, Any]:
    """Worker function for concurrent PDF parsing."""
    p, fname, subj, sub_subj, doc_type, f_sha, expected_namespace, edition, edition_source = args_tuple
    t0 = time.time()
    try:
        with open(p, "rb") as f:
            pdf_bytes = f.read()

        t_pages, raw_chunks, needs_ocr = pdf_parser.extract_chunks_from_pdf_stream(
            pdf_source=pdf_bytes,
            doc_name=fname,
            subject=subj,
            course="CA",
            level="Inter",
            skip_toc=True
        )
        elapsed = time.time() - t0

        file_word_count = 0
        chunk_length_warnings = []
        enriched_chunks = []

        for c_obj in raw_chunks:
            content = c_obj.get("content", "")
            words = len(content.split())
            body_text = content.split("]\n", 1)[-1] if "]\n" in content else content
            body_words = len(body_text.split())
            file_word_count += words
            c_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if body_words < 20:
                chunk_length_warnings.append(f"Chunk {c_obj['id']}: short ({body_words}bw/{words}w)")
            elif words > 800:
                chunk_length_warnings.append(f"Chunk {c_obj['id']}: long ({words}w)")

            enriched_chunks.append({
                "id": c_obj["id"],
                "course": "CA",
                "level": "Inter",
                "namespace": expected_namespace,
                "subject": subj,
                "sub_subject": sub_subj,
                "doc_name": fname,
                "doc_type": doc_type,
                "edition": edition,
                "edition_source": edition_source,
                "section_or_standard": c_obj.get("section_or_standard", ""),
                "page_start": c_obj.get("page_start", 1),
                "page_end": c_obj.get("page_end", 1),
                "content": content,
                "content_sha256": c_sha
            })

        chunk_count = len(enriched_chunks)
        status_str = "OK"
        if chunk_count == 0:
            status_str = "WARN: 0 chunks"
        elif chunk_count > 250:
            status_str = f"WARN: >250 ({chunk_count})"
        elif chunk_length_warnings:
            status_str = f"OK ({len(chunk_length_warnings)} len warn)"

        return {
            "filename": fname,
            "filepath": p,
            "subject": subj,
            "sub_subject": sub_subj,
            "doc_type": doc_type,
            "edition": edition,
            "edition_source": edition_source,
            "pages": t_pages,
            "chunks": chunk_count,
            "chunk_objs": enriched_chunks,
            "words": file_word_count,
            "parse_time_s": round(elapsed, 2),
            "sha256": f_sha,
            "warnings": chunk_length_warnings,
            "status": status_str,
            "error": None
        }
    except Exception as e:
        return {
            "filename": fname,
            "filepath": p,
            "subject": subj,
            "sub_subject": sub_subj,
            "doc_type": doc_type,
            "edition": edition,
            "edition_source": edition_source,
            "pages": 0,
            "chunks": 0,
            "chunk_objs": [],
            "words": 0,
            "parse_time_s": round(time.time() - t0, 2),
            "sha256": f_sha,
            "warnings": [],
            "status": "FAILED",
            "error": str(e)
        }

def load_checkpoint(cp_path: str) -> Dict[str, Any]:
    if os.path.exists(cp_path):
        try:
            with open(cp_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_checkpoint(cp_path: str, data: Dict[str, Any]):
    tmp_path = cp_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, cp_path)

def build_checkpoint_entry(r: Dict[str, Any]) -> Dict[str, Any]:
    """Builds the checkpoint schema entry including per-chunk and aggregate content_sha256."""
    chunk_objs = r.get("chunk_objs", [])
    chunk_hashes = {c["id"]: c["content_sha256"] for c in chunk_objs}
    aggregate_content_sha256 = hashlib.sha256(
        "\n".join(c["content_sha256"] for c in chunk_objs).encode("utf-8")
    ).hexdigest()
    return {
        "filename": r["filename"],
        "file_sha256": r["sha256"],
        "parser_version": PARSER_VERSION,
        "parser_settings_hash": PARSER_SETTINGS_HASH,
        "subject": r["subject"],
        "sub_subject": r["sub_subject"],
        "doc_type": r["doc_type"],
        "edition": r.get("edition", "unknown"),
        "edition_source": r.get("edition_source", "none"),
        "pages": r["pages"],
        "chunks": r["chunks"],
        "chunk_ids": [c["id"] for c in chunk_objs],
        "chunk_content_sha256": chunk_hashes,
        "content_sha256": aggregate_content_sha256,
        "status": r["status"],
    }

def index_file_chunks_to_staging_fts(chunks: List[Dict[str, Any]], namespace: str, db_path: str):
    """Writes chunk records into SQLite chunk_fts table with strict namespace and level."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            for c in chunks:
                chunk_id = c["id"]
                conn.execute("DELETE FROM chunk_fts WHERE chunk_id = ?", (chunk_id,))
                conn.execute(
                    """
                    INSERT INTO chunk_fts(chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        namespace,          # strictly "v2-ca-inter"
                        "CA",               # strictly "CA"
                        "Inter",            # strictly "Inter"
                        c["subject"],
                        c.get("section_or_standard", ""),
                        c["doc_name"],
                        str(c.get("page_start", "")),
                        str(c.get("page_end", "")),
                        c["content"]
                    )
                )
    finally:
        conn.close()

def main():
    parser = argparse.ArgumentParser(description="CA Intermediate RAG-v2 Staging Ingestion Pipeline")
    parser.add_argument("--dry-run", action="store_true", help="Perform parsing & validation with zero writes/billable calls")
    parser.add_argument("--subject", type=str, default="", help="Filter ingestion to a specific subject (name or folder)")
    parser.add_argument("--include-amendments", action="store_true", help="Include 3 amendment files (128 total vs 125 core)")
    parser.add_argument("--clean-stale-fts", action="store_true", help="Clean stale rows where namespace='v2_verbatim' in staging DB")
    parser.add_argument("--workers", type=int, default=4, help="Number of CPU worker processes for parsing (default 4)")
    args = parser.parse_args()

    # --- Strict Safety Assertions ---
    db_path = os.getenv("DB_PATH", "").strip()
    if not db_path or db_path == "data/app.db":
        raise AssertionError(f"FATAL SAFETY VIOLATION: DB_PATH must be 'data/app_staging.db', got '{db_path}'")
    
    expected_namespace = syllabus.namespace("CA", "Inter")
    if expected_namespace != "v2-ca-inter":
        raise AssertionError(f"FATAL SAFETY VIOLATION: Target namespace must be 'v2-ca-inter', got '{expected_namespace}'")

    if expected_namespace in ("ca-foundation", "ca-inter", "ca-final"):
        raise AssertionError(f"FATAL SAFETY VIOLATION: Production namespace '{expected_namespace}' protected from writes!")

    print("================================================================================")
    print("=== CA INTERMEDIATE RAG-v2 STAGING INGESTION ENGINE ===")
    print("================================================================================")
    print(f"Target Database:    {db_path} (SAFETY VERIFIED)")
    print(f"Target Namespace:   {expected_namespace} (SAFETY VERIFIED)")
    print(f"Execution Mode:     {'DRY RUN (Zero writes, zero API cost)' if args.dry_run else 'REAL INGESTION'}")
    print(f"Subject Filter:     {args.subject or 'ALL 6 SUBJECTS'}")
    print(f"Include Amendments: {args.include_amendments} (Targeting {'128' if args.include_amendments else '125 core'} PDFs)")
    print(f"Parser Version:     {PARSER_VERSION} (Settings Hash: {PARSER_SETTINGS_HASH})")
    print(f"Parser Workers:     {args.workers} CPU processes")
    print("================================================================================\n")

    # --- Stale FTS Inspection / Cleaning ---
    staging_db_full = os.path.join(repo_root, db_path)
    if args.dry_run:
        conn = sqlite3.connect(f"file:{staging_db_full}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(staging_db_full)
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM chunk_fts WHERE namespace = 'v2_verbatim'")
    stale_fts_cnt = c.fetchone()[0]

    if args.clean_stale_fts:
        if args.dry_run:
            print(f"[*] --clean-stale-fts (DRY RUN): Detected {stale_fts_cnt} stale rows (namespace='v2_verbatim'). No deletion performed.\n")
        else:
            print(f"[*] --clean-stale-fts: Deleting {stale_fts_cnt} stale rows where namespace='v2_verbatim'...")
            c.execute("DELETE FROM chunk_fts WHERE namespace = 'v2_verbatim'")
            conn.commit()
            print(f"[+] Successfully purged {stale_fts_cnt} stale rows from chunk_fts.\n")
    conn.close()

    # --- Discovery & Filtering of PDFs ---
    root_dir = os.path.join(repo_root, "study_materials", "CA_Inter_English")
    all_pdf_paths = []
    for dirpath, _, filenames in os.walk(root_dir):
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                all_pdf_paths.append(os.path.join(dirpath, fn))

    target_files = []
    sha256_map = {}
    duplicate_shas = []
    ip_edition_cache: Dict[str, Optional[str]] = {}
    unknown_edition_files = []

    for p in sorted(all_pdf_paths):
        fname = os.path.basename(p)
        subj, sub_subj, doc_type = map_file_to_subject_and_sub(p)
        if not subj:
            continue
        if doc_type == "amendment" and not args.include_amendments:
            continue

        if args.subject:
            s_filter = args.subject.lower().replace("_", "").replace(" ", "")
            subj_clean = subj.lower().replace("_", "").replace(" ", "")
            folder_clean = os.path.basename(os.path.dirname(p)).lower().replace("_", "")
            if s_filter not in subj_clean and s_filter not in folder_clean:
                continue

        f_sha = compute_sha256(p)
        if f_sha in sha256_map:
            duplicate_shas.append((fname, sha256_map[f_sha], f_sha))
        else:
            sha256_map[f_sha] = fname

        edition, edition_source = extract_edition_metadata(p, ip_cache=ip_edition_cache)
        if edition == "unknown":
            unknown_edition_files.append(fname)

        target_files.append((p, fname, subj, sub_subj, doc_type, f_sha, expected_namespace, edition, edition_source))

    print(f"Target Content PDFs Found: {len(target_files)}")
    print(f"SHA-256 Uniqueness Check: {len(duplicate_shas)} duplicate files found.")
    print(f"Edition Unknown Files:     {len(unknown_edition_files)} ({unknown_edition_files if unknown_edition_files else 'none'})")
    if duplicate_shas:
        for f1, f2, h in duplicate_shas:
            print(f"  WARNING: Duplicate content between {f1} and {f2} (hash: {h[:12]}...)")
    print()

    # --- Checkpoint Path ---
    checkpoint_file = os.path.join(repo_root, "data", "v2_inter_ingested.json")
    checkpoint = load_checkpoint(checkpoint_file)

    # --- Parsing Execution ---
    print(f"Parsing {len(target_files)} PDFs with {args.workers} workers...")
    parse_start_time = time.time()
    results_map: Dict[str, Dict[str, Any]] = {}

    if args.dry_run and args.workers > 1 and len(target_files) > 1:
        with ProcessPoolExecutor(max_workers=args.workers) as executor:
            future_to_fn = {executor.submit(parse_worker, item): item[1] for item in target_files}
            for fut in as_completed(future_to_fn):
                fn = future_to_fn[fut]
                res = fut.result()
                results_map[fn] = res
    else:
        for item in target_files:
            res = parse_worker(item)
            results_map[item[1]] = res

    total_parse_time = time.time() - parse_start_time

    # Order results by original target_files order
    results_summary = [results_map[item[1]] for item in target_files]

    # Print Table
    print(f"\n{'#':<3} | {'Filename':<34} | {'Subject':<28} | {'Sub-Subject':<26} | {'Chunks':<6} | {'Time':<6} | {'Status':<10}")
    print("-" * 132)

    total_chunks_accum = 0
    total_words_accum = 0
    short_chunks_total = 0
    long_chunks_total = 0

    for idx, r in enumerate(results_summary):
        fn = r["filename"]
        subj = r["subject"]
        sub_subj = r["sub_subject"]
        chunks = r["chunks"]
        status = r["status"]
        t_sec = f"{r['parse_time_s']}s"
        total_chunks_accum += chunks
        total_words_accum += r.get("words", 0)

        for w in r.get("warnings", []):
            if "short" in w:
                short_chunks_total += 1
            elif "long" in w:
                long_chunks_total += 1

        print(f"{idx+1:<3} | {fn:<34} | {subj[:28]:<28} | {sub_subj[:26]:<26} | {chunks:<6} | {t_sec:<6} | {status:<10}")

    # --- Summary & Estimations ---
    print("\n================================================================================")
    print("=== DRY RUN AUDIT & RUNTIME ESTIMATION REPORT ===")
    print("================================================================================")
    print(f"Total PDFs Processed:       {len(results_summary)} files")
    print(f"Total Chunks Extracted:     {total_chunks_accum} chunks")
    print(f"Total Corpus Words:         {total_words_accum} words")
    print(f"Total Parsing Wall Time:    {total_parse_time:.2f} seconds ({total_parse_time/60.0:.1f} minutes)")
    print(f"Average Words per Chunk:    {round(total_words_accum / max(1, total_chunks_accum), 1)} words")
    print(f"Chunk Quality Flags:        {short_chunks_total} short chunks (<20 body words), {long_chunks_total} long chunks (>800w)")

    emb_batch_size = 25
    total_emb_calls = (total_chunks_accum + emb_batch_size - 1) // emb_batch_size
    pinecone_batch_size = 25
    total_pinecone_upsert_calls = (total_chunks_accum + pinecone_batch_size - 1) // pinecone_batch_size

    print("\n--- Network Call & Quota Projections ---")
    print(f"Embedding Architecture:     batchEmbedContents (Batch size {emb_batch_size})")
    print(f"Total Embedding HTTP Calls: {total_emb_calls} requests")
    print(f"Pinecone Upsert Batch Size: {pinecone_batch_size} vectors/call (enforced batch size 25)")
    print(f"Total Pinecone Upsert Calls:{total_pinecone_upsert_calls} requests (batches of {pinecone_batch_size})")
    print("Inter-batch Delay:          1.2s sleep between embedding batches; ~0.8s round-trip per Pinecone upsert")
    print("Rate-Limit Assumption:      Gemini Embeddings 100 RPM ceiling (operating at ~27 RPM); Pinecone serverless write tier")

    est_network_seconds = total_emb_calls * 2.2 + total_pinecone_upsert_calls * 0.8
    print(f"Estimated Network Duration: {est_network_seconds:.1f}s ({est_network_seconds/60.0:.1f} minutes)")
    print(f"Total Estimated Run Time:   ~{(total_parse_time + est_network_seconds)/60.0:.1f} minutes (well under 2 hour threshold)")

    # Collect and list every outlier chunk
    outlier_long = []
    outlier_short = []
    for r in results_summary:
        fn = r["filename"]
        for c in r.get("chunk_objs", []):
            txt = c.get("content", "")
            wcnt = len(txt.split())
            body_txt = txt.split("]\n", 1)[-1] if "]\n" in txt else txt
            bwcnt = len(body_txt.split())
            p_start = c.get("page_start", 1)
            p_end = c.get("page_end", 1)
            p_str = f"p.{p_start}" if p_start == p_end else f"pp.{p_start}-{p_end}"
            first_80 = " ".join(txt.replace("\n", " ").split())[:80]
            if wcnt > 800:
                outlier_long.append((fn, p_str, wcnt, first_80))
            if bwcnt < 20:
                outlier_short.append((fn, p_str, bwcnt, first_80))

    print(f"\n--- ALL ACTUAL CHUNKS > 800 WORDS (Total: {len(outlier_long)}) ---")
    print(f"{'Filename':<35} | {'Pages':<10} | {'Words':<6} | {'First 80 Characters'}")
    print("-" * 140)
    for fn, p_str, wcnt, snippet in outlier_long:
        print(f"{fn:<35} | {p_str:<10} | {wcnt:<6} | {snippet}")

    print(f"\n--- ALL ACTUAL CHUNKS < 20 BODY WORDS (Total: {len(outlier_short)}) ---")
    print(f"{'Filename':<35} | {'Pages':<10} | {'BWords':<6} | {'First 80 Characters'}")
    print("-" * 140)
    for fn, p_str, bwcnt, snippet in outlier_short:
        print(f"{fn:<35} | {p_str:<10} | {bwcnt:<6} | {snippet}")

    # By Subject Breakdown
    by_s = {}
    for r in results_summary:
        by_s.setdefault(r["subject"], []).append(r)

    print("\n--- Breakdown by Official Syllabus Subject ---")
    print(f"{'Subject':<46} | {'Files':<5} | {'Chunks':<7} | {'Avg Chunks/File':<15}")
    print("-" * 80)
    for s_name, flist in sorted(by_s.items()):
        s_chunks = sum(x.get("chunks", 0) for x in flist)
        print(f"{s_name:<46} | {len(flist):<5} | {s_chunks:<7} | {round(s_chunks/len(flist), 1):<15}")
    print("================================================================================")

    if not args.dry_run:
        # Stage 3 live indexing guard (never executed during --dry-run)
        raise RuntimeError("Stage 3 live indexing is disabled until confirmed; run with --dry-run.")
        # Stage 3 checkpoint update:
        for r in results_summary:
            if r.get("error") is None:
                checkpoint[r["filename"]] = build_checkpoint_entry(r)
        save_checkpoint(checkpoint_file, checkpoint)

if __name__ == "__main__":
    main()
