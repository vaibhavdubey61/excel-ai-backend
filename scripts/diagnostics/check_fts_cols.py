import sqlite3
conn = sqlite3.connect('data/app_staging.db')
c = conn.cursor()
c.execute("SELECT namespace, subject, count(*) FROM chunk_fts GROUP BY namespace, subject")
for r in c.fetchall():
    print(r)
