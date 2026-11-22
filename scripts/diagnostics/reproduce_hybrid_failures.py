import asyncio
import os
import sys
import traceback
import structlog

# Ensure root is in sys.path
root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

# Ensure DB_PATH is staging
os.environ["DB_PATH"] = "data/app_staging.db"

# Read .env
env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".env")
if os.path.exists(env_path):
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

import cloud_vector_store
import hybrid_search
import syllabus

cloud_store = cloud_vector_store.CloudVectorStore(
    gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
    pinecone_api_key=os.getenv("PINECONE_API_KEY", ""),
    index_host=os.getenv("PINECONE_INDEX_HOST") or os.getenv("PINECONE_HOST", "")
)

async def test_question(qid: str, query: str, level_in: str):
    print(f"\n==================== REPRODUCING {qid} ====================")
    c_norm = syllabus.normalize_course("CA")
    l_norm = syllabus.normalize_level(c_norm, level_in)
    ns = syllabus.namespace(c_norm, l_norm)
    level_norm = l_norm.lower().replace("ca-", "").strip()
    print(f"Query:     {query}")
    print(f"Namespace: {ns}")
    print(f"Level In:  {level_in} -> c_norm: {c_norm}, l_norm: {l_norm}")

    # 1. Test raw Pinecone query directly
    print("\n--- Step 1: Raw Pinecone Query ---")
    try:
        t0 = asyncio.get_event_loop().time()
        pinecone_chunks = await cloud_store.query(
            query_text=query,
            namespace=ns,
            top_k=18
        )
        t_el = (asyncio.get_event_loop().time() - t0) * 1000
        print(f"Pinecone success in {t_el:.2f}ms. Returned {len(pinecone_chunks)} chunks.")
        for idx, c in enumerate(pinecone_chunks[:3]):
            print(f"  #{idx+1} score={c.get('score')} doc={c.get('doc_name')} sec={c.get('section')}")
    except Exception as e:
        print(f"Pinecone EXCEPTION: {type(e).__name__}: {repr(e)}")
        traceback.print_exc()

    # 2. Test raw FTS search directly
    print("\n--- Step 2: Raw SQLite FTS5 Query ---")
    try:
        fts_chunks = hybrid_search.fts_search(
            query=query,
            namespace=ns,
            level=level_norm,
            top_k=18,
            db_path="data/app_staging.db"
        )
        print(f"FTS5 returned {len(fts_chunks)} chunks.")
        for idx, c in enumerate(fts_chunks[:3]):
            print(f"  #{idx+1} score={c.get('fts_score')} doc={c.get('doc_name')} sec={c.get('section')}")
    except Exception as e:
        print(f"FTS5 EXCEPTION: {type(e).__name__}: {repr(e)}")
        traceback.print_exc()

    # 3. Test hybrid_retrieve with 7.0s timeout as in app.py
    print("\n--- Step 3: hybrid_retrieve with timeout=7.0s ---")
    try:
        t0 = asyncio.get_event_loop().time()
        raw_chunks = await asyncio.wait_for(
            hybrid_search.hybrid_retrieve(
                query=query,
                cloud_store=cloud_store,
                namespace=ns,
                level=level_norm,
                top_k=18,
                db_path="data/app_staging.db"
            ),
            timeout=7.0
        )
        t_el = (asyncio.get_event_loop().time() - t0) * 1000
        print(f"hybrid_retrieve success in {t_el:.2f}ms. Fused chunks: {len(raw_chunks)}")
    except Exception as e:
        print(f"hybrid_retrieve EXCEPTION: {type(e).__name__}: {repr(e)}")
        print(f"Formatted traceback:\n{traceback.format_exc()}")

async def main():
    # Q2: Foundation Accounting
    await test_question(
        qid="Q2 (Foundation Accounting)",
        query="Explain the Prudence (Conservatism) concept in accounting with examples",
        level_in="ca-foundation"
    )
    # Q3: Inter Corporate Law
    await test_question(
        qid="Q3 (Inter Corporate Law)",
        query="What are the statutory conditions and source restrictions for buy-back of shares under Section 68 of the Companies Act, 2013?",
        level_in="ca-inter"
    )

if __name__ == "__main__":
    asyncio.run(main())
