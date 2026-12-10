import unittest
from unittest.mock import patch, MagicMock, AsyncMock
import numpy as np

from reranker import CrossEncoderReranker, get_reranker


class TestCrossEncoderReranker(unittest.IsolatedAsyncioTestCase):
    """Unit tests for CrossEncoderReranker and 2-stage retrieval pipeline."""

    def test_singleton_get_reranker(self):
        """Verify get_reranker returns a singleton instance."""
        r1 = get_reranker()
        r2 = get_reranker()
        self.assertIs(r1, r2)
        self.assertIsInstance(r1, CrossEncoderReranker)

    async def test_rerank_empty_chunks(self):
        """Reranking empty list should immediately return empty list."""
        reranker = CrossEncoderReranker()
        result = await reranker.rerank(query="What is Section 115BAC?", chunks=[], top_k=4)
        self.assertEqual(result, [])

    async def test_rerank_disabled_fallback(self):
        """When reranker is disabled, falls back to original vector scores and applies min_score & top_k."""
        reranker = CrossEncoderReranker(enabled=False)
        self.assertFalse(reranker.is_available())

        chunks = [
            {"content": "Chunk A - study material paragraph on income tax provisions.", "score": 0.40, "doc_name": "DocA"},
            {"content": "Chunk B - study material paragraph on income tax provisions.", "score": 0.90, "doc_name": "DocB"},
            {"content": "Chunk C - study material paragraph on income tax provisions.", "score": 0.75, "doc_name": "DocC"},
            {"content": "Chunk D - study material paragraph on income tax provisions.", "score": 0.65, "doc_name": "DocD"},
            {"content": "Chunk E - study material paragraph on income tax provisions.", "score": 0.80, "doc_name": "DocE"},
        ]

        # Top 2 with min_score 0.70
        results = await reranker.rerank(
            query="test query",
            chunks=chunks,
            top_k=2,
            min_score=0.70
        )

        self.assertEqual(len(results), 2)
        self.assertTrue(results[0]["content"].startswith("Chunk B"))
        self.assertTrue(results[1]["content"].startswith("Chunk E"))
        self.assertEqual(results[0]["original_score"], 0.90)
        self.assertEqual(results[0]["rerank_score"], 0.90)

    @patch.dict("os.environ", {"RERANK_FUSION_WEIGHT": "0"})
    async def test_rerank_scoring_and_sorting(self):
        """FlashRank scores every candidate, results are sorted by rerank score, filtered and capped at top_k."""
        reranker = CrossEncoderReranker(enabled=True, provider="local")

        # Dense scores kept below RERANK_DENSE_FLOOR so the dense-rescue safety net does not re-add chunks.
        candidate_chunks = [
            {"content": "Low relevance chunk about partnership accounts and goodwill.", "score": 0.50, "doc_name": "Doc1"},
            {"content": "Exact match for Section 115BAC slabs under the new tax regime.", "score": 0.45, "doc_name": "Doc2"},
            {"content": "Medium relevance chunk about rates of income tax for individuals.", "score": 0.48, "doc_name": "Doc3"},
            {"content": "High relevance chunk about rebates under section 87A of the Act.", "score": 0.46, "doc_name": "Doc4"},
            {"content": "Irrelevant chunk about GST return filing and due dates for GSTR-3B.", "score": 0.44, "doc_name": "Doc5"},
            {"content": "Another high relevance chunk on default tax regime and its slabs.", "score": 0.43, "doc_name": "Doc6"},
        ]
        mock_scores = {0: 0.45, 1: 0.96, 2: 0.72, 3: 0.91, 4: 0.30, 5: 0.84}

        fake_ranker = MagicMock()
        fake_ranker.rerank.side_effect = lambda req: [
            {"id": p["id"], "text": p["text"], "score": mock_scores[p["id"]]} for p in req.passages
        ]
        reranker._local_ranker = fake_ranker

        reranked = await reranker.rerank(
            query="What are the Section 115BAC slabs?",
            chunks=candidate_chunks,
            top_k=4,
            min_rerank_score=0.62,
        )

        fake_ranker.rerank.assert_called_once()
        self.assertEqual(len(reranked), 4)
        self.assertEqual([c["doc_name"] for c in reranked], ["Doc2", "Doc4", "Doc6", "Doc3"])
        self.assertAlmostEqual(reranked[0]["rerank_score"], 0.96)
        self.assertTrue(all(c["reranked"] for c in reranked))
        self.assertNotIn("Doc1", [c["doc_name"] for c in reranked])
        self.assertNotIn("Doc5", [c["doc_name"] for c in reranked])

    @patch.dict("os.environ", {"RERANK_FUSION_WEIGHT": "1.0"})
    async def test_rerank_blends_fusion_order(self):
        """With fusion weight 1.0 the cross-encoder rank is blended with the upstream fusion rank (RRF-style)."""
        reranker = CrossEncoderReranker(enabled=True, provider="local")
        candidate_chunks = [
            {"content": "Low relevance chunk about partnership accounts and goodwill.", "score": 0.50, "doc_name": "Doc1"},
            {"content": "Exact match for Section 115BAC slabs under the new tax regime.", "score": 0.45, "doc_name": "Doc2"},
            {"content": "Medium relevance chunk about rates of income tax for individuals.", "score": 0.48, "doc_name": "Doc3"},
            {"content": "High relevance chunk about rebates under section 87A of the Act.", "score": 0.46, "doc_name": "Doc4"},
            {"content": "Irrelevant chunk about GST return filing and due dates for GSTR-3B.", "score": 0.44, "doc_name": "Doc5"},
            {"content": "Another high relevance chunk on default tax regime and its slabs.", "score": 0.43, "doc_name": "Doc6"},
        ]
        mock_scores = {0: 0.45, 1: 0.96, 2: 0.72, 3: 0.91, 4: 0.30, 5: 0.84}
        fake_ranker = MagicMock()
        fake_ranker.rerank.side_effect = lambda req: [
            {"id": p["id"], "text": p["text"], "score": mock_scores[p["id"]]} for p in req.passages
        ]
        reranker._local_ranker = fake_ranker

        reranked = await reranker.rerank(
            query="What are the Section 115BAC slabs?",
            chunks=candidate_chunks,
            top_k=4,
            min_rerank_score=0.62,
        )

        # Doc3 (fusion #3, CE #4) now edges out Doc6 (fusion #6, CE #3); raw CE scores are preserved.
        self.assertEqual([c["doc_name"] for c in reranked], ["Doc2", "Doc4", "Doc3", "Doc6"])
        self.assertAlmostEqual(reranked[0]["rerank_score"], 0.96)
        self.assertNotIn("Doc5", [c["doc_name"] for c in reranked])

    async def test_rerank_graceful_inference_error_handling(self):
        """A FlashRank inference error falls back to dense-score ordering instead of failing the request."""
        reranker = CrossEncoderReranker(enabled=True)
        reranker.provider = "local"
        fake_ranker = MagicMock()
        fake_ranker.rerank.side_effect = RuntimeError("ONNX runtime error")
        reranker._local_ranker = fake_ranker

        chunks = [
            {"content": "Chunk about Section 44AD presumptive taxation for small businesses.", "score": 0.70, "doc_name": "A"},
            {"content": "Chunk about Section 44ADA presumptive taxation for professionals.", "score": 0.80, "doc_name": "B"},
        ]
        result = await reranker.rerank(query="44AD", chunks=chunks, top_k=2, min_rerank_score=0.0)
        self.assertEqual([c["doc_name"] for c in result], ["B", "A"])
        self.assertFalse(result[0]["reranked"])

    async def test_api_chat_two_stage_retrieval_flow(self):
        """Integration test: Verify /api/chat retrieves top 20, reranks, and gives strictly top 4 to LLM."""
        from fastapi.testclient import TestClient
        import app

        client = TestClient(app.app)

        # Create 20 mock candidate chunks
        twenty_candidates = [
            {
                "id": f"chunk-{i}",
                "content": f"Passage content number {i} regarding Income Tax Act.",
                "score": 0.60 + (i * 0.01),
                "doc_name": f"Module_{i}",
                "section": f"Section {i}",
                "subject": "Taxation"
            }
            for i in range(20)
        ]

        # Top 4 reranked chunks returned by reranker
        reranked_top_4 = [
            {
                "id": "chunk-19",
                "content": "Top reranked chunk 1",
                "score": 0.98,
                "rerank_score": 0.98,
                "original_score": 0.79,
                "doc_name": "Module_19",
                "section": "Section 19",
                "subject": "Taxation"
            },
            {
                "id": "chunk-18",
                "content": "Top reranked chunk 2",
                "score": 0.95,
                "rerank_score": 0.95,
                "original_score": 0.78,
                "doc_name": "Module_18",
                "section": "Section 18",
                "subject": "Taxation"
            },
            {
                "id": "chunk-17",
                "content": "Top reranked chunk 3",
                "score": 0.92,
                "rerank_score": 0.92,
                "original_score": 0.77,
                "doc_name": "Module_17",
                "section": "Section 17",
                "subject": "Taxation"
            },
            {
                "id": "chunk-16",
                "content": "Top reranked chunk 4",
                "score": 0.89,
                "rerank_score": 0.89,
                "original_score": 0.76,
                "doc_name": "Module_16",
                "section": "Section 16",
                "subject": "Taxation"
            },
        ]

        with patch("app.cloud_store.query", new_callable=AsyncMock) as mock_query, \
             patch("app.cloud_store.is_ready", return_value=True), \
             patch("app.hybrid_search.fts_search", return_value=[]), \
             patch("app.ai._retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch("app.reranker.rerank", new_callable=AsyncMock) as mock_rerank, \
             patch("app.ai.get_response", new_callable=AsyncMock) as mock_ai_response, \
             patch("app.db.log_chat_interaction"):

            mock_query.return_value = twenty_candidates
            mock_rerank.return_value = reranked_top_4
            mock_ai_response.return_value = {
                "reply": "According to Section 115BAC, rates are applicable as follows.",
                "source": "grounded",
                "top_score": 0.98,
                "model_used": "gemini-2.5-flash"
            }

            resp = client.post(
                "/api/chat",
                data={
                    "message": "What are the Section 115BAC tax slabs?",
                    "course": "CA",
                    "level": "Inter"
                }
            )

            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertIn("Section 115BAC", data["reply"])

            # Verify Stage 1 fetched PINECONE_TOP_K dense candidates
            mock_query.assert_called_once()
            _, query_kwargs = mock_query.call_args
            self.assertEqual(query_kwargs.get("top_k"), app.PINECONE_TOP_K)

            # Verify Stage 2 received all 20 candidate chunks
            mock_rerank.assert_called_once()
            _, rerank_kwargs = mock_rerank.call_args
            self.assertEqual(len(rerank_kwargs.get("chunks")), 20)
            self.assertEqual(rerank_kwargs.get("top_k"), app.RERANK_TOP_K)

            # Verify Stage 3 passed strictly the reranked top 4 chunks to LLM
            mock_ai_response.assert_called_once()
            _, ai_kwargs = mock_ai_response.call_args
            self.assertEqual(len(ai_kwargs.get("context_chunks")), 4)
            self.assertEqual(ai_kwargs.get("context_chunks")[0]["id"], "chunk-19")
            self.assertEqual(ai_kwargs.get("context_chunks")[0]["rerank_score"], 0.98)


if __name__ == "__main__":
    unittest.main()
