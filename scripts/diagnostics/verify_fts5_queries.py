import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
os.environ["DB_PATH"] = STAGING_DB

import hybrid_search

print("=" * 75)
print("  FTS5 VERIFICATION CHECK: Strong, Medium, Weak Queries")
print(f"  Target DB: {STAGING_DB}")
print("=" * 75)

test_queries = [
    ("STRONG", "Section 68 buy-back of shares"),
    ("MEDIUM", "supply of goods or services without consideration"),
    ("WEAK", "chocolate cake recipe with sourdough starter")
]

for label, q in test_queries:
    results = hybrid_search.fts_search(
        query=q,
        namespace="v2_verbatim",
        level="Inter",
        top_k=3,
        db_path=STAGING_DB
    )
    print(f"\n[{label} QUERY]: '{q}'")
    print(f"Results Count: {len(results)}")
    for idx, r in enumerate(results, 1):
        fts_raw = r.get("fts_score", 0.0)
        norm_s = r.get("score", 0.0)
        doc = r.get("doc_name", "")
        sec = r.get("section", "")
        lvl = r.get("level", "")
        print(f"  #{idx} | Norm Score: {norm_s:.4f} | Raw BM25: {fts_raw:.4f} | Level: {lvl} | Doc: {doc} | Sec: {sec}")
