#!/usr/bin/env python3
"""
scripts/verify_sm_global.py

Verifies that stream=false and stream=true on the Strategic Management 5-mark globalisation
question produce identical verbatim Section 1 text with exact filename/page citation.
"""
import os
import sys
import json

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Force staging DB
STAGING_DB = os.path.join(ROOT_DIR, "data", "app_staging.db")
os.environ["DB_PATH"] = STAGING_DB
os.environ["PINECONE_NAMESPACE_PREFIX"] = "v2-"
os.environ["LOCAL_RAG_FALLBACK"] = "false"

# Abort safety guard
resolved_db = os.path.abspath(os.environ.get("DB_PATH", STAGING_DB))
prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "app.db"))
if resolved_db == prod_db:
    sys.exit("SAFETY ABORT: Running against production DB!")

from fastapi.testclient import TestClient
from app import app
from scripts.metrics import extract_section1

client = TestClient(app)

QUERY = "Why do businesses go global? Explain the reasons why companies go global as per ICAI study material."
FORM_DATA = {
    "message": QUERY,
    "course": "CA",
    "level": "Inter",
    "history": "[]"
}

def main():
    print("=" * 70)
    print("TESTING STRATEGIC MANAGEMENT GLOBALISATION QUESTION")
    print(f"Query: {QUERY}")
    print(f"Target DB: {os.environ.get('DB_PATH')}")
    print("=" * 70)

    # 1. Non-streaming call (stream=false)
    print("\n[1] Testing stream=false (/api/chat)...")
    resp_sync = client.post("/api/chat", data=FORM_DATA)
    assert resp_sync.status_code == 200, f"Sync call failed: {resp_sync.status_code} {resp_sync.text}"
    data_sync = resp_sync.json()
    reply_sync = data_sync.get("reply", "")
    sec1_sync = extract_section1(reply_sync)
    print(f"stream=false source_mode: {data_sync.get('source_mode')}")
    print(f"stream=false Section 1 length: {len(sec1_sync)}")
    print("stream=false Section 1 preview:")
    print(sec1_sync[:300] + "..." if len(sec1_sync) > 300 else sec1_sync)

    # 2. Streaming call (stream=true)
    print("\n[2] Testing stream=true (/api/chat with stream=true)...")
    stream_form = dict(FORM_DATA)
    stream_form["stream"] = "true"
    resp_stream = client.post("/api/chat", data=stream_form)
    assert resp_stream.status_code == 200, f"Stream call failed: {resp_stream.status_code}"

    stream_tokens = []
    done_reply = ""
    for line in resp_stream.iter_lines():
        if not line or not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:].strip())
            if ev.get("token"):
                stream_tokens.append(ev["token"])
            if ev.get("event") == "done":
                done_reply = ev.get("reply", "")
        except Exception:
            continue

    full_stream_reply = "".join(stream_tokens)
    sec1_stream_from_tokens = extract_section1(full_stream_reply)
    sec1_stream_from_done = extract_section1(done_reply)

    print(f"stream=true token count: {len(stream_tokens)}")
    print(f"stream=true Section 1 length: {len(sec1_stream_from_tokens)}")

    # 3. Verifications
    expected_source_citation = "*(Source: 87996bos-aps2213-ch2.pdf, Pages 19–20)*"
    print("\n[3] Verification Checks:")

    # Check citation in sync
    has_cite_sync = expected_source_citation in sec1_sync
    print(f"  - Citation in stream=false: {has_cite_sync} -> {expected_source_citation}")
    assert has_cite_sync, f"Missing citation footer in stream=false Section 1!\nGot:\n{sec1_sync}"

    # Check citation in stream
    has_cite_stream = expected_source_citation in sec1_stream_from_tokens
    print(f"  - Citation in stream=true:  {has_cite_stream} -> {expected_source_citation}")
    assert has_cite_stream, f"Missing citation footer in stream=true Section 1!\nGot:\n{sec1_stream_from_tokens}"

    # Check identical Section 1
    identical = (sec1_sync.strip() == sec1_stream_from_tokens.strip())
    print(f"  - Section 1 identical between stream=false and stream=true: {identical}")
    if not identical:
        print("\nDIFF:")
        print("SYNC:", repr(sec1_sync))
        print("STREAM:", repr(sec1_stream_from_tokens))
        assert identical, "Section 1 text differs between stream=false and stream=true!"

    print("\nSUCCESS: stream=false and stream=true produce identical verbatim Section 1 text with exact filename/page citation!")

if __name__ == "__main__":
    main()
