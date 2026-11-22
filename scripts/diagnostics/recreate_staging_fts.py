import os
import sys
import sqlite3

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")

print(f"Target DB: {STAGING_DB}")

conn = sqlite3.connect(STAGING_DB)
conn.row_factory = sqlite3.Row

# Step 1: Read all existing 132 chunks
cur = conn.cursor()
cur.execute("SELECT chunk_id, namespace, subject, section_or_standard, doc_name, page_start, page_end, content FROM chunk_fts")
existing_rows = [dict(r) for r in cur.fetchall()]
print(f"Read {len(existing_rows)} existing rows from chunk_fts.")

# Step 2: Drop existing table
cur.execute("DROP TABLE chunk_fts")
print("Dropped old chunk_fts virtual table.")

# Step 3: Recreate chunk_fts with course and level
cur.execute("""
    CREATE VIRTUAL TABLE chunk_fts USING fts5(
        chunk_id UNINDEXED,
        namespace,
        course,
        level,
        subject,
        section_or_standard,
        doc_name,
        page_start UNINDEXED,
        page_end UNINDEXED,
        content,
        tokenize = 'porter unicode61'
    );
""")
print("Created new chunk_fts virtual table with course and level columns.")

# Step 4: Re-insert rows with course='CA' and level='Inter'
for r in existing_rows:
    doc = r.get("doc_name", "")
    course = "CA"
    level = "Inter"
    cur.execute("""
        INSERT INTO chunk_fts(chunk_id, namespace, course, level, subject, section_or_standard, doc_name, page_start, page_end, content)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        r["chunk_id"],
        r["namespace"],
        course,
        level,
        r["subject"],
        r["section_or_standard"],
        r["doc_name"],
        r["page_start"],
        r["page_end"],
        r["content"]
    ))

conn.commit()

# Step 5: Verify
cur.execute("SELECT count(*) FROM chunk_fts")
count = cur.fetchone()[0]
cur.execute("SELECT chunk_id, namespace, course, level, subject, doc_name FROM chunk_fts LIMIT 3")
sample = [dict(r) for r in cur.fetchall()]

print(f"Verification: total rows in new chunk_fts = {count}")
print(f"Sample rows: {sample}")
conn.close()
