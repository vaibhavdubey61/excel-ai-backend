import os
import sys
import json
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
os.environ["DB_PATH"] = STAGING_DB
os.environ["PINECONE_NAMESPACE"] = "v2_verbatim"

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from fastapi.testclient import TestClient
from app import app as fastapi_app

client = TestClient(fastapi_app)

print("=" * 80)
print("  PART A VERIFICATION SUITE: Greetings, Standalone, Foundation, and Multi-turn")
print(f"  Target DB: {STAGING_DB}")
print("=" * 80)

# =========================================================================
# 1. STANDALONE CHECKS
# =========================================================================
print("\n--- 1. STANDALONE CHECKS ---")
standalone_tests = [
    ("hi", "CA", "Inter"),
    ("thanks", "CA", "Inter"),
    ("Thanks, but what about Section 68?", "CA", "Inter"),
    ("Who won the 2023 Cricket World Cup?", "CA", "Inter")
]

for q, course, level in standalone_tests:
    t0 = time.time()
    resp = client.post("/api/chat", data={
        "message": q,
        "course": course,
        "level": level,
        "debug": "true"
    })
    elapsed_ms = round((time.time() - t0) * 1000, 1)
    assert resp.status_code == 200, f"Failed with {resp.status_code}"
    data = resp.json()
    reply = data.get("reply", "")
    src_mode = data.get("source_mode", "unknown")
    debug = data.get("debug", {})
    top_score = debug.get("top_score", 0.0)
    chunks_count = debug.get("chunks_count", 0)

    has_banner = "> **Note:** Not found in your uploaded ICAI study material" in reply
    has_sec_headers = "### Section 1" in reply or "### Section 2" in reply
    print(f"\nQuery: '{q}' ({course} {level}) | Elapsed: {elapsed_ms}ms")
    print(f"  Source Mode:         {src_mode}")
    print(f"  Chunks Count:        {chunks_count} | Top Score: {top_score}")
    print(f"  Has Fallback Banner: {has_banner}")
    print(f"  Has Section Headers: {has_sec_headers}")
    print(f"  Full Reply:\n{reply}\n")

# =========================================================================
# 2. FOUNDATION QUERY CHECK (Missing Chapter & TOC Skipped)
# =========================================================================
print("\n--- 2. FOUNDATION QUERY CHECK ---")
q_found = "What is valid consideration under the Indian Contract Act, 1872?"
t0 = time.time()
resp = client.post("/api/chat", data={
    "message": q_found,
    "course": "CA",
    "level": "Foundation",
    "debug": "true"
})
elapsed_ms = round((time.time() - t0) * 1000, 1)
assert resp.status_code == 200, f"Failed with {resp.status_code}"
data = resp.json()
reply = data.get("reply", "")
src_mode = data.get("source_mode", "unknown")
debug = data.get("debug", {})
top_score = debug.get("top_score", 0.0)
chunks_count = debug.get("chunks_count", 0)
has_banner = "> **Note:** Not found in your uploaded ICAI study material" in reply
has_sec_headers = "### Section 1" in reply or "### Section 2" in reply

print(f"\nQuery: '{q_found}' (CA Foundation) | Elapsed: {elapsed_ms}ms")
print(f"  Source Mode:         {src_mode}")
print(f"  Chunks Count:        {chunks_count} | Top Score: {top_score}")
print(f"  Has Fallback Banner: {has_banner}")
print(f"  Has Section Headers: {has_sec_headers}")
print(f"  Full Reply:\n{reply}\n")

# =========================================================================
# 3. MULTI-TURN CONVERSATION WITH DRIFT PREVENTION
# =========================================================================
print("\n--- 3. MULTI-TURN CONVERSATION WITH DRIFT PREVENTION ---")
history = []
turns = [
    ("Turn 1 (Substantive Law)", "What is buy-back under Section 68?"),
    ("Turn 2 (Elliptical Follow-up)", "explain again"),
    ("Turn 3 (Elliptical Follow-up)", "simplify that"),
    ("Turn 4 (Standalone Unrelated Query)", "Who won the 2023 Cricket World Cup?")
]

for label, user_msg in turns:
    t0 = time.time()
    resp = client.post("/api/chat", data={
        "message": user_msg,
        "course": "CA",
        "level": "Inter",
        "history": json.dumps(history),
        "debug": "true"
    })
    elapsed_ms = round((time.time() - t0) * 1000, 1)
    assert resp.status_code == 200, f"Failed on {label} with {resp.status_code}"
    data = resp.json()
    reply = data.get("reply", "")
    src_mode = data.get("source_mode", "unknown")
    debug = data.get("debug", {})
    top_score = debug.get("top_score", 0.0)
    chunks_count = debug.get("chunks_count", 0)
    has_banner = "> **Note:** Not found in your uploaded ICAI study material" in reply
    has_sec_headers = "### Section 1" in reply or "### Section 2" in reply

    print(f"\n{label}: '{user_msg}' | Elapsed: {elapsed_ms}ms")
    print(f"  Source Mode:         {src_mode}")
    print(f"  Chunks Count:        {chunks_count} | Top Score: {top_score}")
    print(f"  Has Fallback Banner: {has_banner}")
    print(f"  Has Section Headers: {has_sec_headers}")
    print(f"  Full Reply:\n{reply}\n")

    history.append({"role": "user", "text": user_msg})
    history.append({"role": "assistant", "text": reply[:300]})

print("\n" + "=" * 80)
print("  PART A VERIFICATION SUITE FINISHED SUCCESSFULLY")
print("=" * 80)
