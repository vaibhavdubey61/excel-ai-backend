#!/usr/bin/env python3
"""
scripts/ingest_pyq.py

CA Inter Past Year Questions (PYQ) Suggested Answers Ingestion Pipeline.
- Reads Suggested Answer PDFs from `data/inter/pyq/`
- Splits cleanly on question boundaries keeping Question + Marks + Official
  Suggested Answer together in every chunk (never splitting Q from A)
- Targets staging Pinecone namespace `v2-ca-inter-pyq` and staging SQLite FTS5
  (`data/app_staging.db`) with exact-ID orphan cleanup and resumable checkpoints.

Run `--dry-run` to inspect parsed Q&A chunks with zero writes or API calls.
"""
import argparse
import hashlib
import os
import re
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import pymupdf

from icai_pyq_exemplars import clean_pyq_pdf_text
from scripts.ingest_v2 import (
    MAX_CONSECUTIVE_FAILURES,
    LiveIngestionClient,
    _collect_gemini_keys,
    build_checkpoint_entry,
    compute_sha256,
    delete_fts_exact_ids,
    get_existing_doc_chunk_ids,
    load_checkpoint,
    save_checkpoint,
    upsert_fts_chunks,
)
from cloud_vector_store import PINECONE_INDEX_HOST

DEFAULT_PYQ_DIR = os.path.join(repo_root, "data", "inter", "pyq")
TARGET_PYQ_NAMESPACE = "v2-ca-inter-pyq"
PYQ_PARSER_VERSION = "1.0.0-pyq-qa-paired"

_PAPER_SUBJECT_MAP = {
    "1": "Advanced Accounting",
    "2": "Corporate and Other Laws",
    "3": "Taxation",
    "4": "Cost and Management Accounting",
    "5": "Auditing and Ethics",
    "6": "Financial Management and Strategic Management",
}

_PAPER_RE = re.compile(r"^\s*PAPER\s*[–\-]\s*(\d+)\s*[:\-]?\s*(.*)$", re.IGNORECASE)
_QUESTION_RE = re.compile(r"^\s*Question\s+(\d+)\b", re.IGNORECASE)
_ANSWER_RE = re.compile(r"^\s*Answer\b\s*$", re.IGNORECASE)
_EXAMINERS_RE = re.compile(r"^\s*EXAMINERS[’']?\s+COMMENTS\b", re.IGNORECASE)
_PART_II_RE = re.compile(r"^\s*PART\s*[–\-]\s*(?:II|2)\b", re.IGNORECASE)
_PART_I_RE = re.compile(r"^\s*PART\s*[–\-]\s*(?:I|1)\b", re.IGNORECASE)
_MARKS_RE = re.compile(r"\(\s*\d+(?:\s*\+\s*\d+)*\s*(?:=\s*\d+)?\s*Marks?\s*\)", re.IGNORECASE)


def _split_top_letter_subparts(block: str) -> Dict[str, str]:
    """Splits a Question or Answer block by top-level (a), (b), (c), (d) markers."""
    pattern = re.compile(r"(?m)^\s*\(([a-h])\)\s+")
    matches = list(pattern.finditer(block))
    if not matches:
        return {}

    # Require alphabetical start ('a') to avoid splitting on stray '(c)' inside prose
    if matches[0].group(1).lower() != "a":
        return {}

    parts: Dict[str, str] = {}
    for idx, m in enumerate(matches):
        letter = m.group(1).lower()
        # Keep only first occurrence of each top-level letter (handle OR alternatives cleanly)
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(block)
        chunk = block[m.start():end].strip()
        if letter in parts:
            parts[letter] = f"{parts[letter]}\n\nOR\n{chunk}"
        else:
            parts[letter] = chunk
    return parts


def _extract_marks_label(text: str) -> str:
    matches = _MARKS_RE.findall(text or "")
    if not matches:
        return ""
    return ", ".join(m.strip("() ").strip() for m in matches[:3])


def _detect_paper_sections(doc: pymupdf.Document) -> List[Dict[str, Any]]:
    """Splits a Suggested Answers PDF into per-paper page ranges (excluding front matter & Examiners' Comments)."""
    markers: List[Tuple[int, str, str]] = []
    examiners_start: Optional[int] = None

    for page_idx in range(len(doc)):
        txt = doc[page_idx].get_text()
        if "contents" in txt.lower() and "page nos." in txt.lower():
            continue
        for line in txt.splitlines():
            ls = line.strip()
            if "...." in ls or "…" in ls:
                continue
            if markers and examiners_start is None and _EXAMINERS_RE.match(ls):
                examiners_start = page_idx
                break
            pm = _PAPER_RE.match(ls)
            if pm and examiners_start is None:
                p_num = pm.group(1)
                subj = _PAPER_SUBJECT_MAP.get(p_num, f"Paper {p_num}")
                if not any(m[1] == p_num for m in markers):
                    markers.append((page_idx, p_num, subj))
                break

    if not markers:
        return [{"paper_num": "0", "subject": "General", "start_idx": 0, "end_idx": examiners_start or len(doc)}]

    sections: List[Dict[str, Any]] = []
    limit = examiners_start if examiners_start is not None else len(doc)
    for i, (start_idx, p_num, subj) in enumerate(markers):
        end_idx = markers[i + 1][0] if i + 1 < len(markers) else limit
        sections.append({
            "paper_num": p_num,
            "subject": subj,
            "start_idx": start_idx,
            "end_idx": min(end_idx, limit),
        })
    return sections


def parse_pyq_pdf(
    pdf_path: str,
    namespace: str = TARGET_PYQ_NAMESPACE,
    exam_session: str = "May 2026",
) -> Tuple[int, List[Dict[str, Any]]]:
    """
    Parses an ICAI Suggested Answer PDF into Q&A paired chunks.
    Each chunk keeps Question + Marks + Official Suggested Answer together.
    """
    doc_name = os.path.basename(pdf_path)
    doc_stem = re.sub(r"[^a-zA-Z0-9]+", "_", os.path.splitext(doc_name)[0]).strip("_")
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    chunks: List[Dict[str, Any]] = []

    try:
        paper_sections = _detect_paper_sections(doc)

        for sec in paper_sections:
            p_num = sec["paper_num"]
            subj = sec["subject"]

            # Collect cleaned per-page lines with page numbers for Part I & Part II
            part1_pages: List[Tuple[int, str]] = []
            part2_lines: List[Tuple[int, str]] = []
            in_part2 = False

            for page_idx in range(sec["start_idx"], sec["end_idx"]):
                page_no = page_idx + 1
                raw_txt = doc[page_idx].get_text()
                cleaned = clean_pyq_pdf_text(raw_txt)
                if not cleaned:
                    continue

                if not in_part2 and _PART_II_RE.search(cleaned):
                    in_part2 = True
                    # Split lines before and after PART II marker if needed
                    before_p2: List[str] = []
                    for ln in cleaned.splitlines():
                        if _PART_II_RE.match(ln.strip()):
                            if before_p2:
                                part1_pages.append((page_no, "\n".join(before_p2)))
                            in_part2 = True
                            part2_lines.append((page_no, ln))
                            before_p2 = []
                        elif in_part2 and part2_lines:
                            part2_lines.append((page_no, ln))
                        else:
                            before_p2.append(ln)
                    if before_p2 and not in_part2:
                        part1_pages.append((page_no, "\n".join(before_p2)))
                    continue

                if in_part2:
                    for ln in cleaned.splitlines():
                        part2_lines.append((page_no, ln))
                else:
                    part1_pages.append((page_no, cleaned))

            # 1. Emit Part I (MCQs + Answer Key) intact by Case Scenario / Answer Key
            if part1_pages:
                p1_text = "\n\n".join(txt for _, txt in part1_pages)
                p1_start = part1_pages[0][0]
                p1_end = part1_pages[-1][0]
                ans_key_split = re.split(r"(?m)^\s*Answer\s+Key\b", p1_text, maxsplit=1, flags=re.IGNORECASE)
                ans_key_tail = f"\n\nAnswer Key{ans_key_split[1].strip()}" if len(ans_key_split) == 2 else ""
                scen_body = ans_key_split[0]

                # Split Part I into Case Scenarios if present
                scen_matches = list(re.finditer(r"(?m)^\s*Case\s+Scenario\s*[-–]?\s*[IVX0-9]+", scen_body, re.IGNORECASE))
                if len(scen_matches) >= 1:
                    for s_idx, sm in enumerate(scen_matches):
                        s_end = scen_matches[s_idx + 1].start() if s_idx + 1 < len(scen_matches) else len(scen_body)
                        scen_txt = scen_body[sm.start():s_end].strip()
                        if not scen_txt:
                            continue
                        full_mcq = f"{scen_txt}{ans_key_tail}".strip() if ans_key_tail else scen_txt
                        cid = f"{doc_stem}_p{p_num}_mcq_{s_idx + 1:02d}"
                        c_sha = hashlib.sha256(full_mcq.encode("utf-8")).hexdigest()
                        chunks.append({
                            "id": cid,
                            "course": "CA",
                            "level": "Inter",
                            "namespace": namespace,
                            "subject": subj,
                            "sub_subject": f"Paper {p_num}: {subj}",
                            "doc_name": doc_name,
                            "doc_type": "pyq",
                            "exam_session": exam_session,
                            "question_number": f"Part I Case Scenario {s_idx + 1}",
                            "marks": "2 Marks per MCQ",
                            "section_or_standard": f"{exam_session} PYQ — Paper {p_num}: {subj} — Part I Case Scenario {s_idx + 1}",
                            "page_start": p1_start,
                            "page_end": p1_end,
                            "content": full_mcq,
                            "content_sha256": c_sha,
                        })

            # 2. Emit Part II (Descriptive Questions): Question + Marks + Answer paired cleanly
            q_blocks: List[Dict[str, Any]] = []
            cur_q: Optional[Dict[str, Any]] = None
            in_answer = False

            for page_no, line in part2_lines:
                qm = _QUESTION_RE.match(line.strip())
                if qm:
                    if cur_q is not None:
                        q_blocks.append(cur_q)
                    cur_q = {
                        "q_num": qm.group(1),
                        "page_start": page_no,
                        "page_end": page_no,
                        "q_lines": [line],
                        "a_lines": [],
                    }
                    in_answer = False
                    continue

                if cur_q is None:
                    continue

                cur_q["page_end"] = page_no
                if _ANSWER_RE.match(line.strip()):
                    in_answer = True
                    continue

                if in_answer:
                    cur_q["a_lines"].append(line)
                else:
                    cur_q["q_lines"].append(line)

            if cur_q is not None:
                q_blocks.append(cur_q)

            for qb in q_blocks:
                q_num = qb["q_num"]
                q_text = "\n".join(qb["q_lines"]).strip()
                a_text = "\n".join(qb["a_lines"]).strip()
                if not q_text and not a_text:
                    continue

                q_parts = _split_top_letter_subparts(q_text)
                a_parts = _split_top_letter_subparts(a_text)

                shared_letters = [lt for lt in q_parts if lt in a_parts]
                if shared_letters and len(shared_letters) == len(q_parts):
                    for lt in shared_letters:
                        qp = q_parts[lt]
                        ap = a_parts[lt]
                        marks_lbl = _extract_marks_label(qp)
                        combined = (
                            f"[{exam_session} PYQ | Paper {p_num}: {subj} | Question {q_num}({lt}) | {marks_lbl or 'ICAI Suggested Answer'}]\n\n"
                            f"Question {q_num}({lt}):\n{qp}\n\n"
                            f"Official Suggested Answer:\n{ap}"
                        ).strip()
                        cid = f"{doc_stem}_p{p_num}_q{q_num}_{lt}"
                        chunks.append({
                            "id": cid,
                            "course": "CA",
                            "level": "Inter",
                            "namespace": namespace,
                            "subject": subj,
                            "sub_subject": f"Paper {p_num}: {subj}",
                            "doc_name": doc_name,
                            "doc_type": "pyq",
                            "exam_session": exam_session,
                            "question_number": f"Question {q_num}({lt})",
                            "marks": marks_lbl,
                            "section_or_standard": f"{exam_session} PYQ — Paper {p_num}: {subj} — Question {q_num}({lt})",
                            "page_start": qb["page_start"],
                            "page_end": qb["page_end"],
                            "content": combined,
                            "content_sha256": hashlib.sha256(combined.encode("utf-8")).hexdigest(),
                        })
                else:
                    marks_lbl = _extract_marks_label(q_text)
                    combined = (
                        f"[{exam_session} PYQ | Paper {p_num}: {subj} | Question {q_num} | {marks_lbl or 'ICAI Suggested Answer'}]\n\n"
                        f"{q_text}\n\n"
                        f"Official Suggested Answer:\n{a_text}"
                    ).strip()
                    cid = f"{doc_stem}_p{p_num}_q{q_num}"
                    chunks.append({
                        "id": cid,
                        "course": "CA",
                        "level": "Inter",
                        "namespace": namespace,
                        "subject": subj,
                        "sub_subject": f"Paper {p_num}: {subj}",
                        "doc_name": doc_name,
                        "doc_type": "pyq",
                        "exam_session": exam_session,
                        "question_number": f"Question {q_num}",
                        "marks": marks_lbl,
                        "section_or_standard": f"{exam_session} PYQ — Paper {p_num}: {subj} — Question {q_num}",
                        "page_start": qb["page_start"],
                        "page_end": qb["page_end"],
                        "content": combined,
                        "content_sha256": hashlib.sha256(combined.encode("utf-8")).hexdigest(),
                    })
    finally:
        doc.close()

    return total_pages, chunks


def discover_pyq_pdfs(pyq_dir: str = DEFAULT_PYQ_DIR) -> List[str]:
    """Lists all PYQ Suggested Answer PDFs in `data/inter/pyq/`."""
    if not os.path.isdir(pyq_dir):
        return []
    return sorted(
        os.path.join(pyq_dir, fn)
        for fn in os.listdir(pyq_dir)
        if fn.lower().endswith(".pdf")
    )


def validate_pyq_staging_safety(namespace: str) -> str:
    """Enforces staging DB and PYQ namespace isolation (`v2-ca-inter-pyq`)."""
    db_path = os.getenv("DB_PATH", "").strip()
    if not db_path or os.path.normpath(db_path) != os.path.normpath("data/app_staging.db"):
        raise AssertionError(
            f"FATAL SAFETY VIOLATION: DB_PATH must be 'data/app_staging.db', got '{db_path}'"
        )
    if namespace != TARGET_PYQ_NAMESPACE:
        raise AssertionError(
            f"FATAL SAFETY VIOLATION: PYQ ingestion must target '{TARGET_PYQ_NAMESPACE}', got '{namespace}'"
        )
    return db_path


def main() -> None:
    parser = argparse.ArgumentParser(description="CA Inter PYQ Suggested Answers Ingestion Pipeline")
    parser.add_argument("--pyq-dir", type=str, default=DEFAULT_PYQ_DIR, help="PYQ PDFs directory (default: data/inter/pyq)")
    parser.add_argument("--namespace", type=str, default=TARGET_PYQ_NAMESPACE, help="Target Pinecone namespace (default: v2-ca-inter-pyq)")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print Q&A summary with zero writes or API calls")
    parser.add_argument("--force", action="store_true", help="Re-ingest even if cached in checkpoint")
    args = parser.parse_args()

    db_path = validate_pyq_staging_safety(args.namespace)
    staging_db_full = os.path.join(repo_root, db_path)
    checkpoint_file = os.path.join(repo_root, "data", "v2_inter_pyq_ingested.json")

    pdfs = discover_pyq_pdfs(args.pyq_dir)
    print("================================================================================")
    print("=== CA INTER PYQ SUGGESTED ANSWERS INGESTION ENGINE ===")
    print("================================================================================")
    print(f"PYQ Source Dir:     {args.pyq_dir}")
    print(f"Target Database:    {db_path}")
    print(f"Target Namespace:   {args.namespace}")
    print(f"Execution Mode:     {'DRY RUN (Zero writes, zero API calls)' if args.dry_run else 'LIVE INGESTION'}")
    print(f"PYQ PDFs Found:     {len(pdfs)}")
    print("================================================================================\n")

    if not pdfs:
        print("No PYQ PDFs found. Exiting.")
        return

    checkpoint = load_checkpoint(checkpoint_file)

    if args.dry_run:
        total_chunks = 0
        for p in pdfs:
            fname = os.path.basename(p)
            t_pages, chunks = parse_pyq_pdf(p, namespace=args.namespace)
            total_chunks += len(chunks)
            print(f"[{fname}] {t_pages} pages -> {len(chunks)} Q&A chunks")
            for c in chunks[:8]:
                print(f"   - {c['id']:<38} | {c['subject']:<32} | {c['question_number']:<18} | {c['marks'] or '-'}")
            if len(chunks) > 8:
                print(f"   ... ({len(chunks) - 8} more Q&A chunks)")
        print(f"\nDRY RUN SUMMARY: {len(pdfs)} PDFs | {total_chunks} intact Q&A chunks -> target namespace '{args.namespace}'")
        return

    gemini_keys = _collect_gemini_keys()
    pinecone_key = os.getenv("PINECONE_API_KEY", "").strip()
    pinecone_host = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST).strip()
    client = LiveIngestionClient(gemini_keys, pinecone_key, pinecone_host)

    consecutive_failures = 0
    succeeded = 0
    failed = 0
    total_ingested = 0

    try:
        for idx, p in enumerate(pdfs, start=1):
            fname = os.path.basename(p)
            f_sha = compute_sha256(p)
            cp_entry = checkpoint.get(fname)
            if (
                not args.force
                and isinstance(cp_entry, dict)
                and cp_entry.get("ingested")
                and cp_entry.get("file_sha256") == f_sha
                and cp_entry.get("namespace") == args.namespace
                and cp_entry.get("parser_version") == PYQ_PARSER_VERSION
            ):
                print(f"[{idx}/{len(pdfs)}] {fname} | CACHED SKIP", flush=True)
                continue

            t0 = time.time()
            try:
                t_pages, chunk_objs = parse_pyq_pdf(p, namespace=args.namespace)
                if not chunk_objs:
                    continue

                existing_ids = get_existing_doc_chunk_ids(
                    staging_db_full, args.namespace, fname, checkpoint
                )
                new_ids = {c["id"] for c in chunk_objs}
                orphaned = sorted(existing_ids - new_ids)
                if orphaned:
                    client.delete_exact_ids(orphaned, namespace=args.namespace)
                    delete_fts_exact_ids(staging_db_full, args.namespace, orphaned)

                embeddings = client.embed_batch_25([c["content"] for c in chunk_objs])
                client.upsert_chunks_25(chunk_objs, embeddings, namespace=args.namespace)
                upsert_fts_chunks(
                    chunk_objs,
                    namespace=args.namespace,
                    level="Inter",
                    db_path=staging_db_full,
                )

                cp_data = build_checkpoint_entry(
                    {
                        "filename": fname,
                        "sha256": f_sha,
                        "level": "Inter",
                        "subject": "CA Inter PYQ",
                        "sub_subject": "May 2026 Suggested Answers",
                        "doc_type": "pyq",
                        "edition": "May 2026",
                        "edition_source": "pyq_pdf",
                        "pages": t_pages,
                        "chunks": len(chunk_objs),
                        "chunk_objs": chunk_objs,
                        "status": "OK",
                    },
                    namespace=args.namespace,
                    ingested=True,
                )
                cp_data["parser_version"] = PYQ_PARSER_VERSION
                checkpoint[fname] = cp_data
                save_checkpoint(checkpoint_file, checkpoint)

                total_ingested += len(chunk_objs)
                succeeded += 1
                consecutive_failures = 0
                print(
                    f"[{idx}/{len(pdfs)}] {fname} | {len(chunk_objs)} Q&A chunks | FTS OK | Pinecone OK | {time.time() - t0:.1f}s",
                    flush=True,
                )
            except Exception as err:
                failed += 1
                consecutive_failures += 1
                print(f"[{idx}/{len(pdfs)}] {fname} | FAILED: {err}", flush=True)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise RuntimeError(f"Aborting after {MAX_CONSECUTIVE_FAILURES} consecutive PYQ failures.")
    finally:
        client.close()

    print(f"\nPYQ INGESTION COMPLETE ({args.namespace}): succeeded={succeeded}, failed={failed}, chunks={total_ingested}")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
