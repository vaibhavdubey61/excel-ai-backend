#!/usr/bin/env python3
"""
scripts/smoke_test_inter.py

Post-indexing live smoke test for CA Intermediate RAG-v2 (`v2-ca-inter` + `data/app_staging.db`).
Tests:
  - 1 real PYQ per CA Inter paper (6 papers):
      1. Advanced Accounting (AS 2)
      2. Corporate and Other Laws (Section 68)
      3. Taxation (Section 115BAC)
      4. Cost and Management Accounting (Standard Costing variances)
      5. Auditing and Ethics (SA 315)
      6. Financial Management & Strategic Management (SM Globalisation)
  - 1 multi-question mini-test (3 questions across papers)

Usage:
  python scripts/smoke_test_inter.py
"""
import argparse
import os
import re
import sys
import time
from typing import Any, Dict, List

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)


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

# Enforce staging isolation
db_path = os.getenv("DB_PATH", "").strip()
if not db_path or os.path.normpath(db_path) != os.path.normpath("data/app_staging.db"):
    raise AssertionError(f"SAFETY ABORT: DB_PATH must be 'data/app_staging.db', got '{db_path}'")
os.environ.setdefault("PINECONE_NAMESPACE_PREFIX", "v2-")

from fastapi.testclient import TestClient
import syllabus
from app import app

ns = syllabus.namespace("CA", "Inter")
if ns != "v2-ca-inter":
    raise AssertionError(f"SAFETY ABORT: Expected namespace 'v2-ca-inter', got '{ns}'")


SMOKE_CASES: List[Dict[str, Any]] = [
    {
        "id": "P1-AS2",
        "paper": "Paper 1: Advanced Accounting",
        "query": "Explain the measurement of inventories and determination of Net Realisable Value (NRV) under AS 2.",
        "expected_terms": ["lower of cost", "net realisable value", "AS 2"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "P2-Sec68",
        "paper": "Paper 2: Corporate & Other Laws",
        "query": "What are the statutory conditions, sources, and debt-equity limit for buy-back of shares under Section 68 of the Companies Act, 2013?",
        "expected_terms": ["68", "free reserves", "25%", "2:1"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "P3-115BAC",
        "paper": "Paper 3: Taxation",
        "query": "Explain the default concessional tax slab rates and Section 87A rebate for individuals under Section 115BAC.",
        "expected_terms": ["115BAC", "87A"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "P4-CostVar",
        "paper": "Paper 4: Cost & Management Accounting",
        "query": "Standard cost: SQ = 500 kg @ ₹20/kg. Actual: AQ = 480 kg @ ₹22/kg. Compute Material Cost Variance, Material Price Variance, and Material Usage Variance.",
        "expected_terms": ["560", "960", "400"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "P5-SA315",
        "paper": "Paper 5: Auditing & Ethics",
        "query": "What are the risk assessment procedures and components of internal control under SA 315?",
        "expected_terms": ["SA 315", "risk"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "P6-SMGlob",
        "paper": "Paper 6B: Strategic Management",
        "query": "Why do companies go global? Explain the drivers and stages of globalisation in Strategic Management.",
        "expected_terms": ["global", "market"],
        "require_pdf_citation": True,
        "multi_question": False,
    },
    {
        "id": "MULTI-MINI",
        "paper": "Multi-Question Mini Test",
        "query": (
            "Solve this whole test:\n"
            "Q1. State the permissible sources for buy-back of shares under Section 68(1) of Companies Act, 2013.\n"
            "Q2. What is the definition of Net Realisable Value (NRV) under AS 2?\n"
            "Q3. Write the formula for Material Price Variance and Labour Rate Variance."
        ),
        "expected_terms": ["Question 1", "Question 2", "Question 3", "68", "realisable", "MPV"],
        "require_pdf_citation": True,
        "multi_question": True,
    },
]


def evaluate_case(client: TestClient, case: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.time()
    resp = client.post(
        "/api/chat",
        data={
            "message": case["query"],
            "course": "CA",
            "level": "Inter",
            "stream": "false",
            "debug": "true",
        },
    )
    elapsed = time.time() - t0
    if resp.status_code != 200:
        return {
            "id": case["id"],
            "paper": case["paper"],
            "passed": False,
            "source_mode": f"HTTP {resp.status_code}",
            "chunks": 0,
            "elapsed": elapsed,
            "notes": resp.text[:120],
        }

    data = resp.json()
    reply = data.get("reply", "")
    reply_low = reply.lower()
    source_mode = data.get("source_mode", "unknown")
    chunks_cnt = data.get("debug", {}).get("chunks_count", 0)

    failures = []
    if source_mode not in ("material", "partial"):
        failures.append(f"source_mode={source_mode}")

    missing_terms = []
    for term in case["expected_terms"]:
        t_low = term.lower()
        if t_low == "question 1":
            if not re.search(r"(?:question\s*1|\bq\.?\s*1\b)", reply_low):
                missing_terms.append(term)
        elif t_low == "question 2":
            if not re.search(r"(?:question\s*2|\bq\.?\s*2\b)", reply_low):
                missing_terms.append(term)
        elif t_low == "question 3":
            if not re.search(r"(?:question\s*3|\bq\.?\s*3\b)", reply_low):
                missing_terms.append(term)
        elif t_low == "mpv":
            if "material price variance" not in reply_low and "mpv" not in reply_low:
                missing_terms.append(term)
        elif t_low not in reply_low:
            missing_terms.append(term)
    if missing_terms:
        failures.append(f"missing={missing_terms}")

    if case["require_pdf_citation"] and ".pdf" not in reply_low:
        failures.append("no .pdf citation in reply")

    if case["multi_question"] and "similarly" in reply_low:
        failures.append("shortcut 'similarly' detected")

    return {
        "id": case["id"],
        "paper": case["paper"],
        "passed": len(failures) == 0,
        "source_mode": source_mode,
        "chunks": chunks_cnt,
        "elapsed": elapsed,
        "notes": "OK" if not failures else "; ".join(failures),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="CA Inter Post-Indexing Live Smoke Test")
    parser.add_argument("--case", type=str, default="", help="Optional case ID prefix filter")
    args = parser.parse_args()

    cases = [c for c in SMOKE_CASES if not args.case or args.case.lower() in c["id"].lower()]
    client = TestClient(app)

    print("========================================================================================")
    print(f"CA INTERMEDIATE LIVE SMOKE TEST | DB={db_path} | Namespace={ns}")
    print("========================================================================================")

    results = []
    for case in cases:
        res = evaluate_case(client, case)
        results.append(res)

    print(f"\n{'ID':<11} | {'Paper':<34} | {'Mode':<9} | {'Chunks':<6} | {'Time':<6} | {'Result':<6} | {'Notes'}")
    print("-" * 115)
    for r in results:
        status = "PASS" if r["passed"] else "FAIL"
        print(
            f"{r['id']:<11} | {r['paper'][:34]:<34} | {r['source_mode']:<9} | "
            f"{r['chunks']:<6} | {r['elapsed']:>4.1f}s | {status:<6} | {r['notes']}"
        )

    passed_cnt = sum(1 for r in results if r["passed"])
    print("\n========================================================================================")
    print(f"SMOKE TEST SUMMARY: {passed_cnt}/{len(results)} PASSED")
    print("========================================================================================")
    if passed_cnt != len(results):
        sys.exit(1)


if __name__ == "__main__":
    main()
