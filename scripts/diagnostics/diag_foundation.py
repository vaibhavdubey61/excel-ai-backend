import os
import sys
import asyncio
import json
from fastapi.testclient import TestClient

ROOT_DIR = r"c:\Users\lenovo\Documents\Excel"
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ["DB_PATH"] = os.path.join(ROOT_DIR, "data", "app_staging.db")

from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
from app import app as fastapi_app
import httpx

# Load .env
env_file = os.path.join(ROOT_DIR, ".env")
if os.path.exists(env_file):
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)

async def diagnose_foundation():
    print("=" * 70)
    print("DIAGNOSING FOUNDATION QUESTION: 'valid consideration'")
    print("=" * 70)

    # 1. Run through /api/chat
    client = TestClient(fastapi_app)
    payload = {
        "message": "What is valid consideration under the Indian Contract Act, 1872, and what are its essential rules?",
        "course": "CA",
        "level": "Foundation",
        "stream": "false",
        "debug": "true"
    }
    resp = client.post("/api/chat", data=payload)
    print("HTTP Status:", resp.status_code)
    data = resp.json()
    print("Retrieval Mode in debug:", data.get("debug", {}).get("retrieval_mode"))
    print("Source:", data.get("debug", {}).get("source"))
    print("Top Score in debug:", data.get("debug", {}).get("top_score"))
    print("Chunks count in debug:", len(data.get("debug", {}).get("chunks", [])))
    print("Reply preview:\n", data.get("reply", "")[:300])

    # 2. Raw Pinecone query before MIN_SCORE filtering
    print("\n--- Direct CloudVectorStore query on 'ca-foundation' (top_k=20) ---")
    store = CloudVectorStore(
        gemini_api_key=GEMINI_KEY,
        pinecone_api_key=PINECONE_KEY,
        index_host=PINECONE_HOST
    )
    raw_results = await store.query(
        query_text=payload["message"],
        namespace="ca-foundation",
        top_k=20
    )
    print(f"Raw chunks returned from ca-foundation: {len(raw_results)}")
    for i, ch in enumerate(raw_results[:10], 1):
        print(f"  [{i}] Score: {ch.get('score'):.4f} | Subj: {ch.get('subject')} | Doc: {ch.get('doc_name')} | Sec: {ch.get('section')}")
        print(f"      Text: {ch.get('content', '')[:120]}...")

    # 3. Pinecone Index Stats for ca-foundation
    print("\n--- Pinecone Index Stats ---")
    headers = {"Api-Key": PINECONE_KEY}
    async with httpx.AsyncClient(timeout=10.0) as http_c:
        stats_resp = await http_c.post(f"{PINECONE_HOST}/describe_index_stats", headers=headers, json={})
        if stats_resp.status_code == 200:
            stats = stats_resp.json()
            ns_stats = stats.get("namespaces", {})
            print(f"Total vector count: {stats.get('total_vector_count')}")
            for ns, info in ns_stats.items():
                print(f"  Namespace '{ns}': {info.get('vector_count')} vectors")
        else:
            print(f"Error fetching stats: {stats_resp.status_code} - {stats_resp.text}")

    # 4. Check cloud_catalog.json for ca-foundation subjects
    print("\n--- Catalog entries for ca-foundation ---")
    cat_path = os.path.join(ROOT_DIR, "cloud_catalog.json")
    if os.path.exists(cat_path):
        with open(cat_path, "r", encoding="utf-8") as f:
            cat = json.load(f)
        fnd_docs = [c for c in cat if c.get("level", "").lower() == "foundation"]
        from collections import defaultdict
        subj_counts = defaultdict(lambda: {"docs": 0, "chunks": 0, "pages": 0})
        for d in fnd_docs:
            s = d.get("subject", "Unknown")
            subj_counts[s]["docs"] += 1
            subj_counts[s]["chunks"] += d.get("chunks", 0)
            subj_counts[s]["pages"] += d.get("pages", 0)
        for s, info in subj_counts.items():
            print(f"  Subject '{s}': {info['docs']} docs, {info['chunks']} chunks, {info['pages']} pages")

if __name__ == "__main__":
    asyncio.run(diagnose_foundation())
