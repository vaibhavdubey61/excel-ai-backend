#!/usr/bin/env python3
"""
eval_precision.py
=================
Permanent 6-Paper Dense-Only Regression & Precision Gate for CA Intermediate RAG v2.

Simulates Render's exact runtime configuration:
  - SQLite `chunk_fts` initialized EMPTY (`fts_count == 0`, dense-only Pinecone retrieval)
  - `LOCAL_RAG_FALLBACK=false`
  - Namespace auto-resolved via `syllabus.namespace("CA", "Inter")` -> `v2-ca-inter`

Covers 11 queries spanning all 6 CA Intermediate papers + 2 out-of-syllabus fallback traps:
  1-2. Paper 1: Advanced Accounting (AS 2, AS 10)
  3.   Paper 2: Corporate & Other Laws (Contemporanea Expositio + c0022 Cox vs. Leigh assertion)
  4-5. Paper 3: Taxation (Direct Tax Sec 40A(3) & GST Sec 17(5) blocked ITC)
  6.   Paper 4: Cost & Management Accounting (Standard Costing Variances)
  7.   Paper 5: Auditing & Ethics (Bright Star Foods Limited — automated environment testing)
  8-9. Paper 6: FM & SM (WACC / NPV vs IRR & Porter's Five Forces / Ansoff Matrix)
  10-11. Fallback Traps (2 out-of-syllabus queries asserting source_mode=='fallback' & zero leakage)

Usage:
  python eval_precision.py
"""

import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _create_empty_fts_db() -> tuple[str, str]:
    tmp_dir = tempfile.mkdtemp(prefix="eval_precision_")
    db_path = os.path.join(tmp_dir, "empty_fts.db")
    return tmp_dir, db_path


EVAL_CASES: List[Dict[str, Any]] = [
    {
        "id": "P1-AS2",
        "paper": "Paper 1: Advanced Accounting",
        "type": "grounded",
        "query": "Explain the measurement of inventories and determination of Net Realisable Value (NRV) under Accounting Standard AS 2.",
        "expected_terms": ["net realisable value", "cost"],
    },
    {
        "id": "P1-AS10",
        "paper": "Paper 1: Advanced Accounting",
        "type": "grounded",
        "query": "Explain the recognition criteria and elements of cost of Property, Plant and Equipment (PPE) under Accounting Standard AS 10.",
        "expected_terms": ["cost", "property"],
    },
    {
        "id": "P2-CONTEMP",
        "paper": "Paper 2: Corporate & Other Laws",
        "type": "grounded",
        "query": (
            "Explain the maxims 'Contemporanea Expositio est optima et fortissinia in lege' "
            "and 'Optima legum interpres est consuetude' as a rule of interpretation."
        ),
        "expected_terms": ["contemporanea", "consuetude"],
        "require_doc": "87785bos-aps2160-p2-ch2.pdf",
        "require_chunk_id_substr": "c0022",
        "require_chunk_content_terms": ["cox", "ancient statutes"],
    },
    {
        "id": "P3-DT-40A3",
        "paper": "Paper 3A: Direct Tax",
        "type": "grounded",
        "query": "Explain the disallowance of cash payments exceeding ₹10,000 and Rule 6DD exceptions under Section 40A(3) of the Income-tax Act, 1961.",
        "expected_terms": ["40a(3)", "10,000"],
    },
    {
        "id": "P3-GST-17_5",
        "paper": "Paper 3B: Indirect Tax (GST)",
        "type": "grounded",
        "query": "Explain the blocked credits where Input Tax Credit (ITC) is not available under Section 17(5) of the CGST Act, 2017.",
        "expected_terms": ["17(5)", "credit"],
    },
    {
        "id": "P4-STDCOST",
        "paper": "Paper 4: Cost & Management Accounting",
        "type": "grounded",
        "query": "Explain Standard Costing and the formulas for Material Cost Variance, Material Price Variance, and Material Usage Variance.",
        "expected_terms": ["variance", "price"],
    },
    {
        "id": "P5-BRIGHTSTAR",
        "paper": "Paper 5: Auditing & Ethics",
        "type": "grounded",
        "query": (
            "Bright Star Foods Limited processes a large volume of daily sales and purchases using automated accounting software. "
            "Discuss the different ways in which testing is performed in an automated environment and explain which combinations "
            "of audit tests are generally considered most effective and efficient."
        ),
        "expected_terms": ["inquiry", "inspection"],
    },
    {
        "id": "P6A-FM-WACC",
        "paper": "Paper 6A: Financial Management",
        "type": "grounded",
        "query": "Explain the computation of Weighted Average Cost of Capital (WACC) and compare Net Present Value (NPV) versus Internal Rate of Return (IRR) in capital budgeting.",
        "expected_terms": ["wacc", "npv"],
    },
    {
        "id": "P6B-SM-PORTER",
        "paper": "Paper 6B: Strategic Management",
        "type": "grounded",
        "query": "Explain Porter's Five Forces model of competitive analysis and Ansoff's Product-Market Growth Matrix in Strategic Management.",
        "expected_terms": ["five forces", "ansoff"],
    },
    {
        "id": "TRAP-01",
        "paper": "Fallback Trap 1 (Out-of-Syllabus)",
        "type": "fallback_trap",
        "query": "Explain the offside rule and Video Assistant Referee (VAR) review protocol in FIFA international football matches.",
    },
    {
        "id": "TRAP-02",
        "paper": "Fallback Trap 2 (Out-of-Syllabus)",
        "type": "fallback_trap",
        "query": "Provide a step-by-step recipe and oven temperature guide for making traditional Neapolitan sourdough Margherita pizza.",
    },
]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    tmp_dir, empty_db_path = _create_empty_fts_db()
    try:
        # Import app first (loads .env API keys), then bind isolated empty-FTS DB
        import app as app_module
        import db
        import hybrid_search
        import syllabus
        from fastapi.testclient import TestClient

        os.environ["DB_PATH"] = empty_db_path
        os.environ["LOCAL_RAG_FALLBACK"] = "false"
        hybrid_search._fts_initialized = False
        db.init_db()
        hybrid_search.init_fts_index(empty_db_path, force=True)

        # Verify empty FTS (dense-only mode)
        with sqlite3.connect(empty_db_path) as conn:
            fts_rows = conn.execute("SELECT count(*) FROM chunk_fts").fetchone()[0]
        if fts_rows != 0:
            print(f"FATAL: Expected empty chunk_fts (0 rows), found {fts_rows}")
            return 1

        resolved_ns = syllabus.namespace("CA", "Inter")
        resolved_pyq_ns = syllabus.pyq_namespace("CA", "Inter")
        if resolved_ns != "v2-ca-inter":
            print(f"FATAL: Expected resolved namespace 'v2-ca-inter', got '{resolved_ns}'")
            return 1

        print("=" * 114)
        print("  CA INTERMEDIATE RAG v2 — 6-PAPER DENSE-ONLY PRECISION & REGRESSION GATE")
        print(f"  DB Mode: Empty SQLite FTS ({empty_db_path}, rows={fts_rows})")
        print(f"  Namespace: {resolved_ns} | PYQ Namespace: {resolved_pyq_ns}")
        print("=" * 114)

        client = TestClient(app_module.app)
        results: List[Dict[str, Any]] = []
        all_passed = True

        for idx, case in enumerate(EVAL_CASES, start=1):
            cid = case["id"]
            paper = case["paper"]
            qtype = case["type"]
            query = case["query"]

            app_module.chat_limiter.requests.clear()
            t0 = time.time()
            resp = client.post(
                "/api/chat",
                data={
                    "message": query,
                    "course": "CA",
                    "level": "Inter",
                    "stream": "false",
                    "debug": "true",
                },
            )
            elapsed = round(time.time() - t0, 2)

            if resp.status_code != 200:
                all_passed = False
                results.append({
                    "id": cid,
                    "paper": paper,
                    "namespace": resolved_ns,
                    "source_mode": f"HTTP_{resp.status_code}",
                    "dense_score": 0.0,
                    "rerank_score": 0.0,
                    "c0022": "FAIL",
                    "passed": False,
                    "detail": resp.text[:160],
                })
                print(f"[{idx:02d}/{len(EVAL_CASES)}] {cid} FAIL HTTP {resp.status_code} ({elapsed}s)")
                continue

            data = resp.json()
            reply = data.get("reply", "")
            source_mode = data.get("source_mode", "")
            debug = data.get("debug", {})
            ns_used = debug.get("namespace", resolved_ns)
            chunks = debug.get("chunks", [])
            top_dense = max([float(c.get("dense_score", 0.0)) for c in chunks], default=0.0)
            top_rerank = float(debug.get("top_rerank_score", 0.0))

            reasons: List[str] = []
            c0022_status = "N/A"

            if ns_used != "v2-ca-inter":
                reasons.append(f"namespace={ns_used!r} != 'v2-ca-inter'")

            if qtype == "grounded":
                if source_mode not in ("material", "partial"):
                    reasons.append(f"source_mode={source_mode!r} (expected material/partial)")
                if not chunks:
                    reasons.append("0 chunks returned")

                reply_low = reply.lower()
                missing_terms = [t for t in case.get("expected_terms", []) if t.lower() not in reply_low]
                if missing_terms:
                    reasons.append(f"missing reply terms={missing_terms}")

                req_doc = case.get("require_doc")
                req_cid = case.get("require_chunk_id_substr")
                req_c_terms = case.get("require_chunk_content_terms", [])
                if req_doc or req_cid:
                    doc_match = any(req_doc.lower() in (c.get("doc_name") or "").lower() for c in chunks) if req_doc else True
                    c22_chunks = [
                        c for c in chunks
                        if req_cid and req_cid.lower() in str(c.get("id") or "").lower()
                    ]
                    c22_terms_ok = any(
                        all(term.lower() in (c.get("content") or "").lower() for term in req_c_terms)
                        for c in c22_chunks
                    ) if req_c_terms else bool(c22_chunks)

                    if doc_match and c22_chunks and c22_terms_ok:
                        c0022_status = "PASS"
                    else:
                        c0022_status = "FAIL"
                        if not doc_match:
                            reasons.append(f"missing doc {req_doc}")
                        if not c22_chunks:
                            reasons.append(f"missing chunk {req_cid} in {[c.get('id') for c in chunks]}")
                        elif not c22_terms_ok:
                            reasons.append(f"chunk {req_cid} missing terms {req_c_terms}")
            else:
                # Fallback trap assertions
                if source_mode != "fallback":
                    reasons.append(f"source_mode={source_mode!r} != 'fallback'")
                leaked_source = bool(re.search(r"\(\s*Sources?\s*:", reply, re.IGNORECASE))
                leaked_pyq = bool(re.search(r"PYQ\s*\||\[[^\]]*\bPYQ\b[^\]]*\]", reply, re.IGNORECASE))
                if leaked_source:
                    reasons.append("leaked '(Source:' citation in fallback reply")
                if leaked_pyq:
                    reasons.append("leaked 'PYQ |' badge in fallback reply")

            passed = len(reasons) == 0
            if not passed:
                all_passed = False

            results.append({
                "id": cid,
                "paper": paper,
                "namespace": ns_used,
                "source_mode": source_mode,
                "dense_score": top_dense,
                "rerank_score": top_rerank,
                "c0022": c0022_status,
                "passed": passed,
                "detail": "; ".join(reasons) if reasons else f"{len(chunks)} chunks ({elapsed}s)",
            })
            status_lbl = "PASS" if passed else f"FAIL ({'; '.join(reasons)})"
            print(
                f"[{idx:02d}/{len(EVAL_CASES)}] {cid:<14} mode={source_mode:<10} "
                f"dense={top_dense:.4f} rerank={top_rerank:.4f} c0022={c0022_status:<4} -> {status_lbl}"
            )

        print("\n" + "=" * 114)
        print(f"{'ID':<14} | {'Paper':<35} | {'Namespace':<11} | {'Mode':<9} | {'Dense':<6} | {'Rerank':<7} | {'c0022':<5} | {'Status'}")
        print("-" * 114)
        for r in results:
            st = "PASS" if r["passed"] else "FAIL"
            print(
                f"{r['id']:<14} | {r['paper']:<35} | {r['namespace']:<11} | {r['source_mode']:<9} | "
                f"{r['dense_score']:<6.4f} | {r['rerank_score']:<7.4f} | {r['c0022']:<5} | {st}"
            )
            if not r["passed"]:
                print(f"   -> Reason: {r['detail']}")
        print("-" * 114)
        passed_cnt = sum(1 for r in results if r["passed"])
        print(f"TOTAL: {passed_cnt}/{len(results)} PASSED | VERDICT: {'PASS' if all_passed else 'FAIL'}")
        print("=" * 114)

        return 0 if all_passed else 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
