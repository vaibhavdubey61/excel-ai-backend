#!/usr/bin/env python3
"""
scripts/compare_namespaces.py

Phase 2 Namespace Comparison Benchmark:
Compares retrieval quality, exact section precision, and verbatim quote coverage between:
- Baseline / Production Namespace ('ca-inter') - Legacy pypdf, page-boundary cuts, no tables
- Staging Verbatim Namespace ('v2_verbatim') - Unified PyMuPDF + pdfplumber tables, continuous chunking, hybrid BM25 + FlashRank reranking
"""
import os
import sys
import re
import json
import time
import asyncio
from typing import List, Dict, Any, Set

# Ensure project root is in sys.path
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force isolated staging DB
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
if not os.environ.get("DB_PATH"):
    os.environ["DB_PATH"] = STAGING_DB

# Abort safety guard: never run against production data/app.db unless ALLOW_PROD_DB=1
resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db and os.environ.get("ALLOW_PROD_DB") != "1":
    sys.exit(f"CRITICAL SAFETY ABORT: Script attempted to run against production database ({resolved_db}). Set ALLOW_PROD_DB=1 to override.")

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Load keys
env_file = os.path.join(ROOT_DIR, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
from ai_service import AIService, clean_student_reply
import hybrid_search
import reranker
from scripts.metrics import extract_section1, quote_verbatim_rate, quoted_word_share, compute_all_metrics

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)

cloud_store = CloudVectorStore(
    gemini_api_key=GEMINI_KEY,
    pinecone_api_key=PINECONE_KEY,
    index_host=PINECONE_HOST
)
ai_service = AIService()

COMPARISON_QUERIES = [
    {
        "id": 1,
        "query": "What are the statutory conditions and source restrictions for buy-back of shares under Section 68 of Companies Act, 2013?",
        "subject": "CA_Inter_Corporate_Law",
        "target_section": "Section 68"
    },
    {
        "id": 2,
        "query": "What are the rules regarding the time limit between two buy-back offers and debt-equity ratio under Section 68?",
        "subject": "CA_Inter_Corporate_Law",
        "target_section": "Section 68"
    },
    {
        "id": 3,
        "query": "Explain the statutory scope of Supply under Section 7 of the CGST Act, including activities treated as supply without consideration under Schedule I.",
        "subject": "CA_Inter_Taxation",
        "target_section": "Section 7"
    },
    {
        "id": 4,
        "query": "What activities are specified in Schedule II and Schedule III of the CGST Act as neither supply of goods nor supply of services?",
        "subject": "CA_Inter_Taxation",
        "target_section": "Schedule III"
    }
]

def extract_ngrams(text: str, n: int = 4) -> Set[str]:
    words = re.findall(r'[a-zA-Z0-9]+', text.lower())
    if len(words) < n:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i+n]) for i in range(len(words) - n + 1)}

def compute_verbatim_overlap(section1_text: str, chunks_text: str, n: int = 4) -> float:
    sec1_ngrams = extract_ngrams(section1_text, n)
    if not sec1_ngrams:
        return 0.0
    chunk_ngrams = extract_ngrams(chunks_text, n)
    if not chunk_ngrams:
        return 0.0
    matched = sec1_ngrams.intersection(chunk_ngrams)
    return round((len(matched) / len(sec1_ngrams)) * 100.0, 2)

def extract_section1(text: str) -> str:
    m = re.search(r'(?:###\s*)?Section 1[^\n]*\n([\s\S]*?)(?:(?:###\s*)?Section 2|\Z)', text, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return text[:len(text)//2]

async def run_query_on_namespace(query: str, namespace: str, use_hybrid: bool = False) -> Dict[str, Any]:
    t0 = time.time()
    if use_hybrid:
        candidates = await hybrid_search.hybrid_retrieve(
            query=query,
            cloud_store=cloud_store,
            namespace=namespace,
            top_k=18,
            db_path=STAGING_DB
        )
    else:
        raw = await cloud_store.query(query_text=query, namespace=namespace, top_k=18)
        candidates = list(raw)

    top_chunks = await reranker.rerank(query=query, chunks=candidates, top_k=6, min_score=0.48)
    retrieval_sec = round(time.time() - t0, 2)

    top_score = max([c.get("score", 0.0) for c in top_chunks], default=0.0)
    has_table = any("| ---" in (c.get("content") or "") for c in top_chunks)

    # LLM Generation
    t1 = time.time()
    gen_res = await ai_service.get_response(
        message=query,
        course="CA",
        level="Inter",
        context_chunks=top_chunks
    )
    gen_sec = round(time.time() - t1, 2)
    reply = gen_res.get("reply", "")
    sec1 = extract_section1(reply)
    all_chunks_text = "\n".join([(c.get("content") or "") for c in top_chunks])
    metrics = compute_all_metrics(sec1, all_chunks_text) if top_chunks else {
        "quote_verbatim_rate": 0.0,
        "quoted_word_share": 0.0,
        "total_quotes": 0
    }
    overlap_pct = compute_verbatim_overlap(sec1, all_chunks_text, n=4) if top_chunks else 0.0

    return {
        "namespace": namespace,
        "chunks_count": len(top_chunks),
        "top_score": round(top_score, 4),
        "has_markdown_table": has_table,
        "retrieval_time_sec": retrieval_sec,
        "generation_time_sec": gen_sec,
        "source": gen_res.get("source", "unknown"),
        "section1_overlap_pct": overlap_pct,
        "quote_verbatim_rate": metrics["quote_verbatim_rate"],
        "quoted_word_share": metrics["quoted_word_share"],
        "total_quotes": metrics["total_quotes"],
        "chunk_sections": [c.get("section", "Page ?") for c in top_chunks[:3]],
        "reply_preview": reply[:200]
    }

async def main():
    print("=" * 70)
    print("  PHASE 2: NAMESPACE COMPARISON BENCHMARK")
    print("  Namespace A: 'ca-inter'    (Legacy Production Namespace)")
    print("  Namespace B: 'v2_verbatim' (Staging Verbatim Layout + Hybrid RRF)")
    print("=" * 70)

    comparison_results = []

    for item in COMPARISON_QUERIES:
        qid = item["id"]
        q_text = item["query"]
        target = item["target_section"]

        print(f"\n[Q{qid}] Query: '{q_text}' (Target: {target})")

        # Test Namespace A: ca-inter (Legacy)
        print("  Evaluating Namespace A: 'ca-inter' (Legacy Dense)...")
        res_a = await run_query_on_namespace(q_text, namespace="ca-inter", use_hybrid=False)
        print(f"    -> Score: {res_a['top_score']} | Mode: {res_a['source']} | Overlap: {res_a['section1_overlap_pct']}% | Table: {res_a['has_markdown_table']}")

        # Test Namespace B: v2_verbatim (Staging Hybrid)
        print("  Evaluating Namespace B: 'v2_verbatim' (Hybrid BM25 + PyMuPDF)...")
        res_b = await run_query_on_namespace(q_text, namespace="v2_verbatim", use_hybrid=True)
        print(f"    -> Score: {res_b['top_score']} | Mode: {res_b['source']} | Overlap: {res_b['section1_overlap_pct']}% | QuoteRate: {res_b['quote_verbatim_rate']}% | WordShare: {res_b['quoted_word_share']}% | Table: {res_b['has_markdown_table']}")

        comparison_results.append({
            "id": qid,
            "query": q_text,
            "target": target,
            "legacy_production": res_a,
            "staging_verbatim": res_b
        })

    # Summary
    print("\n" + "=" * 70)
    print("  COMPARISON SUMMARY")
    print("=" * 70)
    avg_score_a = sum(r["legacy_production"]["top_score"] for r in comparison_results) / len(comparison_results)
    avg_score_b = sum(r["staging_verbatim"]["top_score"] for r in comparison_results) / len(comparison_results)
    avg_overlap_a = sum(r["legacy_production"]["section1_overlap_pct"] for r in comparison_results) / len(comparison_results)
    avg_overlap_b = sum(r["staging_verbatim"]["section1_overlap_pct"] for r in comparison_results) / len(comparison_results)
    avg_quote_rate_a = sum(r["legacy_production"]["quote_verbatim_rate"] for r in comparison_results) / len(comparison_results)
    avg_quote_rate_b = sum(r["staging_verbatim"]["quote_verbatim_rate"] for r in comparison_results) / len(comparison_results)
    avg_word_share_a = sum(r["legacy_production"]["quoted_word_share"] for r in comparison_results) / len(comparison_results)
    avg_word_share_b = sum(r["staging_verbatim"]["quoted_word_share"] for r in comparison_results) / len(comparison_results)
    tables_a = sum(1 for r in comparison_results if r["legacy_production"]["has_markdown_table"])
    tables_b = sum(1 for r in comparison_results if r["staging_verbatim"]["has_markdown_table"])

    print(f"Metric                        | Legacy 'ca-inter' | Staging 'v2_verbatim' | Difference")
    print(f"------------------------------|-------------------|-----------------------|------------")
    print(f"Avg Top Chunk Score           | {avg_score_a:.4f}            | {avg_score_b:.4f}              | {(avg_score_b - avg_score_a):+.4f}")
    print(f"Avg 4-Gram Overlap %          | {avg_overlap_a:.2f}%            | {avg_overlap_b:.2f}%             | {(avg_overlap_b - avg_overlap_a):+.2f}%")
    print(f"Avg Quote Verbatim Rate %     | {avg_quote_rate_a:.2f}%            | {avg_quote_rate_b:.2f}%             | {(avg_quote_rate_b - avg_quote_rate_a):+.2f}%")
    print(f"Avg Quoted Word Share %       | {avg_word_share_a:.2f}%            | {avg_word_share_b:.2f}%             | {(avg_word_share_b - avg_word_share_a):+.2f}%")
    print(f"Markdown Tables Preserved     | {tables_a}/{len(comparison_results)}                 | {tables_b}/{len(comparison_results)}                   | {(tables_b - tables_a):+d}")
    print("=" * 70)

    # Save to JSON
    out_file = os.path.join(ROOT_DIR, "eval_namespace_comparison.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(comparison_results, f, indent=2)
    print(f"Detailed comparison saved to {out_file}\n")

if __name__ == "__main__":
    asyncio.run(main())
