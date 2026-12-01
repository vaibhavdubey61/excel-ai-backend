import os
import sys

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

# Set DB_PATH to staging db
os.environ["DB_PATH"] = "data/app_staging.db"
os.environ["LOCAL_RAG_FALLBACK"] = "false"

from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient
import json

from app import app
from ai_service import AIService

async def mock_stream_response(*args, **kwargs):
    yield "### Section 1: Verbatim\nMocked verbatim text\n\n### Section 2: Explanation\nMocked explanation"

async def mock_get_response(*args, **kwargs):
    return {
        "reply": "### Section 1: Verbatim\nMocked verbatim text\n\n### Section 2: Explanation\nMocked explanation",
        "model_used": "gemini-2.5",
        "top_score": 0.85
    }

def run_tests():
    client = TestClient(app)
    
    print("==================================================")
    print("=== End-to-End /api/chat Guard Tests ===")
    print("==================================================\n")
    
    test_cases = [
        ("Case A: Both succeed with 0 matches", [], [], None, None),
        ("Case B: Dense fails + FTS serves", [], [{"id": "c1", "content": "Section 68 buy-back provisions of Companies Act", "doc_name": "ch4.pdf", "section": "Sec 68", "subject": "Corporate Law", "page_start": 1, "page_end": 2, "rank_score": -1.5, "score": 0.85}], TimeoutError("Pinecone timeout"), None),
        ("Case C: Both fail with 0 chunks", [], [], Exception("Pinecone DNS failed"), Exception("SQLite locked"))
    ]
    
    for case_name, dense_ret, fts_ret, dense_err, fts_err in test_cases:
        print(f"--- {case_name} ---")
        
        async def mock_hybrid_retrieve(*args, **kwargs):
            meta = kwargs.get("meta")
            if meta is not None:
                meta["dense_ok"] = dense_err is None
                meta["fts_ok"] = fts_err is None
                meta["dense_error"] = str(dense_err) if dense_err else None
                meta["fts_error"] = str(fts_err) if fts_err else None
                meta["dense_count"] = len(dense_ret)
                meta["fts_count"] = len(fts_ret)
                meta["retrieval_degraded"] = (dense_err is not None) and (len(fts_ret) > 0)
                
            if dense_err and fts_err:
                raise Exception("Both retrievers failed")
            return fts_ret if fts_ret else dense_ret

        with patch("hybrid_search.hybrid_retrieve", side_effect=mock_hybrid_retrieve):
            with patch.object(AIService, "get_response", side_effect=mock_get_response):
                with patch.object(AIService, "stream_response", side_effect=mock_stream_response):
                    # 1. Test stream=false
                    data_sync_form = {
                        "message": "What are conditions for buy-back under Section 68?",
                        "course": "CA",
                        "level": "Inter",
                        "stream": "false"
                    }
                    res_sync = client.post("/api/chat", data=data_sync_form)
                    assert res_sync.status_code == 200, f"Sync request failed: {res_sync.text}"
                    data_sync = res_sync.json()
                    sm_sync = data_sync.get("source_mode")
                    rd_sync = data_sync.get("retrieval_degraded")
                    print(f"  [stream=false] HTTP 200 -> source_mode: {sm_sync!r}, retrieval_degraded: {rd_sync}")
                    
                    # 2. Test stream=true
                    data_stream_form = {
                        "message": "What are conditions for buy-back under Section 68?",
                        "course": "CA",
                        "level": "Inter",
                        "stream": "true"
                    }
                    res_stream = client.post("/api/chat", data=data_stream_form)
                    assert res_stream.status_code == 200, f"Stream request failed: {res_stream.text}"
                    
                    # Parse SSE events
                    events = []
                    for line in res_stream.text.split("\n"):
                        if line.startswith("data: "):
                            try:
                                events.append(json.loads(line[6:]))
                            except Exception:
                                pass
                    
                    done_ev = next((e for e in events if e.get("event") == "done"), {})
                    meta_ev = next((e for e in events if e.get("event") == "meta"), {})
                    
                    sm_stream = done_ev.get("source_mode") or meta_ev.get("source_mode")
                    rd_stream = done_ev.get("retrieval_degraded") if "retrieval_degraded" in done_ev else meta_ev.get("retrieval_degraded")
                    print(f"  [stream=true]  SSE 200  -> source_mode: {sm_stream!r}, retrieval_degraded: {rd_stream}")
        print()

if __name__ == "__main__":
    run_tests()
