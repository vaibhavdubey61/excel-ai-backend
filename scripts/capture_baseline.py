import os
import json
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force staging database for isolation
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
if not os.environ.get("DB_PATH"):
    os.environ["DB_PATH"] = STAGING_DB

# Abort safety guard: never run against production data/app.db unless ALLOW_PROD_DB=1
resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db and os.environ.get("ALLOW_PROD_DB") != "1":
    sys.exit(f"CRITICAL SAFETY ABORT: Script attempted to run against production database ({resolved_db}). Set ALLOW_PROD_DB=1 to override.")

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from fastapi.testclient import TestClient
import app

client = TestClient(app.app)

questions = [
    {
        "id": 1,
        "course": "CA",
        "level": "Foundation",
        "subject": "Business Laws",
        "question": "What is valid consideration under the Indian Contract Act, 1872, and what are its essential rules?"
    },
    {
        "id": 2,
        "course": "CA",
        "level": "Foundation",
        "subject": "Accounting",
        "question": "Explain the Prudence (Conservatism) concept in accounting with suitable practical illustrations."
    },
    {
        "id": 3,
        "course": "CA",
        "level": "Inter",
        "subject": "Corporate and Other Laws",
        "question": "What are the statutory conditions and source restrictions for buy-back of shares under Section 68 of Companies Act, 2013?"
    },
    {
        "id": 4,
        "course": "CA",
        "level": "Inter",
        "subject": "Taxation",
        "question": "Explain the default concessional tax rates and rebate under Section 87A for individuals under Section 115BAC."
    },
    {
        "id": 5,
        "course": "CA",
        "level": "Inter",
        "subject": "Cost and Management Accounting",
        "question": "Standard cost: SQ = 500 kg @ ₹20/kg. Actual: AQ = 480 kg @ ₹22/kg. Compute Material Cost Variance, Material Price Variance, and Material Usage Variance."
    }
]

baseline = []
print("Capturing Phase 0 baseline from 5 representative CA exam questions...")
for q in questions:
    print(f"Running Q{q['id']}: {q['question'][:50]}...")
    resp = client.post("/api/chat", data={
        "message": q["question"],
        "course": q["course"],
        "level": q["level"],
        "stream": "false"
    })
    reply_text = ""
    if resp.status_code == 200:
        reply_text = resp.json().get("reply", "")
    else:
        reply_text = f"HTTP Error {resp.status_code}: {resp.text}"
    baseline.append({
        "id": q["id"],
        "course": q["course"],
        "level": q["level"],
        "subject": q["subject"],
        "question": q["question"],
        "reply": reply_text
    })

baseline_file = os.path.join(ROOT_DIR, "eval_baseline.json")
with open(baseline_file, "w", encoding="utf-8") as f:
    json.dump(baseline, f, indent=2)

print(f"Captured {len(baseline)} answers into {baseline_file}.")
