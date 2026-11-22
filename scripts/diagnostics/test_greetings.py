import os
import sys
import json
from fastapi.testclient import TestClient

ROOT_DIR = r"c:\Users\lenovo\Documents\Excel"
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

os.environ["DB_PATH"] = os.path.join(ROOT_DIR, "data", "app_staging.db")

from app import app as fastapi_app

client = TestClient(fastapi_app)

test_cases = [
    {"type": "standalone", "msg": "hi", "course": "CA", "level": "Inter"},
    {"type": "standalone", "msg": "thanks", "course": "CA", "level": "Inter"},
    {"type": "standalone", "msg": "Who won the 2023 Cricket World Cup?", "course": "CA", "level": "Inter"},
]

print("=== 1. TESTING STANDALONE GREETINGS & GENERAL KNOWLEDGE ===")
for tc in test_cases:
    payload = {
        "message": tc["msg"],
        "course": tc["course"],
        "level": tc["level"],
        "stream": "false",
        "debug": "true"
    }
    resp = client.post("/api/chat", data=payload)
    data = resp.json()
    debug = data.get("debug", {})
    reply = data.get("reply", "")
    has_sec1 = "Section 1" in reply
    has_sec2 = "Section 2" in reply

    print(f"\n[QUERY]: '{tc['msg']}' (Status {resp.status_code})")
    print(f"  Retrieval Mode: {debug.get('retrieval_mode')}")
    print(f"  Source:         {debug.get('source')}")
    print(f"  Top Score:      {debug.get('top_score')}")
    print(f"  Chunks Count:   {len(debug.get('chunks', []))}")
    print(f"  Has Section 1/2 Headers? Sec1={has_sec1}, Sec2={has_sec2}")
    print(f"  Raw Reply:\n{reply}\n")
    print("-" * 60)

print("\n=== 2. TESTING MULTI-TURN CONVERSATION FOLLOW-UPS ===")
# Turn 1: Initial CA query
history = []
t1_payload = {
    "message": "What is buy-back under Section 68?",
    "course": "CA",
    "level": "Inter",
    "stream": "false",
    "debug": "true"
}
resp1 = client.post("/api/chat", data=t1_payload)
data1 = resp1.json()
debug1 = data1.get("debug", {})
reply1 = data1.get("reply", "")
print(f"[TURN 1]: '{t1_payload['message']}'")
print(f"  Retrieval Mode: {debug1.get('retrieval_mode')} | Chunks: {len(debug1.get('chunks', []))} | TopScore: {debug1.get('top_score')}")
print(f"  Reply Preview: {reply1[:150]}...")
print("-" * 60)

history.append({"role": "user", "content": t1_payload["message"]})
history.append({"role": "assistant", "content": reply1[:500]})

# Turn 2: "explain again"
t2_payload = {
    "message": "explain again",
    "course": "CA",
    "level": "Inter",
    "history": json.dumps(history),
    "stream": "false",
    "debug": "true"
}
resp2 = client.post("/api/chat", data=t2_payload)
data2 = resp2.json()
debug2 = data2.get("debug", {})
reply2 = data2.get("reply", "")
has_sec1_t2 = "Section 1" in reply2
has_sec2_t2 = "Section 2" in reply2
print(f"[TURN 2]: '{t2_payload['message']}'")
print(f"  Retrieval Mode: {debug2.get('retrieval_mode')} | Chunks: {len(debug2.get('chunks', []))} | TopScore: {debug2.get('top_score')}")
print(f"  Has Section 1/2 Headers? Sec1={has_sec1_t2}, Sec2={has_sec2_t2}")
print(f"  Raw Reply:\n{reply2}\n")
print("-" * 60)

history.append({"role": "user", "content": t2_payload["message"]})
history.append({"role": "assistant", "content": reply2[:500]})

# Turn 3: "simplify that"
t3_payload = {
    "message": "simplify that",
    "course": "CA",
    "level": "Inter",
    "history": json.dumps(history),
    "stream": "false",
    "debug": "true"
}
resp3 = client.post("/api/chat", data=t3_payload)
data3 = resp3.json()
debug3 = data3.get("debug", {})
reply3 = data3.get("reply", "")
has_sec1_t3 = "Section 1" in reply3
has_sec2_t3 = "Section 2" in reply3
print(f"[TURN 3]: '{t3_payload['message']}'")
print(f"  Retrieval Mode: {debug3.get('retrieval_mode')} | Chunks: {len(debug3.get('chunks', []))} | TopScore: {debug3.get('top_score')}")
print(f"  Has Section 1/2 Headers? Sec1={has_sec1_t3}, Sec2={has_sec2_t3}")
print(f"  Raw Reply:\n{reply3}\n")
print("-" * 60)
