import sqlite3
import sys
import os

ROOT_DIR = r"c:\Users\lenovo\Documents\Excel"
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from hybrid_search import clean_fts_query

db_path = r"c:\Users\lenovo\Documents\Excel\data\app_staging.db"
conn = sqlite3.connect(db_path)
conn.row_factory = sqlite3.Row

raw_queries = [
    ("Strong exact match", 'Section 68 buy back of shares'),
    ("Medium match", 'free reserves securities premium'),
    ("Weak match", 'provisions company rules')
]

print("=== TESTING 3 REAL FTS5 QUERIES AGAINST app_staging.db ===")
for label, q in raw_queries:
    fts_q = clean_fts_query(q)
    print(f"\n--- {label}: Raw='{q}' | FTS Cleaned='{fts_q}' ---")
    sql = """
        SELECT chunk_id, namespace, subject, section_or_standard, doc_name,
               bm25(chunk_fts) as rank_score,
               substr(content, 1, 100) as preview
        FROM chunk_fts
        WHERE chunk_fts MATCH ?
        ORDER BY rank_score ASC
        LIMIT 3
    """
    try:
        rows = conn.execute(sql, [fts_q]).fetchall()
        print(f"Rows matched: {len(rows)}")
        for i, r in enumerate(rows, 1):
            raw_bm25 = float(r["rank_score"])
            norm_score = round(1.0 / (1.0 + max(0.0, -raw_bm25)), 4)
            print(f"  [{i}] Doc: {r['doc_name']} | Sec: {r['section_or_standard']}")
            print(f"      raw_bm25: {raw_bm25:.4f}")
            print(f"      norm_score (current code): {norm_score:.4f}")
            print(f"      Passes MIN_SCORE=0.48? {'YES' if norm_score >= 0.48 else 'NO (DROPPED!)'}")
            print(f"      Preview: {r['preview']}...")
    except Exception as e:
        print(f"Error: {e}")

# Check namespace and level columns
c = conn.cursor()
c.execute("PRAGMA table_info(chunk_fts)")
cols = [row[1] for row in c.fetchall()]
print(f"\nchunk_fts columns: {cols}")
print(f"Has 'namespace' column? {'namespace' in cols}")
print(f"Has 'level' column? {'level' in cols}")
conn.close()
