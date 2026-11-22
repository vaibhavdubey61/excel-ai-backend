#!/usr/bin/env python3
"""
scripts/eval_verbatim.py

Phase 1 Evaluation Script:
Evaluates CA exam benchmark questions against data/app_staging.db using /api/chat (debug=true).
Measures:
1. Retrieved chunk count, dense scores, and reranker scores
2. Verbatim phrase overlap % between retrieved chunks and Section 1 output
3. Two-section format compliance (Section 1 Exact Provision vs Section 2 Simple Explanation)
4. Retrieval mode breakdown (material vs partial vs fallback)
"""
import os
import sys
import re
import json
import time
from typing import List, Dict, Any, Set

# Ensure project root is in sys.path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force staging database for isolation
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
if not os.environ.get("DB_PATH"):
    os.environ["DB_PATH"] = STAGING_DB

if not os.environ.get("DISABLE_MODEL_FAILOVER"):
    os.environ["DISABLE_MODEL_FAILOVER"] = "true"

# Abort safety guard: never run against production data/app.db unless ALLOW_PROD_DB=1
resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db and os.environ.get("ALLOW_PROD_DB") != "1":
    sys.exit(f"CRITICAL SAFETY ABORT: Script attempted to run against production database ({resolved_db}). Set ALLOW_PROD_DB=1 to override.")

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from app import app as fastapi_app
from scripts.eval_questions import BENCHMARK_QUESTIONS
from scripts.metrics import extract_section1, quote_verbatim_rate, quoted_word_share, compute_all_metrics

# Add 2 more high-yield statutory questions for a total of 12 questions
ADDITIONAL_QUESTIONS = [
    {
        "id": 11,
        "course": "CA",
        "level": "Inter",
        "subject": "Corporate and Other Laws",
        "question": "Explain the statutory requirements for Corporate Social Responsibility (CSR) under Section 135 of the Companies Act, 2013."
    },
    {
        "id": 12,
        "course": "CA",
        "level": "Inter",
        "subject": "Direct Tax Laws",
        "question": "What is the presumptive taxation scheme for eligible businesses under Section 44AD of the Income Tax Act?"
    }
]

ALL_QUESTIONS = BENCHMARK_QUESTIONS + ADDITIONAL_QUESTIONS

def extract_ngrams(text: str, n: int = 4) -> Set[str]:
    """Extract lowercase alphanumeric word n-grams from text."""
    words = re.findall(r'[a-zA-Z0-9]+', text.lower())
    if len(words) < n:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i+n]) for i in range(len(words) - n + 1)}

def compute_verbatim_overlap(section1_text: str, chunks_text: str, n: int = 4) -> float:
    """Computes percentage of n-grams in Section 1 that occur verbatim in the retrieved chunks."""
    sec1_ngrams = extract_ngrams(section1_text, n)
    if not sec1_ngrams:
        return 0.0
    chunk_ngrams = extract_ngrams(chunks_text, n)
    if not chunk_ngrams:
        return 0.0
    matched = sec1_ngrams.intersection(chunk_ngrams)
    return round((len(matched) / len(sec1_ngrams)) * 100.0, 2)

def extract_section1(text: str) -> str:
    """Extracts content between Section 1 and Section 2 headers."""
    m = re.search(r'(?:###\s*)?Section 1[^\n]*\n([\s\S]*?)(?:(?:###\s*)?Section 2|\Z)', text, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return text[:len(text)//2]

def run_evaluation():
    print(f"=== Running Phase 1 Verbatim Grounding Evaluation ===")
    print(f"Target DB: {os.environ.get('DB_PATH')}")
    print(f"Total Questions: {len(ALL_QUESTIONS)}\n")

    client = TestClient(fastapi_app)
    results: List[Dict[str, Any]] = []

    for q in ALL_QUESTIONS:
        qid = q["id"]
        course = q["course"]
        level = q["level"]
        subject = q.get("subject", "")
        question_text = q["question"]

        print(f"[{qid:02d}/{len(ALL_QUESTIONS):02d}] Evaluating {course} {level} - {subject}...")
        payload = {
            "message": question_text,
            "course": course,
            "level": level,
            "stream": "false",
            "debug": "true"
        }

        t0 = time.time()
        try:
            resp = client.post("/api/chat", data=payload)
            elapsed = round(time.time() - t0, 2)
            if resp.status_code != 200:
                print(f"   -> HTTP {resp.status_code}: {resp.text[:100]}")
                results.append({
                    "id": qid,
                    "subject": subject,
                    "status": "error",
                    "http_status": resp.status_code,
                    "elapsed": elapsed
                })
                continue

            data = resp.json()
            reply = data.get("reply", "")
            debug_info = data.get("debug", {})
            retrieval_mode = debug_info.get("source_mode") or debug_info.get("retrieval_mode", "unknown")
            top_score = debug_info.get("top_rerank_score", debug_info.get("top_score", 0.0))
            candidate_count = debug_info.get("candidate_count", 0)
            model_used = debug_info.get("model_used") or "unknown"
            chunks = debug_info.get("chunks", [])

            # Format check: non-fallback MUST have 2 sections; fallback MUST NOT have section headers
            is_fallback = (retrieval_mode == "fallback")
            has_section1 = bool(re.search(r'Section 1\s*[—\-:]\s*Exact ICAI', reply, re.IGNORECASE))
            has_section2 = bool(re.search(r'Section 2\s*[—\-:]', reply, re.IGNORECASE))
            if is_fallback:
                two_section_valid = (not has_section1 and not has_section2)
            else:
                two_section_valid = (has_section1 and has_section2)

            # Verbatim overlap and shared metrics calculation
            section1_content = extract_section1(reply) if not is_fallback else ""
            all_chunks_text = "\n".join([(c.get("content") or c.get("snippet", "")) for c in chunks])
            metrics = compute_all_metrics(section1_content, all_chunks_text) if (chunks and not is_fallback) else {
                "quote_verbatim_rate": None,
                "quoted_word_share": 0.0,
                "total_quotes": 0
            }
            overlap_pct = compute_verbatim_overlap(section1_content, all_chunks_text, n=4) if (chunks and not is_fallback) else 0.0

            q_rate_str = f"{metrics['quote_verbatim_rate']:.1f}%" if metrics["quote_verbatim_rate"] is not None else "n/a"

            res_entry = {
                "id": qid,
                "course": course,
                "level": level,
                "subject": subject,
                "elapsed_ms": int(elapsed * 1000),
                "retrieval_mode": retrieval_mode,
                "top_score": round(top_score, 4),
                "candidate_count": candidate_count,
                "chunks_count": len(chunks),
                "model_used": model_used,
                "has_section1": has_section1,
                "has_section2": has_section2,
                "two_section_valid": two_section_valid,
                "section1_overlap_pct": overlap_pct,
                "quote_verbatim_rate": metrics["quote_verbatim_rate"],
                "quoted_word_share": metrics["quoted_word_share"],
                "total_quotes": metrics["total_quotes"],
                "reply_length": len(reply)
            }
            results.append(res_entry)

            flag = " [!] FEWER THAN 3 CHUNKS" if (retrieval_mode != "fallback" and len(chunks) < 3) else ""
            two_sec_disp = "True" if (not is_fallback and two_section_valid) else ("False (Fallback Expected)" if is_fallback else "False")
            print(f"   Pre: {candidate_count} | Post: {len(chunks)} | TopScore: {top_score:.4f} | Model: {model_used} | Mode: {retrieval_mode} | 2-Sec: {two_sec_disp} | QuoteRate: {q_rate_str} | WordShare: {metrics['quoted_word_share']:.1f}% | Latency: {int(elapsed*1000)}ms{flag}")

        except Exception as e:
            print(f"   -> Exception: {e}")
            results.append({
                "id": qid,
                "subject": subject,
                "status": "exception",
                "error": str(e)
            })

    # Summary metrics
    valid_results = [r for r in results if "retrieval_mode" in r]
    total = len(valid_results)
    if total == 0:
        print("No valid results collected!")
        return

    material_count = sum(1 for r in valid_results if r["retrieval_mode"] == "material")
    partial_count = sum(1 for r in valid_results if r["retrieval_mode"] == "partial")
    fallback_count = sum(1 for r in valid_results if r["retrieval_mode"] == "fallback")
    two_sec_count = sum(1 for r in valid_results if r["two_section_valid"])
    avg_score = sum(r["top_score"] for r in valid_results) / total
    grounded_results = [r for r in valid_results if r["chunks_count"] > 0]
    avg_overlap = (sum(r["section1_overlap_pct"] for r in grounded_results) / len(grounded_results)) if grounded_results else 0.0
    
    quote_rates = [r["quote_verbatim_rate"] for r in grounded_results if r.get("quote_verbatim_rate") is not None]
    avg_quote_rate = (sum(quote_rates) / len(quote_rates)) if quote_rates else 0.0
    avg_word_share = (sum(r.get("quoted_word_share", 0.0) for r in grounded_results) / len(grounded_results)) if grounded_results else 0.0

    latencies = sorted([r["elapsed_ms"] for r in valid_results])
    p50_latency = latencies[len(latencies) // 2] if latencies else 0
    p95_idx = min(int(len(latencies) * 0.95), len(latencies) - 1) if latencies else 0
    p95_latency = latencies[p95_idx] if latencies else 0

    print("\n" + "="*60)
    print("PHASE 1 VERBATIM EVALUATION SUMMARY")
    print("="*60)
    print(f"Total Evaluated Questions: {total}")
    print(f"Material Grounded:        {material_count} ({material_count/total*100:.1f}%)")
    print(f"Partial Grounded:         {partial_count} ({partial_count/total*100:.1f}%)")
    print(f"General Fallback:         {fallback_count} ({fallback_count/total*100:.1f}%)")
    print(f"Two-Section Format Valid: {two_sec_count} ({two_sec_count/total*100:.1f}%)")
    print(f"Average Top Score:        {avg_score:.4f}")
    print(f"Avg 4-Gram Overlap:       {avg_overlap:.2f}%")
    print(f"Avg Quote Verbatim Rate:  {avg_quote_rate:.2f}%")
    print(f"Avg Quoted Word Share:    {avg_word_share:.2f}%")
    print(f"Latency p50:              {p50_latency}ms")
    print(f"Latency p95:              {p95_latency}ms")
    print("="*60)

    # Save detailed evaluation report
    out_path = os.path.join(ROOT_DIR, "eval_phase1_results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "summary": {
                "total": total,
                "material_count": material_count,
                "partial_count": partial_count,
                "fallback_count": fallback_count,
                "two_section_valid_pct": round(two_sec_count/total*100, 1),
                "avg_top_score": round(avg_score, 4),
                "avg_section1_overlap_pct": round(avg_overlap, 2),
                "avg_quote_verbatim_rate": round(avg_quote_rate, 2),
                "avg_quoted_word_share": round(avg_word_share, 2)
            },
            "results": results
        }, f, indent=2)
    print(f"\nDetailed results saved to {out_path}")

if __name__ == "__main__":
    run_evaluation()
