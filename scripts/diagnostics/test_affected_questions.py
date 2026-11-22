import asyncio
import os
import sys
import structlog

# Add root
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

os.environ["DB_PATH"] = "data/app_staging.db"

# Parse .env
env_path = os.path.join(root_dir, ".env")
if os.path.exists(env_path):
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

import cloud_vector_store
import hybrid_search
import reranker
import syllabus

cloud_store = cloud_vector_store.CloudVectorStore(
    gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
    pinecone_api_key=os.getenv("PINECONE_API_KEY", ""),
    index_host=os.getenv("PINECONE_INDEX_HOST") or os.getenv("PINECONE_HOST", "")
)
ranker = reranker.get_reranker()

questions = [
    {
        "id": "Q02",
        "level": "ca-foundation",
        "subject": "Accounting",
        "query": "Explain the Prudence (Conservatism) concept in accounting with examples"
    },
    {
        "id": "Q03",
        "level": "ca-inter",
        "subject": "Corporate and Other Laws",
        "query": "What are the statutory conditions and source restrictions for buy-back of shares under Section 68 of the Companies Act, 2013?"
    },
    {
        "id": "Q04",
        "level": "ca-inter",
        "subject": "Taxation",
        "query": "Explain the default concessional tax rates and rebate under Section 115BAC for individuals"
    },
    {
        "id": "Q11",
        "level": "ca-inter",
        "subject": "Corporate and Other Laws",
        "query": "Explain the statutory requirements for Corporate Social Responsibility under Section 135 of Companies Act, 2013"
    },
    {
        "id": "Q12",
        "level": "ca-inter",
        "subject": "Direct Tax Laws",
        "query": "What is the presumptive taxation scheme for eligible businesses under Section 44AD of the Income-tax Act, 1961?"
    }
]

async def main():
    print("=" * 80)
    print("  TESTING 5 AFFECTED QUESTIONS FOR HYBRID RETRIEVAL & RERANKING")
    print("=" * 80)

    for q in questions:
        c_norm = syllabus.normalize_course("CA")
        l_norm = syllabus.normalize_level(c_norm, q["level"])
        ns = syllabus.namespace(c_norm, l_norm)
        level_param = l_norm.lower()

        # Hybrid retrieve
        try:
            candidates = await asyncio.wait_for(
                hybrid_search.hybrid_retrieve(
                    query=q["query"],
                    cloud_store=cloud_store,
                    namespace=ns,
                    level=level_param,
                    top_k=18,
                    db_path="data/app_staging.db"
                ),
                timeout=15.0
            )
            candidate_count = len(candidates)
            chunks = await ranker.rerank(
                query=q["query"],
                chunks=candidates,
                top_k=6,
                min_rerank_score=0.01
            )
            top_score = max([c.get("rerank_score", 0.0) for c in chunks], default=0.0)
            print(f"[{q['id']}] Level: {q['level']} ({ns}) | Pre-Rerank: {candidate_count} | Post-Rerank: {len(chunks)} | Top Rerank Score: {top_score:.4f}")
            for idx, c in enumerate(chunks[:2]):
                print(f"     #{idx+1} doc={c.get('doc_name')} sec={c.get('section')} score={c.get('rerank_score'):.4f}")
        except Exception as e:
            print(f"[{q['id']}] FAILED: {type(e).__name__}: {repr(e)}")

if __name__ == "__main__":
    asyncio.run(main())
