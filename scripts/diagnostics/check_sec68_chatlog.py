import sqlite3
import json

conn = sqlite3.connect('data/app_staging.db')
c = conn.cursor()
c.execute("SELECT id, timestamp, question, source, top_score, retrieval_mode, retrieved_chunks, answer_preview FROM chat_log WHERE question LIKE '%Section 68%'")
rows = c.fetchall()
print(f"Found {len(rows)} rows for Section 68 in app_staging.db:")
for r in rows:
    print(f"ID: {r[0]} | TS: {r[1]} | TopScore: {r[4]} | Mode: {r[5]}")
    print(f"Answer Preview: {r[7][:200]}")
    chunks = json.loads(r[6]) if r[6] else []
    print(f"Retrieved Chunks Count: {len(chunks)}")
    for ch in chunks[:3]:
        print(f"  Chunk: id={ch.get('id')} sec={ch.get('section')} score={ch.get('score') or ch.get('dense_score')}")
        print(f"    Snippet: {ch.get('snippet', '')[:120]}")
    print("-" * 60)
