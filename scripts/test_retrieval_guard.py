import sys
import os
import asyncio

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from unittest.mock import AsyncMock, patch
import hybrid_search

async def test_cases():
    print("=== Testing Retrieval Guard Cases ===")
    
    # Case 1: Both dense and FTS succeed with 0 matches -> meta reports success, candidates empty
    with patch("hybrid_search.fts_search", return_value=[]):
        mock_cs = AsyncMock()
        mock_cs.is_ready = lambda: True
        mock_cs.query = AsyncMock(return_value=[])
        
        meta = {}
        res = await hybrid_search.hybrid_retrieve(
            query="test query with zero matches",
            cloud_store=mock_cs,
            namespace="v2-ca-inter",
            level="Inter",
            db_path="data/app_staging.db",
            meta=meta
        )
        print("Case 1 (Zero matches, no error):")
        print(f"  candidate_chunks count: {len(res)}")
        print(f"  meta: {meta}")
        assert len(res) == 0
        assert meta["dense_ok"] is True
        assert meta["fts_ok"] is True
        assert meta["retrieval_degraded"] is False
        print("  -> Passed! (Will map to source_mode='fallback' in app.py)")

    # Case 2: Dense fails/times out, FTS succeeds with matches -> retrieval_degraded=True
    with patch("hybrid_search.fts_search", return_value=[{"id": "c1", "content": "valid statutory text", "doc_name": "law.pdf", "section": "Sec 68", "subject": "Corporate Law", "page_start": 1, "page_end": 2, "rank_score": -1.5}]):
        mock_cs = AsyncMock()
        mock_cs.is_ready = lambda: True
        mock_cs.query = AsyncMock(side_effect=TimeoutError("Pinecone connection timed out"))
        
        meta = {}
        res = await hybrid_search.hybrid_retrieve(
            query="buy-back of shares",
            cloud_store=mock_cs,
            namespace="v2-ca-inter",
            level="Inter",
            db_path="data/app_staging.db",
            meta=meta
        )
        print("\nCase 2 (Dense fails, FTS serves):")
        print(f"  candidate_chunks count: {len(res)}")
        print(f"  meta: {meta}")
        assert len(res) == 1
        assert meta["dense_ok"] is False
        assert meta["fts_ok"] is True
        assert meta["retrieval_degraded"] is True
        print("  -> Passed! (Will serve answer with retrieval_degraded=True)")

    # Case 3: Both dense and FTS fail/timeout with 0 usable chunks -> retrieval_error
    with patch("hybrid_search.fts_search", side_effect=Exception("SQLite locked")):
        mock_cs = AsyncMock()
        mock_cs.is_ready = lambda: True
        mock_cs.query = AsyncMock(side_effect=Exception("Pinecone DNS lookup failed"))
        
        meta = {}
        res = await hybrid_search.hybrid_retrieve(
            query="buy-back of shares",
            cloud_store=mock_cs,
            namespace="v2-ca-inter",
            level="Inter",
            db_path="data/app_staging.db",
            meta=meta
        )
        print("\nCase 3 (Both fail with 0 usable chunks):")
        print(f"  candidate_chunks count: {len(res)}")
        print(f"  meta: {meta}")
        assert len(res) == 0
        assert meta["dense_ok"] is False
        assert meta["fts_ok"] is False
        print("  -> Passed! (Will map to source_mode='retrieval_error' in app.py)")

if __name__ == "__main__":
    asyncio.run(test_cases())
