#!/usr/bin/env python3
"""
scripts/ingest_v2.py

Level-agnostic RAG-v2 staging ingestion pipeline for CA Foundation, Intermediate, and Final.
- Enforces staging DB isolation (`data/app_staging.db`) and `v2-*` namespace isolation.
- Uses frozen lossless `pdf_parser` v2.2 with content_sha256 & edition metadata extraction.
- Performs exact-ID stale orphan cleanup in both Pinecone and SQLite FTS5 (`chunk_fts`)
  before upserting updated documents (never prefix/filter wipes).
- Runs sequential per-PDF live ingestion with batch size 25, 30s HTTP timeouts,
  4 retries with exponential backoff, 1.2s inter-batch delay, abort after 5 consecutive
  failures, and atomic resumable checkpoints at `data/v2_{level}_ingested.json`.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import httpx
import pymupdf
import hybrid_search
import pdf_parser
import syllabus
from cloud_vector_store import PINECONE_INDEX_HOST


def _load_dotenv() -> None:
    env_file = os.path.join(repo_root, ".env")
    if not os.path.exists(env_file):
        return
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("\"'")
                if k not in os.environ:
                    os.environ[k] = v


_load_dotenv()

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
    "split_patterns_version": "v3_date_safe_sanitized_tables",
}
PARSER_SETTINGS_HASH = hashlib.sha256(
    json.dumps(PARSER_SETTINGS, sort_keys=True).encode()
).hexdigest()[:16]

BATCH_SIZE = int(os.getenv("EMBED_BATCH_SIZE", "25"))
HTTP_TIMEOUT_S = 30.0
MAX_RETRIES = 4
INTER_BATCH_DELAY_S = 1.2
MAX_CONSECUTIVE_FAILURES = 5

AMENDMENT_FILENAMES = {
    "88272bos-aps2378-corrigendum.pdf",
    "89400bos-aps3102-corrigendum.pdf",
    "90106bos-aps3737.pdf",
}

SKIP_TOKENS = (
    "-ip.pdf", "-ip-m", "-ip-5", "-ip5.pdf", "-ipa.pdf", "-im2.pdf",
    "-m1-ip", "-m2-ip", "-m3-ip", "-may2026-ip",
    "crossword", "scenario", "-overview.pdf", "-ans-sec", "-appdx", "-appendix.pdf",
)
_IP_REGEX = re.compile(r"[-_]ip(?:[-_a-z0-9]*)?\.pdf$", re.IGNORECASE)
_IP_TOKENS = ("-ip.pdf", "-ip-", "-ip5.pdf", "-m1-ip", "-m2-ip", "-m3-ip", "-may2026-ip", "-ipa.pdf", "-im2.pdf")

LEVEL_ROOT_DIRS = {
    "Foundation": os.path.join(repo_root, "study_materials", "CA_Foundation_English"),
    "Inter": os.path.join(repo_root, "study_materials", "CA_Inter_English"),
    "Final": os.path.join(repo_root, "study_materials", "CA_Final_English"),
}

FOUNDATION_FOLDER_MAP = {
    "CA_Foundation_Accounting": ("Accounting", "Paper 1: Accounting"),
    "CA_Foundation_Business_Laws": ("Business Laws", "Paper 2: Business Laws"),
    "CA_Foundation_Quantitative_Aptitude": ("Quantitative Aptitude", "Paper 3: Quantitative Aptitude"),
    "CA_Foundation_Business_Economics": ("Business Economics", "Paper 4: Business Economics"),
    "CA_Foundation_Business_and_Commercial_Knowledge": (
        "Business and Commercial Knowledge",
        "Business and Commercial Knowledge",
    ),
}

FINAL_FOLDER_MAP = {
    "CA_Final_Financial_Reporting": ("Financial Reporting", "Paper 1: Financial Reporting"),
    "CA_Final_Advanced_Financial_Management": (
        "Advanced Financial Management",
        "Paper 2: Advanced Financial Management",
    ),
    "CA_Final_Advanced_Auditing": (
        "Advanced Auditing and Professional Ethics",
        "Paper 3: Advanced Auditing, Assurance and Professional Ethics",
    ),
    "CA_Final_Direct_Tax": (
        "Direct Tax Laws and International Taxation",
        "Paper 4: Direct Tax Laws and International Taxation",
    ),
    "CA_Final_Indirect_Tax": ("Indirect Tax Laws", "Paper 5: Indirect Tax Laws"),
    "CA_Final_Integrated_Business_Solutions": (
        "Integrated Business Solutions",
        "Paper 6: Integrated Business Solutions",
    ),
}


def compute_sha256(filepath: str) -> str:
    """Computes SHA-256 hex digest of a file on disk."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _parse_edition_from_text(text: str) -> Optional[str]:
    """Extracts ICAI edition, reprint, and exam applicability string from PDF text."""
    if not text:
        return None
    norm = re.sub(r"\s+", " ", text).strip()

    ed_match = re.search(
        r"(?:\[\s*)?([A-Za-z]+,?\s+202[3-7])\s+Edition(?:\s*\])?|"
        r"\bEdition\s*[:\-–]?\s*([A-Za-z]+,?\s+202[3-7])\b",
        norm,
        re.IGNORECASE,
    )
    edition_part = ""
    if ed_match:
        ed_date = (ed_match.group(1) or ed_match.group(2) or "").strip()
        edition_part = f"{ed_date} Edition"

    reprint_match = re.search(r"\bReprint\s*[:\-–]?\s*([A-Za-z]+,?\s+202[3-7])\b", norm, re.IGNORECASE)
    reprint_part = f"Reprint {reprint_match.group(1).strip()}" if reprint_match else ""

    rel_match = re.search(
        r"\b((?:Relevant|Applicable|Statutory\s+Update)\s+for\s+(?:May|September|November|January|June|December)[,\s]+202[4-7]"
        r"(?:\s*(?:,|&|and)\s*(?:May|September|November|January|June|December)[,\s]+202[4-7])*"
        r"(?:\s+Examinations?)?)",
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
    """Maps a chapter PDF to its module's sibling initial-pages PDF in the same directory."""
    folder_dir = os.path.dirname(filepath)
    folder_name = os.path.basename(folder_dir)
    fname_lower = os.path.basename(filepath).lower()

    ip_files = sorted(
        f for f in os.listdir(folder_dir)
        if f.lower().endswith(".pdf") and (any(tok in f.lower() for tok in _IP_TOKENS) or _IP_REGEX.search(f.lower()))
    )
    if not ip_files:
        return None

    def _pick(substr: str) -> Optional[str]:
        for f in ip_files:
            if substr in f.lower():
                return os.path.join(folder_dir, f)
        return None

    for mod_tok in ("p2b-m1", "p2b-m2", "m1-ch", "m2-ch", "m3-ch"):
        if mod_tok in fname_lower:
            picked = _pick(mod_tok.split("-ch")[0])
            if picked:
                return picked
    if "aps1794-ch" in fname_lower:
        return _pick("aps1794-ip")
    if "aps2213" in fname_lower:
        return _pick("aps2213-ip")
    if "p2-ch" in fname_lower:
        return _pick("ip-m3")

    m_ch = re.search(r"(?:ch|cp)(\d+)", fname_lower)
    ch_num = int(m_ch.group(1)) if m_ch else None

    if folder_name == "CA_Inter_Advanced_Accounts" and ch_num is not None:
        if ch_num <= 4:
            return _pick("aps2158-ip.pdf")
        if ch_num <= 10:
            return _pick("m2-ip")
        return _pick("m3-ip")
    if folder_name == "CA_Inter_Auditing" and ch_num is not None:
        return _pick("ip-5") if ch_num <= 5 else _pick("im2")
    if folder_name == "CA_Inter_Corporate_Law" and ch_num is not None:
        return _pick("ip-m1") if ch_num <= 6 else _pick("ip-m2")
    if folder_name == "CA_Inter_Costing" and ch_num is not None:
        return _pick("ip-m1") if ch_num <= 7 else _pick("ip-m2")
    if folder_name == "CA_Inter_Financial_Management" and ch_num is not None:
        return _pick("28082025-ip.pdf") if ch_num <= 6 else _pick("ipa.pdf")
    if folder_name == "CA_Foundation_Accounting" and ch_num is not None:
        return _pick("m1-ip") if ch_num <= 5 else _pick("m2-ip")
    if folder_name == "CA_Final_Advanced_Auditing" and ch_num is not None:
        if ch_num <= 7:
            return _pick("m1-ip")
        if ch_num <= 13:
            return _pick("m2-ip")
        return _pick("m3-ip")
    if folder_name == "CA_Final_Financial_Reporting":
        if "290825" in fname_lower:
            return _pick("290825-final-ip")
        if "m2" in fname_lower:
            return _pick("final-ip-m2")
        if "m3" in fname_lower:
            return _pick("final-ip-m3")
        return _pick("280825-final-ip.pdf")

    if len(ip_files) == 1:
        return os.path.join(folder_dir, ip_files[0])
    return None


def extract_edition_metadata(filepath: str, ip_cache: Optional[Dict[str, Optional[str]]] = None) -> Tuple[str, str]:
    """Extracts edition from chapter PDF first, falling back to sibling -ip.pdf."""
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


def is_skippable_filename(fname: str) -> bool:
    """Returns True for initial-pages, overview, crossword, appendix, and answer-key stub PDFs."""
    f_lower = fname.lower()
    if any(tok in f_lower for tok in SKIP_TOKENS):
        return True
    if _IP_REGEX.search(f_lower):
        return True
    return False


def map_file_to_subject_and_sub(
    filepath: str,
    level: str,
    root_dir: str,
) -> Tuple[Optional[str], Optional[str], str]:
    """Maps a study-material PDF path to (subject, sub_subject, doc_type) for Foundation/Inter/Final."""
    rel = os.path.relpath(filepath, root_dir).replace("\\", "/")
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] == "Downloads":
        return None, None, ""
    folder, fname = parts[0], parts[1]
    f_lower = fname.lower()

    if is_skippable_filename(fname):
        return None, None, ""

    is_amendment = (
        fname in AMENDMENT_FILENAMES
        or any(tok in f_lower for tok in ("corrigendum", "amendment", "statutory-update", "statutory_update"))
    )
    doc_type = "amendment" if is_amendment else "chapter"

    if level == "Inter":
        if folder == "CA_Inter_Advanced_Accounts":
            return "Advanced Accounting", "Paper 1: Advanced Accounting", doc_type
        if folder == "CA_Inter_Corporate_Law":
            if "p2-ch" in f_lower:
                return "Corporate and Other Laws", "Part II: Other Laws", doc_type
            return "Corporate and Other Laws", "Part I: Companies Act, 2013", doc_type
        if folder == "CA_Inter_Taxation":
            if any(tok in f_lower for tok in ("p2b", "89400", "90106")):
                return "Taxation", "Paper 3B: Goods and Services Tax", doc_type
            return "Taxation", "Paper 3A: Income-tax Law", doc_type
        if folder == "CA_Inter_Costing":
            return "Cost and Management Accounting", "Paper 4: Cost and Management Accounting", doc_type
        if folder == "CA_Inter_Auditing":
            return "Auditing and Ethics", "Paper 5: Auditing and Ethics", doc_type
        if folder == "CA_Inter_Financial_Management":
            if "8799" in f_lower:
                return "Financial Management and Strategic Management", "Paper 6B: Strategic Management", doc_type
            return "Financial Management and Strategic Management", "Paper 6A: Financial Management", doc_type

    if level == "Foundation":
        if folder in FOUNDATION_FOLDER_MAP:
            subj, sub_subj = FOUNDATION_FOLDER_MAP[folder]
            return subj, sub_subj, doc_type

    if level == "Final":
        if folder in FINAL_FOLDER_MAP:
            subj, sub_subj = FINAL_FOLDER_MAP[folder]
            return subj, sub_subj, doc_type

    # Generic fallback matching official syllabus subjects for any newly added folders
    folder_norm = folder.lower().replace("_", " ").replace("-", " ")
    for valid_subj in syllabus.get_subjects("CA", level):
        if valid_subj.lower() in folder_norm:
            return valid_subj, valid_subj, doc_type

    return None, None, ""


def parse_worker(args_tuple: Tuple[str, str, str, str, str, str, str, str, str, str]) -> Dict[str, Any]:
    """Parses one PDF via frozen lossless pdf_parser v2.2 and enriches chunk metadata."""
    p, fname, level, subj, sub_subj, doc_type, f_sha, expected_namespace, edition, edition_source = args_tuple
    t0 = time.time()
    try:
        with open(p, "rb") as f:
            pdf_bytes = f.read()

        t_pages, raw_chunks, _needs_ocr = pdf_parser.extract_chunks_from_pdf_stream(
            pdf_source=pdf_bytes,
            doc_name=fname,
            subject=subj,
            course="CA",
            level=level,
            skip_toc=True,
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
                "level": level,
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
                "content_sha256": c_sha,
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
            "level": level,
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
            "error": None,
        }
    except Exception as e:
        return {
            "filename": fname,
            "filepath": p,
            "level": level,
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
            "error": str(e),
        }


def load_checkpoint(cp_path: str) -> Dict[str, Any]:
    if os.path.exists(cp_path):
        try:
            with open(cp_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def save_checkpoint(cp_path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(cp_path)), exist_ok=True)
    tmp_path = cp_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, cp_path)


def build_checkpoint_entry(
    r: Dict[str, Any],
    namespace: str,
    ingested: bool = True,
) -> Dict[str, Any]:
    """Builds the checkpoint schema entry including per-chunk and aggregate content_sha256."""
    chunk_objs = r.get("chunk_objs", [])
    chunk_hashes = {c["id"]: c["content_sha256"] for c in chunk_objs}
    aggregate_content_sha256 = hashlib.sha256(
        "\n".join(c["content_sha256"] for c in chunk_objs).encode("utf-8")
    ).hexdigest()
    return {
        "filename": r["filename"],
        "file_sha256": r["sha256"],
        "namespace": namespace,
        "level": r.get("level", ""),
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
        "ingested": ingested,
        "status": r["status"],
    }


def _collect_gemini_keys() -> List[str]:
    keys: List[str] = []
    for var in ("GEMINI_API_KEY", "GEMINI_API_KEY_SECONDARY", "GEMINI_API_KEY_TERTIARY"):
        val = os.getenv(var, "").strip().strip("\"'")
        if val and len(val) > 15 and val not in keys:
            keys.append(val)
    return keys


class LiveIngestionClient:
    """Sequential batched Gemini embedding & Pinecone REST client with retry/backoff."""

    def __init__(self, gemini_keys: List[str], pinecone_api_key: str, index_host: str):
        if not gemini_keys:
            raise AssertionError("GEMINI_API_KEY is required for live ingestion.")
        if not pinecone_api_key:
            raise AssertionError("PINECONE_API_KEY is required for live ingestion.")
        self.gemini_keys = gemini_keys
        self.key_idx = 0
        self.exhausted_indices: Set[int] = set()
        self.pinecone_api_key = pinecone_api_key
        self.index_host = index_host.rstrip("/")
        self.http = httpx.Client(timeout=HTTP_TIMEOUT_S)

    def close(self) -> None:
        self.http.close()

    def _rotate_key(self, mark_exhausted: bool = False) -> bool:
        if mark_exhausted:
            self.exhausted_indices.add(self.key_idx)
        for offset in range(1, len(self.gemini_keys) + 1):
            cand = (self.key_idx + offset) % len(self.gemini_keys)
            if cand not in self.exhausted_indices:
                self.key_idx = cand
                return True
        return False

    def embed_batch_25(self, texts: List[str]) -> List[List[float]]:
        """Embeds texts via batchEmbedContents in batches of 25 with 30s timeout and 4 retries."""
        all_embeddings: List[List[float]] = []
        total_batches = (len(texts) + BATCH_SIZE - 1) // BATCH_SIZE

        for b_idx in range(total_batches):
            batch_texts = texts[b_idx * BATCH_SIZE : (b_idx + 1) * BATCH_SIZE]
            requests_payload = [
                {
                    "model": "models/gemini-embedding-001",
                    "content": {"parts": [{"text": t[:6000]}]},
                    "taskType": "RETRIEVAL_DOCUMENT",
                    "outputDimensionality": 768,
                }
                for t in batch_texts
            ]

            batch_embs: Optional[List[List[float]]] = None
            last_err: Optional[Exception] = None
            for attempt in range(MAX_RETRIES + 1):
                active_key = self.gemini_keys[self.key_idx]
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"gemini-embedding-001:batchEmbedContents?key={active_key}"
                )
                try:
                    resp = self.http.post(url, json={"requests": requests_payload})
                    if resp.status_code == 200:
                        embs = [item["values"] for item in resp.json().get("embeddings", [])]
                        if len(embs) == len(batch_texts):
                            batch_embs = embs
                            break
                        last_err = RuntimeError(f"Embedding count mismatch: got {len(embs)} expected {len(batch_texts)}")
                    elif resp.status_code == 401:
                        last_err = RuntimeError("Gemini API key unauthorized (401)")
                        if self._rotate_key(mark_exhausted=True):
                            continue
                        raise last_err
                    elif resp.status_code == 429:
                        body_low = resp.text.lower()
                        is_daily = "per day" in body_low or "requestsperday" in body_low
                        if is_daily:
                            if self._rotate_key(mark_exhausted=True):
                                continue
                            raise RuntimeError("Daily Gemini embedding quota exhausted across all keys.")
                        last_err = RuntimeError("Gemini embedding 429 rate limit")
                        self._rotate_key(mark_exhausted=False)
                        wait_s = 2.0 ** (attempt + 1)
                        try:
                            for d in resp.json().get("details", []):
                                if "retryDelay" in d:
                                    wait_s = max(wait_s, float(str(d["retryDelay"]).rstrip("s")) + 1.0)
                        except Exception:
                            pass
                        if attempt < MAX_RETRIES:
                            time.sleep(wait_s)
                            continue
                    else:
                        last_err = RuntimeError(f"Gemini embedding HTTP {resp.status_code}: {resp.text[:160]}")
                except Exception as exc:
                    last_err = exc

                if attempt < MAX_RETRIES:
                    time.sleep(2.0 ** attempt)

            if batch_embs is None:
                raise RuntimeError(f"batchEmbedContents failed after {MAX_RETRIES} retries: {last_err}")

            all_embeddings.extend(batch_embs)
            if b_idx < total_batches - 1:
                time.sleep(float(os.getenv("EMBED_BATCH_DELAY", str(INTER_BATCH_DELAY_S))))

        return all_embeddings

    def _pinecone_post_with_retry(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.index_host}{path}"
        headers = {
            "Api-Key": self.pinecone_api_key,
            "Content-Type": "application/json",
        }
        last_err: Optional[Exception] = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = self.http.post(url, headers=headers, json=payload)
                if resp.status_code == 200:
                    return resp.json() if resp.text.strip() else {}
                last_err = RuntimeError(f"Pinecone {path} HTTP {resp.status_code}: {resp.text[:160]}")
                if resp.status_code < 500 and resp.status_code != 429:
                    raise last_err
            except Exception as exc:
                last_err = exc
            if attempt < MAX_RETRIES:
                time.sleep(2.0 ** attempt)
        raise RuntimeError(f"Pinecone {path} failed after {MAX_RETRIES} retries: {last_err}")

    def delete_exact_ids(self, ids: List[str], namespace: str) -> None:
        """Deletes ONLY explicit vector IDs from Pinecone (never filter/prefix/deleteAll)."""
        if not ids:
            return
        for i in range(0, len(ids), BATCH_SIZE):
            batch_ids = ids[i : i + BATCH_SIZE]
            self._pinecone_post_with_retry(
                "/vectors/delete",
                {"ids": batch_ids, "namespace": namespace},
            )
            if i + BATCH_SIZE < len(ids):
                time.sleep(INTER_BATCH_DELAY_S)

    def upsert_chunks_25(self, chunks: List[Dict[str, Any]], embeddings: List[List[float]], namespace: str) -> None:
        """Upserts vectors in batches of 25 with 1.2s inter-batch delay."""
        vectors = []
        for c, emb in zip(chunks, embeddings):
            content_str = c.get("content", "")
            content_sha = c.get("content_sha256") or hashlib.sha256(content_str.encode("utf-8")).hexdigest()
            vectors.append({
                "id": c["id"],
                "values": emb,
                "metadata": {
                    "course": c.get("course", "CA"),
                    "level": c.get("level", ""),
                    "subject": c.get("subject", "General"),
                    "sub_subject": c.get("sub_subject", ""),
                    "doc_name": c.get("doc_name", ""),
                    "doc_type": c.get("doc_type", "chapter"),
                    "edition": c.get("edition", ""),
                    "edition_source": c.get("edition_source", ""),
                    "section": c.get("section_or_standard", ""),
                    "section_or_standard": c.get("section_or_standard", ""),
                    "chapter": c.get("chapter", ""),
                    "page_start": int(c.get("page_start", 0)) if str(c.get("page_start", "")).isdigit() else 0,
                    "page_end": int(c.get("page_end", 0)) if str(c.get("page_end", "")).isdigit() else 0,
                    "topic": c.get("topic", ""),
                    "content_sha256": content_sha,
                    "text": content_str,
                },
            })

        total_batches = (len(vectors) + BATCH_SIZE - 1) // BATCH_SIZE
        for b_idx in range(total_batches):
            batch_vecs = vectors[b_idx * BATCH_SIZE : (b_idx + 1) * BATCH_SIZE]
            self._pinecone_post_with_retry(
                "/vectors/upsert",
                {"vectors": batch_vecs, "namespace": namespace},
            )
            if b_idx < total_batches - 1:
                time.sleep(INTER_BATCH_DELAY_S)


def get_existing_doc_chunk_ids(
    db_path: str,
    namespace: str,
    doc_name: str,
    checkpoint: Dict[str, Any],
) -> Set[str]:
    """Collects existing chunk IDs for doc_name from staging FTS and checkpoint."""
    existing: Set[str] = set()
    cp_entry = checkpoint.get(doc_name)
    if isinstance(cp_entry, dict):
        cp_ns = cp_entry.get("namespace", namespace)
        if not cp_ns or cp_ns == namespace:
            existing.update(cp_entry.get("chunk_ids", []))

    if os.path.exists(db_path):
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            has_fts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_fts'"
            ).fetchone()
            if has_fts:
                rows = conn.execute(
                    "SELECT chunk_id FROM chunk_fts WHERE namespace = ? AND doc_name = ?",
                    (namespace, doc_name),
                ).fetchall()
                existing.update(r[0] for r in rows if r and r[0])
        finally:
            conn.close()

    return existing


def delete_fts_exact_ids(db_path: str, namespace: str, chunk_ids: List[str]) -> int:
    """Deletes ONLY the specified exact chunk_id rows in the target namespace."""
    if not chunk_ids:
        return 0
    conn = sqlite3.connect(db_path, timeout=15.0)
    deleted = 0
    try:
        with conn:
            for i in range(0, len(chunk_ids), 200):
                batch = chunk_ids[i : i + 200]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM chunk_fts WHERE namespace = ? AND chunk_id IN ({placeholders})",
                    [namespace, *batch],
                )
                deleted += cur.rowcount or 0
    finally:
        conn.close()
    return deleted


def upsert_fts_chunks(
    chunks: List[Dict[str, Any]],
    namespace: str,
    level: str,
    db_path: str,
) -> None:
    """Upserts parsed chunks into staging SQLite chunk_fts with strict namespace & level."""
    hybrid_search.init_fts_index(db_path)
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        with conn:
            for c in chunks:
                chunk_id = c["id"]
                conn.execute(
                    "DELETE FROM chunk_fts WHERE namespace = ? AND chunk_id = ?",
                    (namespace, chunk_id),
                )
                conn.execute(
                    """
                    INSERT INTO chunk_fts(
                        chunk_id, namespace, course, level, subject,
                        section_or_standard, doc_name, page_start, page_end, content
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk_id,
                        namespace,
                        "CA",
                        level,
                        c["subject"],
                        c.get("section_or_standard", ""),
                        c["doc_name"],
                        str(c.get("page_start", "")),
                        str(c.get("page_end", "")),
                        c["content"],
                    ),
                )
    finally:
        conn.close()


def should_skip_cached(
    fname: str,
    f_sha: str,
    expected_namespace: str,
    checkpoint: Dict[str, Any],
    db_path: str,
    force: bool,
) -> Tuple[bool, int]:
    """Checks whether a PDF is already cleanly ingested in both checkpoint and FTS."""
    if force:
        return False, 0
    entry = checkpoint.get(fname)
    if not isinstance(entry, dict) or not entry.get("ingested"):
        return False, 0
    if entry.get("file_sha256") != f_sha:
        return False, 0
    if entry.get("namespace") != expected_namespace:
        return False, 0
    if entry.get("parser_version") != PARSER_VERSION:
        return False, 0
    if entry.get("parser_settings_hash") != PARSER_SETTINGS_HASH:
        return False, 0
    if str(entry.get("status", "")).startswith("FAILED"):
        return False, 0

    expected_chunks = int(entry.get("chunks", 0))
    if expected_chunks <= 0 or not os.path.exists(db_path):
        return False, 0

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        has_fts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_fts'"
        ).fetchone()
        if not has_fts:
            return False, 0
        fts_cnt = conn.execute(
            "SELECT COUNT(*) FROM chunk_fts WHERE namespace = ? AND doc_name = ?",
            (expected_namespace, fname),
        ).fetchone()[0]
        if fts_cnt == expected_chunks:
            return True, expected_chunks
    finally:
        conn.close()
    return False, 0


def validate_staging_safety(raw_level: str) -> Tuple[str, str, str]:
    """Asserts staging DB and v2-* namespace isolation before any operation."""
    db_path = os.getenv("DB_PATH", "").strip()
    if not db_path or os.path.normpath(db_path) != os.path.normpath("data/app_staging.db"):
        raise AssertionError(
            f"FATAL SAFETY VIOLATION: DB_PATH must be 'data/app_staging.db', got '{db_path}'"
        )

    norm_level = syllabus.normalize_level("CA", raw_level)
    if norm_level not in ("Foundation", "Inter", "Final"):
        raise AssertionError(f"Unsupported CA level '{raw_level}'; expected foundation|inter|final")

    expected_namespace = syllabus.namespace("CA", norm_level)
    if not expected_namespace.startswith("v2-"):
        raise AssertionError(
            f"FATAL SAFETY VIOLATION: Staging namespace must start with 'v2-', got '{expected_namespace}'"
        )
    if expected_namespace in ("ca-foundation", "ca-inter", "ca-final"):
        raise AssertionError(
            f"FATAL SAFETY VIOLATION: Production namespace '{expected_namespace}' is protected!"
        )
    return db_path, norm_level, expected_namespace


def discover_target_files(
    norm_level: str,
    expected_namespace: str,
    subject_filter: str,
    include_amendments: bool,
) -> Tuple[List[Tuple[str, str, str, str, str, str, str, str, str, str]], List[Tuple[str, str, str]], List[str]]:
    """Discovers and filters PDFs for the target CA level."""
    root_dir = LEVEL_ROOT_DIRS[norm_level]
    if not os.path.isdir(root_dir):
        raise FileNotFoundError(f"Study materials root not found: {root_dir}")

    all_pdf_paths = []
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if d.lower() != "pyq"]
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                all_pdf_paths.append(os.path.join(dirpath, fn))

    target_files = []
    sha256_map: Dict[str, str] = {}
    duplicate_shas: List[Tuple[str, str, str]] = []
    ip_edition_cache: Dict[str, Optional[str]] = {}
    unknown_edition_files: List[str] = []

    for p in sorted(all_pdf_paths):
        fname = os.path.basename(p)
        subj, sub_subj, doc_type = map_file_to_subject_and_sub(p, norm_level, root_dir)
        if not subj:
            continue
        if doc_type == "amendment" and not include_amendments:
            continue

        if subject_filter:
            s_filter = subject_filter.lower().replace("_", "").replace(" ", "")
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

        target_files.append((
            p, fname, norm_level, subj, sub_subj or subj, doc_type,
            f_sha, expected_namespace, edition, edition_source,
        ))

    return target_files, duplicate_shas, unknown_edition_files


def _run_dry_run(
    target_files: List[Tuple[str, str, str, str, str, str, str, str, str, str]],
    workers: int,
    staging_db_full: str,
    expected_namespace: str,
    checkpoint: Dict[str, Any],
) -> None:
    """Executes dry-run parsing and prints chunk counts + stale orphan diagnostics."""
    print(f"Parsing {len(target_files)} PDFs in DRY RUN with {workers} workers...")
    t0 = time.time()
    results_map: Dict[str, Dict[str, Any]] = {}

    if workers > 1 and len(target_files) > 1:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            future_to_fn = {executor.submit(parse_worker, item): item[1] for item in target_files}
            for fut in as_completed(future_to_fn):
                res = fut.result()
                results_map[res["filename"]] = res
    else:
        for item in target_files:
            res = parse_worker(item)
            results_map[item[1]] = res

    elapsed = time.time() - t0
    results_summary = [results_map[item[1]] for item in target_files]

    total_chunks = 0
    total_words = 0
    stale_orphan_summary = []

    print(f"\n{'#':<4} | {'Filename':<34} | {'Subject':<28} | {'Chunks':<6} | {'Time':<6} | {'Status'}")
    print("-" * 105)
    for idx, r in enumerate(results_summary, start=1):
        chunks = r["chunks"]
        total_chunks += chunks
        total_words += r.get("words", 0)
        print(
            f"{idx:<4} | {r['filename']:<34} | {r['subject'][:28]:<28} | "
            f"{chunks:<6} | {r['parse_time_s']}s".ljust(6) + f" | {r['status']}"
        )
        existing_ids = get_existing_doc_chunk_ids(
            staging_db_full, expected_namespace, r["filename"], checkpoint
        )
        new_ids = {c["id"] for c in r.get("chunk_objs", [])}
        orphaned = sorted(existing_ids - new_ids)
        if orphaned:
            stale_orphan_summary.append((r["filename"], len(existing_ids), len(new_ids), orphaned))

    print("\n================================================================================")
    print(f"DRY RUN SUMMARY: {len(results_summary)} PDFs | {total_chunks} chunks | {total_words} words | {elapsed:.1f}s")
    if stale_orphan_summary:
        print("Stale Exact-ID Orphans Detected (would be deleted on live run):")
        for fn, old_n, new_n, orph in stale_orphan_summary:
            print(f"  - {fn}: {old_n} -> {new_n} chunks | {len(orph)} orphans ({orph[0]} .. {orph[-1]})")
    print("================================================================================")


def main() -> None:
    parser = argparse.ArgumentParser(description="Level-Agnostic CA RAG-v2 Live Staging Ingestion")
    parser.add_argument(
        "--level",
        type=str,
        default="inter",
        choices=["inter", "foundation", "final", "Inter", "Foundation", "Final"],
        help="CA exam level (default: inter)",
    )
    parser.add_argument("--subject", type=str, default="", help="Filter ingestion to a specific subject or folder")
    parser.add_argument(
        "--clean-stale-fts",
        action="store_true",
        help="Delete ONLY namespace='v2_verbatim' rows in staging DB",
    )
    parser.add_argument(
        "--include-amendments",
        action="store_true",
        help="Include amendment/corrigendum PDFs (default: off)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Parse and audit with zero writes or API calls")
    parser.add_argument("--force", action="store_true", help="Re-ingest even if already cached in checkpoint")
    parser.add_argument("--workers", type=int, default=4, help="Parser workers during --dry-run (default: 4)")
    args = parser.parse_args()

    db_path, norm_level, expected_namespace = validate_staging_safety(args.level)
    staging_db_full = os.path.join(repo_root, db_path)
    checkpoint_file = os.path.join(repo_root, "data", f"v2_{norm_level.lower()}_ingested.json")

    print("================================================================================")
    print(f"=== CA {norm_level.upper()} RAG-v2 STAGING INGESTION ENGINE ===")
    print("================================================================================")
    print(f"Target Database:    {db_path} (SAFETY VERIFIED)")
    print(f"Target Namespace:   {expected_namespace} (SAFETY VERIFIED)")
    print(f"Execution Mode:     {'DRY RUN (Zero writes, zero API cost)' if args.dry_run else 'LIVE INGESTION'}")
    print(f"Subject Filter:     {args.subject or 'ALL SUBJECTS'}")
    print(f"Include Amendments: {args.include_amendments}")
    print(f"Checkpoint Path:    data/v2_{norm_level.lower()}_ingested.json")
    print(f"Parser Version:     {PARSER_VERSION} ({PARSER_SETTINGS_HASH})")
    print("================================================================================\n")

    # --- Stale v2_verbatim FTS Inspection / Cleaning ---
    if os.path.exists(staging_db_full):
        conn = sqlite3.connect(
            f"file:{staging_db_full}?mode=ro" if args.dry_run else staging_db_full,
            uri=args.dry_run,
        )
        try:
            has_fts = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_fts'"
            ).fetchone()
            stale_fts_cnt = (
                conn.execute("SELECT COUNT(*) FROM chunk_fts WHERE namespace = 'v2_verbatim'").fetchone()[0]
                if has_fts
                else 0
            )
            if args.clean_stale_fts:
                if args.dry_run:
                    print(f"[*] --clean-stale-fts (DRY RUN): Detected {stale_fts_cnt} rows with namespace='v2_verbatim'. No deletion.\n")
                elif has_fts:
                    print(f"[*] --clean-stale-fts: Deleting {stale_fts_cnt} rows where namespace='v2_verbatim'...")
                    conn.execute("DELETE FROM chunk_fts WHERE namespace = 'v2_verbatim'")
                    conn.commit()
                    print(f"[+] Purged {stale_fts_cnt} stale 'v2_verbatim' rows from chunk_fts.\n")
        finally:
            conn.close()

    # --- Discovery ---
    target_files, duplicate_shas, unknown_edition_files = discover_target_files(
        norm_level=norm_level,
        expected_namespace=expected_namespace,
        subject_filter=args.subject,
        include_amendments=args.include_amendments,
    )
    print(f"Target Content PDFs Found: {len(target_files)}")
    print(f"SHA-256 Duplicates Found:  {len(duplicate_shas)}")
    print(f"Edition Unknown Files:     {len(unknown_edition_files)}")
    if duplicate_shas:
        for f1, f2, h in duplicate_shas:
            print(f"  WARNING: Duplicate content {f1} == {f2} ({h[:12]}...)")
    print()

    if not target_files:
        print("No matching PDFs found. Exiting.")
        return

    checkpoint = load_checkpoint(checkpoint_file)

    if args.dry_run:
        _run_dry_run(
            target_files=target_files,
            workers=args.workers,
            staging_db_full=staging_db_full,
            expected_namespace=expected_namespace,
            checkpoint=checkpoint,
        )
        return

    # --- Live Sequential Ingestion ---
    gemini_keys = _collect_gemini_keys()
    pinecone_key = os.getenv("PINECONE_API_KEY", "").strip()
    pinecone_host = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST).strip()
    client = LiveIngestionClient(gemini_keys, pinecone_key, pinecone_host)

    total_files = len(target_files)
    consecutive_failures = 0
    succeeded = 0
    skipped = 0
    failed = 0
    total_chunks_ingested = 0

    try:
        for idx, item in enumerate(target_files, start=1):
            fname = item[1]
            f_sha = item[6]
            file_t0 = time.time()

            is_cached, cached_cnt = should_skip_cached(
                fname=fname,
                f_sha=f_sha,
                expected_namespace=expected_namespace,
                checkpoint=checkpoint,
                db_path=staging_db_full,
                force=args.force,
            )
            if is_cached:
                skipped += 1
                print(f"[{idx}/{total_files}] {fname} | {cached_cnt} chunks | CACHED SKIP | 0.0s", flush=True)
                continue

            res = parse_worker(item)
            if res.get("error"):
                failed += 1
                consecutive_failures += 1
                print(
                    f"[{idx}/{total_files}] {fname} | 0 chunks | PARSE FAILED: {res['error']} | {time.time() - file_t0:.1f}s",
                    flush=True,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise RuntimeError(
                        f"Aborting after {MAX_CONSECUTIVE_FAILURES} consecutive PDF failures."
                    )
                continue

            chunk_objs = res.get("chunk_objs", [])
            if not chunk_objs:
                checkpoint[fname] = build_checkpoint_entry(res, namespace=expected_namespace, ingested=True)
                save_checkpoint(checkpoint_file, checkpoint)
                print(
                    f"[{idx}/{total_files}] {fname} | 0 chunks | FTS SKIP | Pinecone SKIP | {time.time() - file_t0:.1f}s",
                    flush=True,
                )
                consecutive_failures = 0
                succeeded += 1
                continue

            try:
                # 1. Exact-ID stale orphan cleanup before upserting
                existing_ids = get_existing_doc_chunk_ids(
                    staging_db_full, expected_namespace, fname, checkpoint
                )
                new_ids = {c["id"] for c in chunk_objs}
                orphaned_ids = sorted(existing_ids - new_ids)
                if orphaned_ids:
                    client.delete_exact_ids(orphaned_ids, namespace=expected_namespace)
                    delete_fts_exact_ids(staging_db_full, expected_namespace, orphaned_ids)
                    print(
                        f"  [*] Cleaned {len(orphaned_ids)} orphaned exact IDs for {fname} "
                        f"({orphaned_ids[0]}..{orphaned_ids[-1]})",
                        flush=True,
                    )

                # 2. Embed in batches of 25
                texts = [c["content"] for c in chunk_objs]
                embeddings = client.embed_batch_25(texts)

                # 3. Upsert to Pinecone in batches of 25
                client.upsert_chunks_25(chunk_objs, embeddings, namespace=expected_namespace)

                # 4. Upsert to staging SQLite FTS5
                upsert_fts_chunks(
                    chunk_objs,
                    namespace=expected_namespace,
                    level=norm_level,
                    db_path=staging_db_full,
                )

                # 5. Atomic checkpoint save immediately after each completed PDF
                checkpoint[fname] = build_checkpoint_entry(res, namespace=expected_namespace, ingested=True)
                save_checkpoint(checkpoint_file, checkpoint)

                elapsed_s = time.time() - file_t0
                total_chunks_ingested += len(chunk_objs)
                succeeded += 1
                consecutive_failures = 0
                print(
                    f"[{idx}/{total_files}] {fname} | {len(chunk_objs)} chunks | FTS OK | Pinecone OK | {elapsed_s:.1f}s",
                    flush=True,
                )
            except Exception as err:
                failed += 1
                consecutive_failures += 1
                print(
                    f"[{idx}/{total_files}] {fname} | {len(chunk_objs)} chunks | FAILED: {err} | {time.time() - file_t0:.1f}s",
                    flush=True,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise RuntimeError(
                        f"Aborting after {MAX_CONSECUTIVE_FAILURES} consecutive PDF failures."
                    )
    finally:
        client.close()

    print("\n================================================================================")
    print(
        f"INGESTION COMPLETE ({norm_level} -> {expected_namespace}): "
        f"succeeded={succeeded}, skipped={skipped}, failed={failed}, chunks_ingested={total_chunks_ingested}"
    )
    print("================================================================================")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
