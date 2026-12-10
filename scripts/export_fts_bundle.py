#!/usr/bin/env python3
"""
scripts/export_fts_bundle.py

Exports keyword-search (FTS5) rows for the given namespaces from a local SQLite DB into a
gzipped JSONL bundle under data/fts/. The bundle is committed to git and loaded into
data/fts_index.db at server startup (hybrid_search.ensure_fts_bundles_loaded), so the
production keyword index always matches what was ingested locally.

Run after every ingestion that changes a namespace:

  python scripts/export_fts_bundle.py --source data/app_staging.db \
      --namespaces v2-ca-inter,v2-ca-inter-pyq --out data/fts/ca_inter.jsonl.gz
"""
import argparse
import gzip
import json
import os
import sqlite3
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

COLUMNS = [
    "chunk_id", "namespace", "course", "level", "subject", "section_or_standard",
    "doc_name", "page_start", "page_end", "content",
]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", default=os.path.join(ROOT_DIR, "data", "app_staging.db"))
    p.add_argument("--namespaces", default="v2-ca-inter,v2-ca-inter-pyq")
    p.add_argument("--out", default=os.path.join(ROOT_DIR, "data", "fts", "ca_inter.jsonl.gz"))
    args = p.parse_args()

    namespaces = [n.strip() for n in args.namespaces.split(",") if n.strip()]
    if not namespaces:
        print("No namespaces given", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.source)
    placeholders = ",".join("?" for _ in namespaces)
    rows = conn.execute(
        f"SELECT {', '.join(COLUMNS)} FROM chunk_fts WHERE namespace IN ({placeholders}) ORDER BY namespace, chunk_id",
        namespaces,
    ).fetchall()
    conn.close()

    if not rows:
        print(f"No rows found for {namespaces} in {args.source}", file=sys.stderr)
        return 1

    seen = set()
    counts = {}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp_out = args.out + ".tmp"
    # mtime=0 keeps the gzip bytes deterministic, so unchanged data gives an unchanged file/hash.
    with open(tmp_out, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
            for row in rows:
                rec = dict(zip(COLUMNS, row))
                key = (rec["namespace"], rec["chunk_id"])
                if key in seen:
                    continue
                seen.add(key)
                counts[rec["namespace"]] = counts.get(rec["namespace"], 0) + 1
                gz.write((json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
    os.replace(tmp_out, args.out)

    size_mb = os.path.getsize(args.out) / (1024 * 1024)
    print(f"Wrote {args.out} ({size_mb:.1f} MB): {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
