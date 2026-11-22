import sqlite3
import os

db_path = "data/app.db"
conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
c = conn.cursor()

c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='chat_log'")
has_chat_log = c.fetchone() is not None
if has_chat_log:
    c.execute("SELECT COUNT(*) FROM chat_log")
    total_chat_log = c.fetchone()[0]
    
    c.execute("SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM chat_log WHERE timestamp LIKE '2026-11-22%'")
    today_count, min_ts, max_ts = c.fetchone()
    
    c.execute("SELECT id, timestamp, question FROM chat_log WHERE timestamp LIKE '2026-11-22%'")
    rows_today = c.fetchall()
else:
    total_chat_log = 0
    today_count, min_ts, max_ts = 0, None, None
    rows_today = []

c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='chunk_fts'")
has_chunk_fts = c.fetchone() is not None
chunk_fts_count = 0
if has_chunk_fts:
    try:
        c.execute("SELECT COUNT(*) FROM chunk_fts")
        chunk_fts_count = c.fetchone()[0]
    except Exception as e:
        chunk_fts_count = f"error: {e}"

print("TOTAL_CHAT_LOG:", total_chat_log)
print("TODAY_CHAT_LOG_COUNT:", today_count)
print("TODAY_MIN_TS:", min_ts)
print("TODAY_MAX_TS:", max_ts)
print("ROWS_TODAY_COUNT:", len(rows_today))
for r in rows_today:
    print(f"  Row: id={r[0]} ts={r[1]} q={r[2][:60]}")
print("HAS_CHUNK_FTS:", has_chunk_fts)
print("CHUNK_FTS_COUNT:", chunk_fts_count)
conn.close()
