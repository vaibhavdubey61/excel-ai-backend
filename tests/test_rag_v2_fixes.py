"""
tests/test_rag_v2_fixes.py
===========================
Deterministic unit & integration tests verifying:
1. syllabus.py: v2- default prefix, hyphen normalization, PINECONE_NAMESPACE override, pyq_namespace.
2. reranker.py: sliding-window chunk splitting preserving leading [...] headers, max-window scoring,
   RERANK_DENSE_FLOOR safety net rescue, and env-configurable Jina/Cohere models.
3. app.py: empty-FTS error masking fix (single & multi-paper), reranker exception passthrough,
   _resolve_source_mode score fallback, and namespace/pyq_namespace observability logging.
4. ai_service.py + app.py: clean fallback prompt separation (no Source citations or PYQ exemplars)
   and _sanitize_fallback_reply / streaming sanitizer across both streaming and non-streaming paths.
"""

import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

import ai_service
import app as app_module
import reranker as reranker_mod
import syllabus


class TestNamespaceResolution(unittest.TestCase):
    def test_default_prefix_v2_when_unset(self):
        env_clean = {k: v for k, v in os.environ.items() if k not in ("PINECONE_NAMESPACE", "PINECONE_NAMESPACE_PREFIX")}
        with patch.dict(os.environ, env_clean, clear=True):
            self.assertEqual(syllabus.namespace("CA", "Inter"), "v2-ca-inter")
            self.assertEqual(syllabus.namespace("CA", "Foundation"), "v2-ca-foundation")
            self.assertEqual(syllabus.namespace("CA", "Final"), "v2-ca-final")
            self.assertEqual(syllabus.pyq_namespace("CA", "Inter"), "v2-ca-inter-pyq")

    def test_prefix_normalization_appends_hyphen(self):
        with patch.dict(os.environ, {"PINECONE_NAMESPACE": "", "PINECONE_NAMESPACE_PREFIX": "v2"}):
            self.assertEqual(syllabus.namespace("CA", "Inter"), "v2-ca-inter")
        with patch.dict(os.environ, {"PINECONE_NAMESPACE": "", "PINECONE_NAMESPACE_PREFIX": "v2-"}):
            self.assertEqual(syllabus.namespace("CA", "Inter"), "v2-ca-inter")
        with patch.dict(os.environ, {"PINECONE_NAMESPACE": "", "PINECONE_NAMESPACE_PREFIX": "staging"}):
            self.assertEqual(syllabus.namespace("CA", "Inter"), "staging-ca-inter")

    def test_explicit_namespace_override_preserved(self):
        with patch.dict(os.environ, {"PINECONE_NAMESPACE": "v2_verbatim", "PINECONE_NAMESPACE_PREFIX": "v2-"}):
            self.assertEqual(syllabus.namespace("CA", "Inter"), "v2_verbatim")


class TestRerankerSlidingWindowAndSafetyNet(unittest.IsolatedAsyncioTestCase):
    def test_split_chunk_windows_preserves_header_and_tail(self):
        header = "[Corporate and Other Laws | 87785bos-aps2160-p2-ch2.pdf | Section 2(4) (Pages 23-25)]"
        front_matter = ("Noscitur a Sociis discussion. " * 60)[:1800]
        tail_matter = (
            "Doctrine of Contemporanea Expositio est optima et fortissinia in lege. "
            "Optima legum interpres est consuetude (Cox Vs. Leigh 43 LJQB 123) for ancient statutes."
        )
        full_chunk = f"{header}\n{front_matter}\n{tail_matter}"
        windows = reranker_mod.split_chunk_windows(full_chunk, window_size=1000, overlap=250)

        self.assertGreaterEqual(len(windows), 3)
        for w in windows:
            self.assertTrue(w.startswith(header), f"Window missing header: {w[:80]}")
            self.assertLessEqual(len(w), len(header) + 1 + 1000)

        # Verify tail content past char 1840 is completely covered in a window
        self.assertTrue(any("Cox Vs. Leigh" in w and "Contemporanea Expositio" in w for w in windows))

        # Short chunks <= 1000 chars remain single window untouched
        short = f"{header}\nShort legal provision."
        self.assertEqual(reranker_mod.split_chunk_windows(short), [short])

    async def test_local_flashrank_max_window_score_and_single_batch(self):
        header = "[Corporate and Other Laws | 87785bos-aps2160-p2-ch2.pdf | Section 2(4)]"
        body = ("Filler introductory text about Noscitur a Sociis. " * 45) + (
            "Doctrine of Contemporanea Expositio and Cox Vs. Leigh for ancient statutes."
        )
        long_chunk = {
            "id": "87785bos_aps2160_p2_ch2_pdf_c0022",
            "doc_name": "87785bos-aps2160-p2-ch2.pdf",
            "content": f"{header}\n{body}",
            "score": 0.74,
        }

        ranker = reranker_mod.CrossEncoderReranker(enabled=True, provider="local")
        mock_local = MagicMock()

        def fake_flashrank(req):
            # Score window containing Cox Vs. Leigh high (0.91), earlier windows low (0.002)
            out = []
            for p in req.passages:
                score = 0.91 if "Cox Vs. Leigh" in p["text"] else 0.002
                out.append({"id": p["id"], "score": score})
            return out

        mock_local.rerank.side_effect = fake_flashrank
        ranker._local_ranker = mock_local

        res = await ranker.rerank(
            query="Contemporanea Expositio and Cox vs Leigh",
            chunks=[long_chunk],
            top_k=6,
            min_rerank_score=0.05,
        )
        mock_local.rerank.assert_called_once()
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["id"], "87785bos_aps2160_p2_ch2_pdf_c0022")
        self.assertAlmostEqual(res[0]["rerank_score"], 0.91, places=4)
        self.assertIn("Cox Vs. Leigh", res[0]["content"])

    async def test_dense_floor_safety_net_rescues_strong_dense_candidates(self):
        chunks = [
            {"id": "c1", "doc_name": "tax.pdf", "content": "Section 40A(3) cash disallowance Rs 10,000.", "score": 0.71},
            {"id": "c2", "doc_name": "tax2.pdf", "content": "Unrelated low score chunk.", "score": 0.50},
        ]
        ranker = reranker_mod.CrossEncoderReranker(enabled=True, provider="local")
        mock_local = MagicMock()
        mock_local.rerank.side_effect = lambda req: [{"id": p["id"], "score": 0.001} for p in req.passages]
        ranker._local_ranker = mock_local

        with patch.dict(os.environ, {"RERANK_DENSE_FLOOR": "0.62"}):
            rescued = await ranker.rerank(
                query="Section 40A(3) cash payment limit",
                chunks=chunks,
                top_k=6,
                min_rerank_score=0.05,
            )
            self.assertEqual(len(rescued), 1)
            self.assertEqual(rescued[0]["id"], "c1")
            self.assertTrue(rescued[0]["dense_floor_rescue"])
            self.assertGreater(rescued[0]["rerank_score"], 0.05)

            # Below RERANK_DENSE_FLOOR -> NOT rescued
            low_only = [{"id": "c_low", "doc_name": "tax.pdf", "content": "Weak match.", "score": 0.55}]
            not_rescued = await ranker.rerank(
                query="unrelated",
                chunks=low_only,
                top_k=6,
                min_rerank_score=0.05,
            )
            self.assertEqual(not_rescued, [])

    async def test_cloud_reranker_models_env_configurable(self):
        with patch.dict(os.environ, {
            "RERANKER_PROVIDER": "jina",
            "JINA_API_KEY": "test-jina-key",
            "JINA_RERANKER_MODEL": "jina-reranker-v3-custom",
            "COHERE_API_KEY": "test-cohere-key",
            "COHERE_RERANKER_MODEL": "rerank-v3.5-custom",
        }):
            self.assertEqual(reranker_mod.CrossEncoderReranker(provider="jina").jina_model, "jina-reranker-v3-custom")
            self.assertEqual(reranker_mod.CrossEncoderReranker(provider="cohere").cohere_model, "rerank-v3.5-custom")

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"results": [{"index": 0, "relevance_score": 0.88}]}
            with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp) as mock_post:
                jina_r = reranker_mod.CrossEncoderReranker(enabled=True, provider="jina")
                out = await jina_r.rerank("query", [{"id": "c1", "content": "Valid ICAI provision text under Section 68 of Companies Act.", "score": 0.7}])
                self.assertEqual(len(out), 1)
                self.assertEqual(mock_post.call_args.kwargs["json"]["model"], "jina-reranker-v3-custom")

                cohere_r = reranker_mod.CrossEncoderReranker(enabled=True, provider="cohere")
                out_c = await cohere_r.rerank("query", [{"id": "c1", "content": "Valid ICAI provision text under Section 68 of Companies Act.", "score": 0.7}])
                self.assertEqual(len(out_c), 1)
                self.assertEqual(mock_post.call_args.kwargs["json"]["model"], "rerank-v3.5-custom")


class TestAppRetrievalGuardsAndObservability(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app_module.app)
        app_module.chat_limiter.requests.clear()

    def test_empty_fts_dense_error_returns_retrieval_error_not_fallback(self):
        async def mock_hybrid(*args, **kwargs):
            meta = kwargs.get("meta")
            if meta is not None:
                meta["dense_ok"] = False
                meta["fts_ok"] = True
                meta["dense_error"] = "Gemini 429 QuotaExhaustedError"
                meta["fts_error"] = None
                meta["dense_count"] = 0
                meta["fts_count"] = 0
                meta["retrieval_degraded"] = False
            return []

        with patch("hybrid_search.hybrid_retrieve", side_effect=mock_hybrid), \
             patch.object(app_module.ai, "_retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch.object(app_module.ai, "get_response", new_callable=AsyncMock) as mock_ai, \
             patch("app.db.log_chat_interaction"):
            mock_ai.return_value = {
                "reply": "Standard statutory overview.",
                "source": "fallback",
                "top_score": 0.0,
                "model_used": "gemini-flash-lite-latest",
            }
            res = self.client.post(
                "/api/chat",
                data={
                    "message": "What are the statutory conditions for buy-back under Section 68?",
                    "course": "CA",
                    "level": "Inter",
                    "stream": "false",
                    "debug": "true",
                },
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["source_mode"], "retrieval_error")
            self.assertNotIn("Not found in your uploaded ICAI study material", data["reply"])

    def test_reranker_exception_passthrough_populates_rerank_score(self):
        cand = {
            "id": "c1",
            "doc_name": "87785bos-aps2160-p2-ch2.pdf",
            "content": "Contemporanea Expositio est optima et fortissinia in lege.",
            "score": 0.78,
            "page_start": 24,
            "page_end": 25,
        }

        async def mock_hybrid(*args, **kwargs):
            meta = kwargs.get("meta")
            if meta is not None:
                meta.update({"dense_ok": True, "fts_ok": True, "dense_count": 1, "fts_count": 0, "retrieval_degraded": False})
            return [cand]

        with patch("hybrid_search.hybrid_retrieve", side_effect=mock_hybrid), \
             patch.object(app_module.reranker, "rerank", new_callable=AsyncMock, side_effect=RuntimeError("ONNX crash")), \
             patch.object(app_module.ai, "_retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch.object(app_module.ai, "get_response", new_callable=AsyncMock) as mock_ai, \
             patch("app.db.log_chat_interaction"):
            mock_ai.return_value = {
                "reply": "Grounded statutory provision.",
                "source": "material",
                "top_score": 0.78,
                "model_used": "gemini-flash-lite-latest",
            }
            res = self.client.post(
                "/api/chat",
                data={
                    "message": "What are the legal rules for Contemporanea Expositio est optima et fortissinia in lege under Interpretation of Statutes?",
                    "course": "CA",
                    "level": "Inter",
                    "stream": "false",
                    "debug": "true",
                },
            )
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["source_mode"], "material")
            self.assertGreaterEqual(data["debug"]["top_rerank_score"], 0.78)
            self.assertEqual(data["debug"]["namespace"], "v2-ca-inter")
            self.assertEqual(data["debug"]["pyq_namespace"], "v2-ca-inter-pyq")

    def test_resolve_source_mode_uses_score_when_rerank_score_absent(self):
        mode, rmode, top_s = app_module._resolve_source_mode(
            chunks=[{"id": "c1", "score": 0.72}],
            candidate_chunks=[{"id": "c1", "score": 0.72}],
            retrieval_errored=False,
            circuit_state="closed",
        )
        self.assertEqual(mode, "material")
        self.assertEqual(rmode, "material")
        self.assertAlmostEqual(top_s, 0.72, places=4)


# These tests exercise the general-knowledge fallback path, so strict CA Inter grounding is turned off.
@patch.dict(os.environ, {"STRICT_GROUNDING_LEVELS": "none"})
class TestFallbackGroundingContract(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_fallback_reply_strips_citations_and_pyq_badges(self):
        dirty = (
            "[May 2026 PYQ | Paper 2: Corporate and Other Laws | Question 1(a) | 5 Marks]\n"
            "Section 68(1) allows buy-back out of free reserves (subject to 25% cap). "
            "*(Source: 87785bos-aps2160-p2-ch4.pdf, Page 14)*\n\n"
            "Additional condition (a) applies (Source: dummy.pdf, Pages 10-11).\n"
            "Source: fabricated_module.pdf, Page 99\n"
            "[Source: ch1.pdf, Page 2]"
        )
        cleaned = ai_service._sanitize_fallback_reply(dirty)
        self.assertNotIn("(Source:", cleaned)
        self.assertNotIn("PYQ |", cleaned)
        self.assertNotIn("fabricated_module.pdf", cleaned)
        self.assertNotIn("[Source:", cleaned)
        self.assertIn("Section 68(1) allows buy-back out of free reserves (subject to 25% cap).", cleaned)
        self.assertIn("Additional condition (a) applies.", cleaned)

    async def test_fallback_prompts_omit_citations_and_pyq_exemplars(self):
        ai = ai_service.AIService(api_key="test-key-1234567890")
        captured = {}

        async def fake_call_llm(prompt, images=None, system_instruction="", max_tokens=4096, json_mode=False):
            captured["prompt"] = prompt
            captured["system"] = system_instruction
            return "[May 2026 PYQ | Paper 2]\nGeneral answer text. *(Source: fake.pdf, Page 12)*"

        with patch.object(ai, "_call_llm", side_effect=fake_call_llm):
            res = await ai.get_response(
                message="Explain the offside rule in FIFA football matches in detail.",
                context_chunks=[],
                course="CA",
                level="Inter",
                pyq_exemplars=[{"doc_name": "93637bos.pdf", "content": "[May 2026 PYQ] sample"}],
            )
            self.assertEqual(res["source"], "fallback")
            self.assertNotIn("*(Source: <pdf>, Page <n>)*", captured["system"])
            self.assertNotIn("ICAI MAY 2026 SUGGESTED ANSWER FORMATTING BLUEPRINTS", captured["prompt"])
            self.assertNotIn("[May 2026 PYQ", captured["prompt"])
            self.assertNotIn("(Source:", res["reply"])
            self.assertNotIn("PYQ", res["reply"])

    async def test_streaming_fallback_strips_split_citations_and_pyq_tokens(self):
        ai = ai_service.AIService(api_key="test-key-1234567890")
        captured = {}

        async def fake_stream_llm(prompt, images=None, system_instruction="", max_tokens=4096):
            captured["prompt"] = prompt
            captured["system"] = system_instruction
            for tok in [
                "[May 2026 ",
                "PYQ | Q1]\n",
                "Offside ",
                "applies in football ",
                "*(Source: fake",
                ".pdf, Page 9)*.",
            ]:
                yield tok

        with patch.object(ai, "_stream_llm", side_effect=fake_stream_llm):
            tokens = []
            async for tok in ai.stream_response(
                message="Explain the offside rule in FIFA football matches in detail.",
                context_chunks=[],
                course="CA",
                level="Inter",
                pyq_exemplars=[{"doc_name": "93637bos.pdf", "content": "[May 2026 PYQ] sample"}],
            ):
                tokens.append(tok)

            joined = "".join(tokens)
            self.assertNotIn("*(Source: <pdf>, Page <n>)*", captured["system"])
            self.assertNotIn("ICAI MAY 2026 SUGGESTED ANSWER FORMATTING BLUEPRINTS", captured["prompt"])
            self.assertNotIn("(Source:", joined)
            self.assertNotIn("PYQ |", joined)
            self.assertIn("Offside applies in football.", joined)

    def test_api_chat_fallback_streaming_and_nonstreaming_sanitize_reply(self):
        client = TestClient(app_module.app)
        app_module.chat_limiter.requests.clear()

        async def mock_hybrid(*args, **kwargs):
            meta = kwargs.get("meta")
            if meta is not None:
                meta.update({"dense_ok": True, "fts_ok": True, "dense_count": 0, "fts_count": 0, "retrieval_degraded": False})
            return []

        async def mock_stream(*args, **kwargs):
            yield "[May 2026 PYQ | Paper 1]\nFootball offside explanation. *(Source: leaked.pdf, Page 3)*"

        with patch("hybrid_search.hybrid_retrieve", side_effect=mock_hybrid), \
             patch.object(app_module.ai, "_retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch.object(app_module.ai, "stream_response", side_effect=mock_stream), \
             patch("app.db.log_chat_interaction") as mock_log:
            resp = client.post(
                "/api/chat",
                data={
                    "message": "Explain the offside rule in FIFA football matches in detail.",
                    "course": "CA",
                    "level": "Inter",
                    "stream": "true",
                },
            )
            self.assertEqual(resp.status_code, 200)
            events = [
                json.loads(line[6:])
                for line in resp.text.splitlines()
                if line.startswith("data: ")
            ]
            done_ev = next(e for e in events if e.get("event") == "done")
            self.assertEqual(done_ev["source_mode"], "fallback")
            self.assertNotIn("(Source:", done_ev["reply"])
            self.assertNotIn("PYQ |", done_ev["reply"])
            self.assertIn("Football offside explanation.", done_ev["reply"])
            logged_preview = mock_log.call_args.kwargs["answer_preview"]
            self.assertNotIn("(Source:", logged_preview)
            self.assertNotIn("PYQ |", logged_preview)


if __name__ == "__main__":
    unittest.main()
