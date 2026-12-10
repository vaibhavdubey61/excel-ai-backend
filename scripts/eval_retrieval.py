#!/usr/bin/env python3
"""
scripts/eval_retrieval.py

Retrieval accuracy benchmark for the live RAG pipeline (Pinecone dense + SQLite FTS5
keyword search + RRF fusion + FlashRank rerank), using the exact function /api/chat uses.

Metrics (per subject and overall):
  hit@1 / hit@3 / hit@6  - an expected ICAI PDF appears in the top-k final reranked chunks
  MRR                    - mean reciprocal rank of the first expected PDF in final chunks
  cand_recall            - an expected PDF appears anywhere in the fused candidates (before rerank)
  p50 / p95 latency      - wall time of retrieval + rerank per question

Usage:
  python scripts/eval_retrieval.py                       # FTS index from FTS_DB_PATH (default data/fts_index.db)
  python scripts/eval_retrieval.py --fts-db data/app_staging.db
  python scripts/eval_retrieval.py --no-fts              # dense-only (simulates an empty keyword index)
  python scripts/eval_retrieval.py --json out.json       # also write per-question results

No LLM calls are made; only one query embedding per question (plus Pinecone reads).
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

GOLD_PATH = os.path.join(ROOT_DIR, "scripts", "eval_data", "ca_inter_retrieval_gold.json")


def _parse_args():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gold", default=GOLD_PATH)
    p.add_argument("--fts-db", default=None, help="SQLite DB holding the chunk_fts table")
    p.add_argument("--no-fts", action="store_true", help="Use an empty keyword index (dense only)")
    p.add_argument("--only", default="", help="Comma-separated question ids to run")
    p.add_argument("--json", default="", help="Write per-question results to this path")
    p.add_argument("--verbose", action="store_true")
    return p.parse_args()


ARGS = _parse_args()

if ARGS.no_fts:
    _empty_dir = tempfile.mkdtemp(prefix="eval_nofts_")
    _fts_path = os.path.join(_empty_dir, "empty_fts.db")
    os.environ["FTS_DB_PATH"] = _fts_path
    os.environ["FTS_BUNDLE_AUTOLOAD"] = "false"
elif ARGS.fts_db:
    os.environ["FTS_DB_PATH"] = os.path.abspath(ARGS.fts_db)
    os.environ["FTS_BUNDLE_AUTOLOAD"] = "false"

import logging  # noqa: E402

logging.getLogger("httpx").setLevel(logging.WARNING)

import app as app_module  # noqa: E402
import hybrid_search  # noqa: E402
import syllabus  # noqa: E402


def _doc_of(chunk):
    return (chunk.get("doc_name") or chunk.get("source_file") or "").strip()


async def _run(gold):
    if not ARGS.no_fts and not ARGS.fts_db and hasattr(hybrid_search, "ensure_fts_bundles_loaded"):
        hybrid_search.ensure_fts_bundles_loaded()

    course = gold.get("course", "CA")
    level = gold.get("level", "Inter")
    ns = syllabus.namespace(course, level)
    only = {x.strip() for x in ARGS.only.split(",") if x.strip()}

    rows = []
    for item in gold["questions"]:
        if only and item["id"] not in only:
            continue
        expected = set(item["expect_docs"])
        t0 = time.time()
        cands, final, ok, errored, meta = await app_module._retrieve_and_rerank_context(
            item["q"], {"mode": "single"}, ns, level
        )
        elapsed = time.time() - t0
        final_docs = [_doc_of(c) for c in final]
        cand_docs = {_doc_of(c) for c in cands}
        rank = next((i + 1 for i, d in enumerate(final_docs) if d in expected), None)
        row = {
            "id": item["id"],
            "subject": item["subject"],
            "q": item["q"],
            "rank": rank,
            "hit1": rank is not None and rank <= 1,
            "hit3": rank is not None and rank <= 3,
            "hit6": rank is not None and rank <= 6,
            "cand_recall": bool(expected & cand_docs),
            "latency_s": round(elapsed, 3),
            "dense_count": meta.get("dense_count"),
            "fts_count": meta.get("fts_count"),
            "retrieval_ok": ok,
            "final_docs": final_docs,
            "final_sections": [c.get("section_or_standard") or c.get("section") for c in final],
        }
        rows.append(row)
        mark = "OK " if row["hit6"] else ("CND" if row["cand_recall"] else "MISS")
        print(f"[{mark}] {item['id']:6s} rank={str(rank):4s} {elapsed:5.2f}s dense={meta.get('dense_count')} fts={meta.get('fts_count')}  {item['q'][:70]}")
        if ARGS.verbose and not row["hit6"]:
            print("       expected:", sorted(expected))
            for d, s in zip(final_docs, row["final_sections"]):
                print("       got     :", d, "|", s)
    return rows


def _summarise(rows):
    def agg(rs):
        n = len(rs)
        if not n:
            return {}
        mrr = sum((1.0 / r["rank"]) if r["rank"] else 0.0 for r in rs) / n
        lat = sorted(r["latency_s"] for r in rs)
        return {
            "n": n,
            "hit@1": round(sum(r["hit1"] for r in rs) / n, 3),
            "hit@3": round(sum(r["hit3"] for r in rs) / n, 3),
            "hit@6": round(sum(r["hit6"] for r in rs) / n, 3),
            "MRR": round(mrr, 3),
            "cand_recall": round(sum(r["cand_recall"] for r in rs) / n, 3),
            "p50_s": round(statistics.median(lat), 2),
            "p95_s": round(lat[min(len(lat) - 1, int(0.95 * len(lat)))], 2),
        }

    by_subject = {}
    for r in rows:
        by_subject.setdefault(r["subject"], []).append(r)
    summary = {"overall": agg(rows)}
    for s, rs in sorted(by_subject.items()):
        summary[s] = agg(rs)
    return summary


def main():
    with open(ARGS.gold, encoding="utf-8") as f:
        gold = json.load(f)
    rows = asyncio.run(_run(gold))
    summary = _summarise(rows)
    print("\n=== Retrieval benchmark (FTS db: %s) ===" % (os.environ.get("FTS_DB_PATH") or "default"))
    hdr = f"{'subject':48s} {'n':>3s} {'hit@1':>6s} {'hit@3':>6s} {'hit@6':>6s} {'MRR':>6s} {'cand':>6s} {'p50':>6s} {'p95':>6s}"
    print(hdr)
    for name, m in summary.items():
        if not m:
            continue
        print(f"{name[:48]:48s} {m['n']:3d} {m['hit@1']:6.2f} {m['hit@3']:6.2f} {m['hit@6']:6.2f} {m['MRR']:6.2f} {m['cand_recall']:6.2f} {m['p50_s']:6.2f} {m['p95_s']:6.2f}")
    if ARGS.json:
        with open(ARGS.json, "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "rows": rows}, f, indent=2)
        print("Wrote", ARGS.json)


if __name__ == "__main__":
    main()
