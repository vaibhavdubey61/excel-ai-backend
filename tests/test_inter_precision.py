"""
Regression tests for the CA Inter precision / performance pass:
  - keyword (FTS5) index bundle loading and statutory-aware query building
  - follow-up detection ("Explain AS 22" is a question, "explain again" is a follow-up)
  - strict grounding for statutory CA Inter questions (no answers from memory)
  - NOT_IN_MATERIAL answers are labelled/bannered as fallback, not presented as material
  - relevance-first ordering of LLM context, query-embedding cache, env precedence, admin hardening
"""
import asyncio
import gzip
import importlib
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import hybrid_search
from ai_service import (
    STRICT_NOT_IN_MATERIAL_MESSAGE,
    sanitize_and_merge_chunks,
    should_refuse_ungrounded,
)


def _write_bundle(path, rows):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


_ROWS = [
    {"chunk_id": "c1", "namespace": "v2-ca-inter", "course": "CA", "level": "Inter", "subject": "Taxation",
     "section_or_standard": "Section 44AD", "doc_name": "pgbp.pdf", "page_start": "115", "page_end": "116",
     "content": "[Taxation | pgbp.pdf | Section 44AD] Presumptive taxation: eligible assessee, 8% of turnover, 6% for digital receipts."},
    {"chunk_id": "c2", "namespace": "v2-ca-inter", "course": "CA", "level": "Inter", "subject": "Taxation",
     "section_or_standard": "Section 44ADA", "doc_name": "pgbp.pdf", "page_start": "120", "page_end": "121",
     "content": "[Taxation | pgbp.pdf | Section 44ADA] Presumptive taxation for specified professionals at 50% of gross receipts."},
    {"chunk_id": "c3", "namespace": "v2-ca-inter", "course": "CA", "level": "Inter", "subject": "Taxation",
     "section_or_standard": "Section 16", "doc_name": "itc.pdf", "page_start": "13", "page_end": "14",
     "content": "[Taxation | itc.pdf | Section 16] Eligibility and conditions for taking input tax credit under CGST."},
    {"chunk_id": "c4", "namespace": "v2-ca-inter", "course": "CA", "level": "Inter", "subject": "Taxation",
     "section_or_standard": "Section 16", "doc_name": "salary.pdf", "page_start": "60", "page_end": "61",
     "content": "[Taxation | salary.pdf | Section 16] Standard deduction from salary income and entertainment allowance."},
    {"chunk_id": "c5", "namespace": "v2-ca-final", "course": "CA", "level": "Final", "subject": "Taxation",
     "section_or_standard": "Section 44AD", "doc_name": "final.pdf", "page_start": "1", "page_end": "1",
     "content": "[Taxation | final.pdf | Section 44AD] Final level text that must not leak into Inter results."},
]


class TestKeywordIndex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fts_test_")
        self.db = os.path.join(self.tmp, "fts.db")
        self.bundle_dir = os.path.join(self.tmp, "fts")
        os.makedirs(self.bundle_dir)
        self.bundle = os.path.join(self.bundle_dir, "ca_inter.jsonl.gz")
        _write_bundle(self.bundle, _ROWS)

    def test_bundle_load_is_idempotent_and_namespace_scoped(self):
        first = hybrid_search.load_fts_bundle(self.bundle, db_path=self.db)
        self.assertEqual(first["status"], "loaded")
        self.assertEqual(first["rows"], 5)
        again = hybrid_search.load_fts_bundle(self.bundle, db_path=self.db)
        self.assertEqual(again["status"], "up_to_date")

        # A different bundle for another namespace must not wipe the first one.
        other = os.path.join(self.bundle_dir, "other.jsonl.gz")
        _write_bundle(other, [dict(_ROWS[0], chunk_id="x1", namespace="v2-ca-foundation", level="Foundation")])
        hybrid_search.load_fts_bundle(other, db_path=self.db)
        counts = hybrid_search.fts_row_counts(db_path=self.db)
        self.assertEqual(counts.get("v2-ca-inter"), 4)
        self.assertEqual(counts.get("v2-ca-foundation"), 1)

    def test_ensure_loads_all_bundles_in_dir(self):
        res = hybrid_search.ensure_fts_bundles_loaded(bundle_dir=self.bundle_dir, db_path=self.db)
        self.assertEqual([r["status"] for r in res], ["loaded"])

    def test_statutory_reference_ranks_exact_section_first(self):
        hybrid_search.load_fts_bundle(self.bundle, db_path=self.db)
        res = hybrid_search.fts_search(
            "Who is eligible for presumptive taxation under section 44AD?",
            namespace="v2-ca-inter", level="Inter", top_k=5, db_path=self.db,
        )
        self.assertEqual(res[0]["id"], "c1")
        self.assertNotIn("c5", [r["id"] for r in res])  # other level / namespace excluded

    def test_section_number_disambiguated_by_topic_words(self):
        hybrid_search.load_fts_bundle(self.bundle, db_path=self.db)
        res = hybrid_search.fts_search(
            "conditions for input tax credit u/s 16(2) of CGST",
            namespace="v2-ca-inter", level="Inter", top_k=5, db_path=self.db,
        )
        self.assertEqual(res[0]["id"], "c3")  # GST s.16, not Income-tax s.16

    def test_query_builder_normalises_statutory_shorthand(self):
        stat_q, kw_q = hybrid_search.build_fts_queries("deduction u/s 80C and sec. 24(b)")
        self.assertIn('"section 80c"', stat_q)
        self.assertIn('"section 24 b"', stat_q)
        self.assertIn('"section 24"', stat_q)
        self.assertIn("deduction", kw_q)
        stat_q2, kw_q2 = hybrid_search.build_fts_queries("Explain Porter's five forces model")
        self.assertEqual(stat_q2, "")
        self.assertNotIn("explain", kw_q2)
        self.assertIn("porter", kw_q2)


class TestFollowupDetection(unittest.TestCase):
    def test_standalone_questions_are_not_followups(self):
        import app
        for q in ["Explain AS 22", "Explain Section 115BAC tax slabs", "Summarize SA 230", "Explain Porter five forces model"]:
            self.assertFalse(app.is_referential_followup(q), q)

    def test_real_followups_are_detected(self):
        import app
        for q in ["explain again", "explain this", "give an example", "what about section 44ADA",
                  "Is there any exception to section 68?", "explain this provision in simple words", "continue"]:
            self.assertTrue(app.is_referential_followup(q), q)

    def test_explain_question_without_history_is_answered_not_clarified(self):
        from fastapi.testclient import TestClient
        import app
        client = TestClient(app.app)
        with patch("app.ai.get_response", new_callable=AsyncMock) as mock_ai, \
             patch("app.db.log_chat_interaction"):
            mock_ai.return_value = {"reply": "AS 22 deals with accounting for taxes on income.", "source": "material",
                                    "top_score": 0.9, "model_used": "x"}
            res = client.post("/api/chat", data={"message": "Explain AS 22", "course": "CA", "level": "Inter"})
        self.assertEqual(res.status_code, 200)
        self.assertNotEqual(res.json()["source_mode"], "clarification")
        mock_ai.assert_called_once()


class TestStrictGrounding(unittest.TestCase):
    def test_policy(self):
        with patch.dict(os.environ, {"STRICT_GROUNDING_LEVELS": "Inter"}):
            self.assertTrue(should_refuse_ungrounded("Conditions for ITC under section 16?", "Inter"))
            self.assertTrue(should_refuse_ungrounded("What is AS 22?", "Inter"))
            self.assertFalse(should_refuse_ungrounded("Explain Porter five forces", "Inter"))
            self.assertFalse(should_refuse_ungrounded("Give me practice questions on GST", "Inter", scenario="PRACTICE"))
            self.assertFalse(should_refuse_ungrounded("section 44AD", "Final"))
            self.assertFalse(should_refuse_ungrounded("section 44AD", "Inter", has_images=True))
        with patch.dict(os.environ, {"STRICT_GROUNDING_LEVELS": "none"}):
            self.assertFalse(should_refuse_ungrounded("Conditions for ITC under section 16?", "Inter"))

    def test_streaming_refuses_without_llm_call_when_nothing_retrieved(self):
        from fastapi.testclient import TestClient
        import app
        client = TestClient(app.app)
        with patch.dict(os.environ, {"STRICT_GROUNDING_LEVELS": "Inter"}), \
             patch("app.cloud_store.query", new_callable=AsyncMock, return_value=[]), \
             patch("app.hybrid_search.fts_search", return_value=[]), \
             patch("app.ai._retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch("app.ai.stream_response") as mock_stream, \
             patch("app.db.log_chat_interaction"):
            res = client.post("/api/chat", data={"message": "What is the penalty under section 271AAC?",
                                                 "course": "CA", "level": "Inter", "stream": "true"})
        self.assertEqual(res.status_code, 200)
        self.assertIn('"source_mode": "not_in_material"', res.text)
        self.assertNotIn("general knowledge", res.text)
        mock_stream.assert_not_called()

    def test_not_in_material_on_retrieved_excerpts_is_labelled_fallback(self):
        """Excerpts retrieved but judged unrelated -> general answer must be bannered, not shown as material."""
        from fastapi.testclient import TestClient
        import app
        client = TestClient(app.app)
        chunk = {"id": "k1", "doc_name": "x.pdf", "content": "Some study material paragraph about leases and lessors.",
                 "score": 0.9, "rerank_score": 0.9}
        with patch.dict(os.environ, {"STRICT_GROUNDING_LEVELS": "none"}), \
             patch("app._retrieve_and_rerank_context", new_callable=AsyncMock,
                   return_value=([chunk], [chunk], True, False, {})), \
             patch("app.ai._retrieve_pyq_exemplars", new_callable=AsyncMock, return_value=[]), \
             patch("app.ai.get_response", new_callable=AsyncMock) as mock_ai, \
             patch("app.db.log_chat_interaction"):
            mock_ai.return_value = {"reply": "A general answer.", "source": "fallback", "top_score": 0.9, "model_used": "m"}
            res = client.post("/api/chat", data={"message": "What is a sale and leaseback transaction?",
                                                 "course": "CA", "level": "Inter"})
        data = res.json()
        self.assertEqual(data["source_mode"], "fallback")
        self.assertTrue(data["reply"].startswith("> **Note:**"))


class TestContextOrderingAndCaching(unittest.TestCase):
    def test_merged_context_is_relevance_ordered(self):
        chunks = [
            {"doc_name": "a.pdf", "page_start": 1, "page_end": 1, "content": "Alpha paragraph text for the test case.", "rerank_score": 0.2},
            {"doc_name": "z.pdf", "page_start": 9, "page_end": 9, "content": "Zulu paragraph text for the test case.", "rerank_score": 0.95},
            {"doc_name": "m.pdf", "page_start": 4, "page_end": 4, "content": "Mike paragraph text for the test case.", "rerank_score": 0.6},
        ]
        out = sanitize_and_merge_chunks(chunks)
        self.assertEqual([c["doc_name"] for c in out], ["z.pdf", "m.pdf", "a.pdf"])

    def test_concurrent_identical_query_embeddings_share_one_call(self):
        import cloud_vector_store as cvs
        store = cvs.CloudVectorStore(gemini_api_key="k" * 20, pinecone_api_key="p", index_host="https://h")
        calls = {"n": 0}

        async def fake_uncached(text, task_type="RETRIEVAL_QUERY"):
            calls["n"] += 1
            await asyncio.sleep(0.05)
            return [0.1, 0.2]

        async def run():
            cvs._QUERY_EMBED_CACHE.clear()
            with patch.object(store, "_get_embedding_uncached", side_effect=fake_uncached):
                a, b = await asyncio.gather(store.get_embedding("same question"), store.get_embedding("same question"))
                c = await store.get_embedding("same question")
                d = await store.get_embedding("doc text", task_type="RETRIEVAL_DOCUMENT")
            return a, b, c, d

        a, b, c, d = asyncio.run(run())
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertEqual(calls["n"], 2)  # 1 shared query call + 1 uncached document call


class TestConfigAndAdmin(unittest.TestCase):
    def test_env_file_does_not_override_real_environment(self):
        import env_loader
        tmp = tempfile.mkdtemp()
        p = os.path.join(tmp, ".env")
        with open(p, "w", encoding="utf-8") as f:
            f.write("ZZ_TEST_KEY=from_file\nZZ_TEST_NEW=new_value\n# comment\n")
        with patch.dict(os.environ, {"ZZ_TEST_KEY": "from_env"}):
            env_loader.load_env_file(p)
            self.assertEqual(os.environ["ZZ_TEST_KEY"], "from_env")
            self.assertEqual(os.environ["ZZ_TEST_NEW"], "new_value")
        os.environ.pop("ZZ_TEST_NEW", None)

    def test_admin_disabled_on_render_with_default_password(self):
        import app
        with patch.object(app, "ADMIN_DISABLED", True):
            from fastapi.testclient import TestClient
            res = TestClient(app.app).get("/api/admin/materials", headers={"X-Admin-Key": "admin123"})
        self.assertEqual(res.status_code, 503)


if __name__ == "__main__":
    unittest.main()
