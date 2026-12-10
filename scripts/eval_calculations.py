"""
eval_calculations.py

Measures numerical-answer accuracy for CA Inter, before and after the automatic calculation check.

Each gold question lists the key figures a correct answer must contain. The script sends every
question through the real /api/chat pipeline (retrieval + Gemini, non-streaming), captures the
answer before and after calc_checker.verify_and_correct, and reports how many answers contain
all expected figures.

Usage:
    python scripts/eval_calculations.py [--only TAX] [--concurrency 3] [--json out.json]

Chats are logged to a local SQLite file, never to the production database.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time

os.environ["DB_FORCE_SQLITE"] = "true"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import httpx  # noqa: E402

import app as app_module  # noqa: E402
import calc_checker  # noqa: E402

GOLD = os.path.join(ROOT, "scripts", "eval_data", "ca_inter_numerical_gold.json")
_MULT = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "crore": 1e7, "crores": 1e7}
_NUM = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?)?", re.IGNORECASE)


def numbers_in(text: str):
    out = []
    for m in _NUM.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        out.append(v * _MULT.get((m.group(2) or "").lower(), 1))
    return out


def contains_figure(text: str, expected: float, rel_tol: float = 0.005) -> bool:
    tol = max(rel_tol * abs(expected), 0.006 if abs(expected) < 100 else 1.0)
    return any(abs(v - expected) <= tol for v in numbers_in(text))


def score(text: str, expected) -> bool:
    return all(contains_figure(text, e) for e in expected)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="Only run question ids starting with this prefix")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    with open(GOLD, encoding="utf-8") as f:
        questions = [q for q in json.load(f)["questions"] if q["id"].startswith(args.only)]

    captured = {}
    original = calc_checker.verify_and_correct

    async def recording(answer, llm_fix, timeout_s=None):
        res = await original(answer, llm_fix, timeout_s)
        captured[asyncio.current_task().get_name()] = {"before": answer, **res}
        return res

    calc_checker.verify_and_correct = recording
    sem = asyncio.Semaphore(args.concurrency)
    transport = httpx.ASGITransport(app=app_module.app)
    results = []

    async with httpx.AsyncClient(transport=transport, base_url="http://eval", timeout=240) as client:
        async def run(q):
            async with sem:
                asyncio.current_task().set_name(q["id"])
                t = time.time()
                try:
                    r = await client.post("/api/chat", data={
                        "message": q["question"], "course": "CA", "level": "Inter", "stream": "false",
                    })
                    data = r.json()
                    reply = data.get("reply") or data.get("detail") or ""
                    source = data.get("source_mode", "")
                except Exception as e:
                    reply, source = f"ERROR {e!r}", "error"
                cap = captured.get(q["id"], {})
                before = cap.get("before", reply)
                row = {
                    "id": q["id"], "subject": q["subject"], "source": source,
                    "seconds": round(time.time() - t, 1),
                    "ok_before": score(before, q["expected"]),
                    "ok_after": score(reply, q["expected"]),
                    "errors_found": cap.get("errors_found", 0),
                    "corrected": cap.get("corrected", False),
                    "errors_remaining": cap.get("errors_remaining", 0),
                    "verify": bool(q.get("verify")),
                    "expected": q["expected"],
                    "reply": reply,
                }
                flag = "OK " if row["ok_after"] else "BAD"
                print(f"[{flag}] {q['id']:7} {row['seconds']:5.1f}s src={source:9} calc_err={row['errors_found']} "
                      f"fixed={row['corrected']} before={'ok' if row['ok_before'] else 'bad'}", flush=True)
                results.append(row)

        await asyncio.gather(*(run(q) for q in questions))

    n = len(results)
    before = sum(r["ok_before"] for r in results)
    after = sum(r["ok_after"] for r in results)
    flagged = sum(1 for r in results if r["errors_found"])
    print("\n=== Numerical accuracy (all expected figures present) ===")
    print(f"questions: {n}   before check: {before}/{n}   after check: {after}/{n}   answers with a flagged step: {flagged}")
    for r in sorted(results, key=lambda r: r["id"]):
        if not r["ok_after"]:
            print(f"  MISS {r['id']}: expected {r['expected']}{'  (rate-dependent: verify gold)' if r['verify'] else ''}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print(f"Wrote {args.json}")


if __name__ == "__main__":
    asyncio.run(main())
