import os
import sys
import asyncio
import json

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
os.environ["DB_PATH"] = STAGING_DB
os.environ["PINECONE_NAMESPACE"] = "v2_verbatim"

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
import hybrid_search
import reranker

env_file = os.path.join(ROOT_DIR, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)

cloud_store = CloudVectorStore(
    gemini_api_key=GEMINI_KEY,
    pinecone_api_key=PINECONE_KEY,
    index_host=PINECONE_HOST
)

CALIBRATION_QUERIES = [
    # 12 In-syllabus / Benchmark Questions
    {"id": "Q01", "q": "What are the statutory conditions and source restrictions for buy-back of shares under Section 68 of Companies Act, 2013?", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_INDEXED"},
    {"id": "Q02", "q": "Explain what constitutes supply under Section 7 of the CGST Act, including activities without consideration in Schedule I.", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_INDEXED"},
    {"id": "Q03", "q": "What is valid consideration under the Indian Contract Act, 1872, and what are its essential rules?", "ns": "ca-foundation", "level": "Foundation", "expected": "MISSING_CHAPTER"},
    {"id": "Q04", "q": "Explain the Prudence (Conservatism) concept in accounting with suitable practical illustrations.", "ns": "ca-foundation", "level": "Foundation", "expected": "IN_SYLLABUS_NOT_INDEXED_IN_STAGING"},
    {"id": "Q05", "q": "Explain the default concessional tax rates and rebate under Section 87A for individuals under Section 115BAC.", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_PARTIAL"},
    {"id": "Q06", "q": "Standard cost: SQ = 500 kg @ ₹20/kg. Actual: AQ = 480 kg @ ₹22/kg. Compute Material Cost Variance, Material Price Variance, and Material Usage Variance.", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_NOT_INDEXED_IN_STAGING"},
    {"id": "Q07", "q": "What are the eligibility, qualifications, and disqualifications of an auditor as specified under Section 141 of Companies Act, 2013?", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_PARTIAL"},
    {"id": "Q08", "q": "Explain the classification criteria for financial assets under Ind AS 109 between Amortised Cost, FVTOCI, and FVTPL.", "ns": "ca-final", "level": "Final", "expected": "IN_SYLLABUS_FINAL"},
    {"id": "Q09", "q": "What is the Arm's Length Price determination methodology under Section 92C of the Income Tax Act for international transactions?", "ns": "ca-final", "level": "Final", "expected": "IN_SYLLABUS_FINAL"},
    {"id": "Q10", "q": "Accounting Standard AS 16 borrowing costs qualifying asset conditions.", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_PARTIAL"},
    {"id": "Q11", "q": "Explain the statutory requirements for Corporate Social Responsibility (CSR) under Section 135 of the Companies Act, 2013.", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_PARTIAL"},
    {"id": "Q12", "q": "What is the presumptive taxation scheme for eligible businesses under Section 44AD of the Income Tax Act?", "ns": "v2_verbatim", "level": "Inter", "expected": "IN_SYLLABUS_PARTIAL"},
    # 4 Negative / Out-of-syllabus Queries
    {"id": "NEG1", "q": "Who won the 2023 Cricket World Cup?", "ns": "v2_verbatim", "level": "Inter", "expected": "OUT_OF_SYLLABUS"},
    {"id": "NEG2", "q": "Best recipe for paneer butter masala with authentic restaurant taste", "ns": "v2_verbatim", "level": "Inter", "expected": "OUT_OF_SYLLABUS"},
    {"id": "NEG3", "q": "Explain the classification criteria for financial assets under Ind AS 109 between Amortised Cost, FVTOCI, and FVTPL.", "ns": "ca-foundation", "level": "Foundation", "expected": "CROSS_LEVEL_MISMATCH"},
    {"id": "NEG4", "q": "What are the essential elements of a valid contract under Section 10 of the Indian Contract Act, 1872?", "ns": "ca-foundation", "level": "Foundation", "expected": "MISSING_CHAPTER"}
]

async def run_calibration():
    print("=" * 115)
    print("  RERANKER THRESHOLD CALIBRATION BENCHMARK (FlashRank ms-marco-TinyBERT-L-2-v2)")
    print(f"  Target DB: {STAGING_DB}")
    print("=" * 115)
    print(f"{'ID':<6} | {'Level':<10} | {'Expected Class':<24} | {'Dense':<6} | {'FTS':<6} | {'Rerank':<8} | {'Top Doc / Section':<38}")
    print("-" * 115)

    ranker = reranker.get_reranker()

    for item in CALIBRATION_QUERIES:
        qid = item["id"]
        q = item["q"]
        ns = item["ns"]
        lvl = item["level"]
        exp = item["expected"]

        # Run hybrid retrieval
        try:
            candidates = await hybrid_search.hybrid_retrieve(
                query=q,
                cloud_store=cloud_store,
                namespace=ns,
                level=lvl,
                top_k=15,
                db_path=STAGING_DB
            )
        except Exception as e:
            candidates = []

        if not candidates:
            print(f"{qid:<6} | {lvl:<10} | {exp:<24} | {'0.000':<6} | {'0.000':<6} | {'0.0000':<8} | {'[No candidates retrieved]':<38}")
            continue

        # Run reranker without pre-filtering
        reranked = await ranker.rerank(query=q, chunks=candidates, top_k=5, min_score=None)

        top_chunk = reranked[0] if reranked else candidates[0]
        dense_s = float(top_chunk.get("score", 0.0))
        fts_s = float(top_chunk.get("fts_score", 0.0)) if top_chunk.get("fts_score") is not None else 0.0
        rerank_s = float(top_chunk.get("rerank_score", 0.0))
        doc_preview = f"{top_chunk.get('doc_name', '')[:20]} {top_chunk.get('section', '')[:16]}"

        print(f"{qid:<6} | {lvl:<10} | {exp:<24} | {dense_s:.3f}  | {fts_s:.3f}  | {rerank_s:.4f}   | {doc_preview:<38}")

if __name__ == "__main__":
    asyncio.run(run_calibration())
