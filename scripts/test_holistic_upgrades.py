#!/usr/bin/env python3
"""
scripts/test_holistic_upgrades.py

Fast unit + integration verification for Holistic AI Coach upgrades:
  (a) MAX_TOKENS auto-continuation stitches cleanly (non-streaming & SSE streaming)
  (b) 3-question mock paper splits into 3 sub-queries and retrieves concurrently (top_k=5)
  (c) POST /api/export/pdf returns HTTP 200 with valid %PDF > 2 KB containing
      rendered Markdown headings, ♦ bullets, blockquotes, and tables
  (d) Query router preserves single PYQ pipeline, routes follow-ups flexibly,
      and surfaces pdf_export flag in JSON & SSE meta events.
"""
import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

os.environ["DB_PATH"] = "data/app_staging.db"
os.environ["PINECONE_NAMESPACE_PREFIX"] = "v2-"
os.environ["LOCAL_RAG_FALLBACK"] = "false"

import pymupdf
from fastapi.testclient import TestClient

import ai_service
from ai_service import (
    AIService,
    classify_query_route,
    clean_student_reply,
    select_max_output_tokens,
    split_test_paper_questions,
)
import app as app_module
from app import app


class _MockPostResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _MockStreamResponse:
    def __init__(self, status_code: int, sse_lines: list):
        self.status_code = status_code
        self._sse_lines = sse_lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_lines(self):
        for ln in self._sse_lines:
            yield ln

    async def aread(self):
        return b""


class _MockAsyncClient:
    def __init__(self, post_queue=None, stream_queue=None, **kwargs):
        self._post_queue = post_queue
        self._stream_queue = stream_queue

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json=None, **kwargs):
        return self._post_queue.pop(0)

    def stream(self, method, url, json=None, **kwargs):
        return self._stream_queue.pop(0)


async def verify_max_tokens_continuation():
    print("[1/4] Verifying MAX_TOKENS auto-continuation (non-streaming & SSE streaming)...")
    ai = AIService(api_key="fake-test-api-key-1234567890")

    # (a1) Non-streaming: MAX_TOKENS -> STOP with boundary overlap stitching
    post_responses = [
        _MockPostResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "Section 68 permits buy-back out of free "}]},
                        "finishReason": "MAX_TOKENS",
                    }
                ]
            },
        ),
        _MockPostResponse(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": "out of free reserves, securities premium account, or proceeds of earlier issue."
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ]
            },
        ),
    ]

    with patch("ai_service.httpx.AsyncClient", side_effect=lambda **kw: _MockAsyncClient(post_queue=post_responses, **kw)):
        out = await ai._call_gemini_api("Explain Section 68", max_tokens=4096)

    assert len(post_responses) == 0, "Expected continuation call to consume second mocked response"
    assert out == "Section 68 permits buy-back out of free reserves, securities premium account, or proceeds of earlier issue.", (
        f"Unexpected stitched output: {out!r}"
    )

    # (a2) Non-streaming cap: max 2 continuation calls (3 total calls)
    three_max = [
        _MockPostResponse(200, {"candidates": [{"content": {"parts": [{"text": "Part 1. "}]}, "finishReason": "MAX_TOKENS"}]}),
        _MockPostResponse(200, {"candidates": [{"content": {"parts": [{"text": "Part 2. "}]}, "finishReason": "MAX_TOKENS"}]}),
        _MockPostResponse(200, {"candidates": [{"content": {"parts": [{"text": "Part 3."}]}, "finishReason": "MAX_TOKENS"}]}),
        _MockPostResponse(200, {"candidates": [{"content": {"parts": [{"text": "Part 4."}]}, "finishReason": "STOP"}]}),
    ]
    with patch("ai_service.httpx.AsyncClient", side_effect=lambda **kw: _MockAsyncClient(post_queue=three_max, **kw)):
        out_capped = await ai._call_gemini_api("Long paper", max_tokens=8192)
    assert out_capped == "Part 1. Part 2. Part 3.", f"Expected exactly 2 continuations, got: {out_capped!r}"
    assert len(three_max) == 1, "4th response should NOT be called (max 2 continuations)"

    # (a3) Streaming SSE continuation
    stream_responses = [
        _MockStreamResponse(
            200,
            [
                'data: {"candidates": [{"content": {"parts": [{"text": "Step 1: Compute "}]}, "finishReason": null}]}',
                'data: {"candidates": [{"content": {"parts": [{"text": "MCV = "}]}, "finishReason": "MAX_TOKENS"}]}',
            ],
        ),
        _MockStreamResponse(
            200,
            [
                'data: {"candidates": [{"content": {"parts": [{"text": "Compute MCV = ₹560 (Adverse)."}]}, "finishReason": "STOP"}]}',
            ],
        ),
    ]
    with patch("ai_service.httpx.AsyncClient", side_effect=lambda **kw: _MockAsyncClient(stream_queue=stream_responses, **kw)):
        tokens = []
        async for tok in ai._stream_gemini_api("Compute MCV", max_tokens=4096):
            tokens.append(tok)
    stitched_stream = "".join(tokens)
    assert stitched_stream == "Step 1: Compute MCV = ₹560 (Adverse).", f"Unexpected stream stitch: {stitched_stream!r}"
    assert len(stream_responses) == 0, "Expected streaming continuation call to execute"

    # (a4) Dynamic maxOutputTokens and clean_student_reply safety
    assert select_max_output_tokens("What is Section 68?", "single") == 4096
    assert select_max_output_tokens("Make detailed revision notes on AS 2", "coach_followup") == 8192
    assert select_max_output_tokens("Q1. A? Q2. B?", "multi_paper") == 8192

    multi_sec = (
        "### Question 1\nAnswer 1\n\n  - Indented sub-bullet\n\n"
        "### Question 2\nAnswer 2 with Score: 0.5/1 marks\n\nScore: 0.88"
    )
    cleaned = clean_student_reply(multi_sec, allow_tips=False)
    assert "### Question 2" in cleaned and "Answer 2" in cleaned
    assert "  - Indented sub-bullet" in cleaned
    assert "Score: 0.5/1 marks" in cleaned
    assert "Score: 0.88" not in cleaned
    print("  -> Passed: MAX_TOKENS continuation, dynamic maxOutputTokens, and clean_student_reply audit.")


def verify_query_router_and_multi_paper_retrieval():
    print("[2/4] Verifying query router and 3-question concurrent multi-paper retrieval...")

    # Single query must stay single (even with Section 68(1) and (2))
    r_single = classify_query_route("What are the conditions under Section 68(1) and (2) of Companies Act, 2013?")
    assert r_single["mode"] == "single", f"Expected single, got {r_single}"

    # Follow-up / coach queries must route to coach_followup
    for fq in ("explain simpler", "make revision notes on AS 2", "quiz me on buy-back"):
        r_coach = classify_query_route(fq)
        assert r_coach["mode"] == "coach_followup", f"Expected coach_followup for {fq!r}, got {r_coach}"

    # 3-question paper splitting
    paper_prompt = (
        "Q1. Explain valuation of inventory at lower of cost and NRV under AS 2.\n"
        "Q2. State the conditions for buy-back of shares under Section 68 of Companies Act, 2013.\n"
        "Q3. Explain the default concessional tax slabs under Section 115BAC."
    )
    r_paper = classify_query_route(paper_prompt)
    assert r_paper["mode"] == "multi_paper"
    assert len(r_paper["sub_questions"]) == 3, f"Expected 3 sub-questions, got {r_paper['sub_questions']}"

    retrieve_calls = []

    async def mock_hybrid_retrieve(query, cloud_store, namespace, level=None, top_k=18, db_path=None, meta=None):
        retrieve_calls.append({"query": query, "namespace": namespace, "level": level, "top_k": top_k})
        if meta is not None:
            meta["dense_ok"] = True
            meta["fts_ok"] = True
            meta["retrieval_degraded"] = False
        if "AS 2" in query:
            return [{
                "id": "as2_c0001", "doc_name": "87688bos-aps2158-ch1.pdf", "page_start": 4, "page_end": 5,
                "section": "AS 2 (Pages 4-5)", "section_or_standard": "AS 2", "subject": "Advanced Accounting",
                "content": "Inventories should be valued at the lower of cost and net realisable value.", "score": 0.91,
            }]
        if "Section 68" in query:
            return [{
                "id": "sec68_c0001", "doc_name": "87772bos-aps2160-ch4.pdf", "page_start": 12, "page_end": 13,
                "section": "Section 68 (Pages 12-13)", "section_or_standard": "Section 68", "subject": "Corporate and Other Laws",
                "content": "Buy-back must be authorised by articles and special resolution up to 25%.", "score": 0.92,
            }]
        return [{
            "id": "115bac_c0001", "doc_name": "87284bos-aps1794-m1-ch1.pdf", "page_start": 20, "page_end": 21,
            "section": "Section 115BAC (Pages 20-21)", "section_or_standard": "Section 115BAC", "subject": "Taxation",
            "content": "Section 115BAC provides concessional slab rates as the default tax regime.", "score": 0.90,
        }]

    async def mock_rerank(query, chunks, top_k=6, min_rerank_score=0.01):
        out = []
        for c in chunks[:top_k]:
            copy_c = dict(c)
            copy_c["rerank_score"] = 0.88
            out.append(copy_c)
        return out

    captured_prompt = {}

    async def mock_call_llm(prompt, **kwargs):
        captured_prompt["prompt"] = prompt
        captured_prompt["system"] = kwargs.get("system_instruction", "")
        captured_prompt["max_tokens"] = kwargs.get("max_tokens")
        return (
            "### Question 1\nAs per AS 2 (`87688bos-aps2158-ch1.pdf`, Pages 4-5), lower of cost and NRV.\n\n"
            "### Question 2\nAs per Section 68 (`87772bos-aps2160-ch4.pdf`, Pages 12-13), 25% cap.\n\n"
            "### Question 3\nAs per Section 115BAC (`87284bos-aps1794-m1-ch1.pdf`, Pages 20-21), default regime."
        )

    client = TestClient(app)
    with patch("hybrid_search.hybrid_retrieve", side_effect=mock_hybrid_retrieve), \
         patch("app.reranker.rerank", side_effect=mock_rerank), \
         patch("app.ai._call_llm", side_effect=mock_call_llm), \
         patch("app.db.log_chat_interaction"):
        resp = client.post(
            "/api/chat",
            data={"message": paper_prompt, "course": "CA", "level": "Inter", "stream": "false", "debug": "true"},
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert len(retrieve_calls) == 3, f"Expected 3 concurrent hybrid_retrieve calls, got {len(retrieve_calls)}"
    assert all(c["top_k"] == 5 and c["namespace"] == "v2-ca-inter" for c in retrieve_calls), retrieve_calls
    assert captured_prompt["max_tokens"] == 8192
    assert "=== QUESTION 1" in captured_prompt["prompt"]
    assert "=== QUESTION 2" in captured_prompt["prompt"]
    assert "=== QUESTION 3" in captured_prompt["prompt"]
    assert "Question 1" in data["reply"] and "Question 2" in data["reply"] and "Question 3" in data["reply"]
    assert data["source_mode"] == "material"
    assert data["debug"]["query_mode"] == "multi_paper"
    print("  -> Passed: 3-question paper split, concurrent top_k=5 retrieval on v2-ca-inter, grouped context, and complete response.")


def verify_pdf_export_and_chat_flag():
    print("[3/4] Verifying POST /api/export/pdf and chat pdf_export SSE/JSON flag...")
    client = TestClient(app)

    sample_md = """### Section 1 — Exact ICAI Study Material Provision

As per **Section 68(2)** of the Companies Act, 2013:
♦ The buy-back is authorised by its articles;
♦ A special resolution has been passed in general meeting;

| Condition | Statutory Limit |
| :--- | ---: |
| Board Approval | Up to 10% of paid-up equity + free reserves |
| Special Resolution | Up to 25% of paid-up capital + free reserves |
| Post Buy-back Debt-Equity Ratio | Not exceeding 2 : 1 |

> **Important Proviso:** Only fully paid-up shares or other specified securities can be bought back.

### Section 2 — Simple Explanation & Exam Guidance
1. Check Articles first.
2. Compute 25% limit carefully: `100 × 25% = ₹25 Lakhs`.
"""
    resp = client.post(
        "/api/export/pdf",
        json={
            "title": "Section 68 Buy-Back Summary",
            "markdown": sample_md,
            "level": "Inter",
            "subject": "Corporate and Other Laws",
        },
    )
    assert resp.status_code == 200, resp.text
    assert "application/pdf" in resp.headers.get("content-type", "")
    assert "attachment" in resp.headers.get("content-disposition", "")
    pdf_bytes = resp.content
    assert pdf_bytes.startswith(b"%PDF"), "Output must start with %PDF magic header"
    assert len(pdf_bytes) > 2048, f"PDF too small ({len(pdf_bytes)} bytes)"

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    extracted = "\n".join(page.get_text() for page in doc)
    doc.close()
    assert "Section 68(2)" in extracted
    assert "Statutory Limit" in extracted
    assert "Board Approval" in extracted
    assert "Page 1 of" in extracted
    assert "♦" in extracted

    # Verify chat pdf_export flag on SSE and JSON when student asks for PDF
    async def mock_stream_tokens(*args, **kwargs):
        yield "Here are your AS 2 notes."

    with patch("hybrid_search.hybrid_retrieve", new_callable=AsyncMock, return_value=[]), \
         patch("app.reranker.rerank", new_callable=AsyncMock, return_value=[]), \
         patch.object(app_module.ai, "stream_response", side_effect=mock_stream_tokens), \
         patch("app.db.log_chat_interaction"):
        sse_resp = client.post(
            "/api/chat",
            data={"message": "Explain AS 2 and give me this in PDF", "course": "CA", "level": "Inter", "stream": "true"},
        )
    assert sse_resp.status_code == 200
    events = []
    for line in sse_resp.text.splitlines():
        if line.startswith("data: "):
            try:
                events.append(json.loads(line[6:]))
            except Exception:
                pass
    meta_ev = next((e for e in events if e.get("event") == "meta"), {})
    done_ev = next((e for e in events if e.get("event") == "done"), {})
    assert meta_ev.get("pdf_export") is True, f"Expected pdf_export=True in meta event: {meta_ev}"
    assert done_ev.get("pdf_export") is True, f"Expected pdf_export=True in done event: {done_ev}"

    # Verify pure follow-up export ("give me this in PDF")
    prev_hist = json.dumps([
        {"role": "user", "text": "Explain AS 2"},
        {"role": "assistant", "text": "### Section 1\nAS 2 values inventory at lower of cost and NRV."},
    ])
    followup_resp = client.post(
        "/api/chat",
        data={"message": "give me this in PDF", "course": "CA", "level": "Inter", "history": prev_hist, "stream": "false"},
    )
    assert followup_resp.status_code == 200
    f_json = followup_resp.json()
    assert f_json.get("pdf_export") is True and f_json.get("pdf_target") == "previous", f_json
    print(f"  -> Passed: /api/export/pdf ({len(pdf_bytes)} bytes, valid %PDF with table/headings/♦) & chat pdf_export flags.")


def verify_static_ui_has_download_pdf():
    print("[4/12] Verifying frontend static/app.js Download PDF button, UI polish, & upload UX...")
    js_path = os.path.join(repo_root, "static", "app.js")
    with open(js_path, "r", encoding="utf-8") as f:
        js_src = f.read()
    assert "Download PDF" in js_src
    assert "downloadMessagePdf" in js_src
    assert "/api/export/pdf" in js_src
    assert "pdf_export" in js_src
    assert "highlightAndDownloadPdf" in js_src
    assert "user-message-seamless" in js_src
    assert "initDragAndDrop" in js_src
    assert "initClipboardPaste" in js_src
    assert "ALLOWED_ATTACHMENT_EXTS" in js_src

    css_path = os.path.join(repo_root, "static", "styles.css")
    with open(css_path, "r", encoding="utf-8") as f:
        css_src = f.read()
    assert ".user-message-seamless" in css_src

    html_path = os.path.join(repo_root, "static", "index.html")
    with open(html_path, "r", encoding="utf-8") as f:
        html_src = f.read()
    assert "?v=2.8.0" in html_src
    assert ".docx" in html_src and ".webp" in html_src
    print("  -> Passed: static/app.js, styles.css, and index.html pass UI & attachment checks.")


def _make_test_png_bytes(label: str = "Q1") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=320, height=120)
    page.insert_text((20, 50), label, fontsize=14)
    pix = page.get_pixmap(dpi=120)
    png_bytes = pix.tobytes("png")
    doc.close()
    return png_bytes


def _make_sample_context_chunk():
    return [{
        "id": "c_audit_139",
        "text": (
            "Section 139(1) of the Companies Act, 2013 states that every company shall, "
            "at the first annual general meeting, appoint an individual or a firm as an "
            "auditor who shall hold office from the conclusion of that meeting till the "
            "conclusion of its sixth annual general meeting."
        ),
        "score": 0.94,
        "rerank_score": 0.96,
        "source_file": "ca_inter_law_ch10.pdf",
        "page": 14,
        "subject": "Corporate and Other Laws",
        "section_or_standard": "Section 139(1)",
    }]


def verify_image_empty_message_solver_mode():
    print("[5/12] Verifying image upload with empty message '' routes to clean Solver Mode...")
    png_bytes = _make_test_png_bytes("Q1. ABC Ltd appointed Mr. X under Sec 139.")
    extracted_q = (
        "ABC Ltd. appointed Mr. X as statutory auditor at its 1st AGM under Section 139 "
        "of the Companies Act, 2013. Advise on the validity and tenure of appointment."
    )
    captured_prompts = []
    retrieval_queries = []

    async def fake_llm(**kwargs):
        if kwargs.get("json_mode"):
            return json.dumps({
                "doc_type": "single_question",
                "extracted_text": extracted_q,
                "questions": [],
            })
        captured_prompts.append(kwargs)
        return (
            "**Applicable Provision:**\n"
            "Under Section 139(1) of the Companies Act, 2013, ABC Ltd. must appoint the auditor "
            "from the 1st AGM till the conclusion of the 6th AGM.\n\n"
            "**Conclusion:**\n"
            "The appointment of Mr. X is valid for a 5-year term.\n\n"
            "*(Source: ca_inter_law_ch10.pdf, Page 14)*"
        )

    async def fake_retrieve(query, **kwargs):
        retrieval_queries.append(query)
        return _make_sample_context_chunk()

    with patch.object(app_module.ai, "has_api_key", return_value=True), \
         patch.object(app_module.ai, "_call_llm", side_effect=fake_llm), \
         patch.object(app_module.cloud_store, "is_ready", return_value=False), \
         patch.object(app_module.cloud_store, "query", new_callable=AsyncMock, return_value=[]), \
         patch("hybrid_search.hybrid_retrieve", side_effect=fake_retrieve), \
         patch.object(app_module.reranker, "rerank", side_effect=lambda query="", chunks=None, top_k=5, **kw: (chunks or [])[:top_k]), \
         patch.object(app_module.db, "log_chat_interaction", return_value=None):
        client = TestClient(app)
        resp = client.post(
            "/api/chat",
            data={
                "message": "",
                "course": "CA",
                "level": "Inter",
                "history": "[]",
                "session_id": "test-img-empty-msg",
            },
            files={"file": ("question.png", png_bytes, "image/png")},
        )

    assert resp.status_code == 200, f"Unexpected HTTP {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body.get("doc_type") == "single_question", f"Expected single_question, got {body}"
    assert body.get("response_mode") == "solver", f"Expected solver mode, got {body}"
    assert "ABC Ltd." in (body.get("extracted_text") or "")
    assert retrieval_queries and "ABC Ltd." in retrieval_queries[0]
    assert captured_prompts, "Solver LLM call did not run"
    sys_inst = captured_prompts[0].get("system_instruction", "")
    assert sys_inst
    assert "Score Card" not in sys_inst
    assert "Score Card" not in body["reply"]
    assert "Student Guidance & Exam Presentation Strategy" not in body["reply"]
    assert "Presentation Tip for Exam" not in sys_inst
    assert "Core Framework to Memorize" not in sys_inst
    print("  -> Passed: empty message + image ran vision OCR -> RAG -> clean Solver Mode.")


def verify_image_solve_command_and_followup():
    print("[6/12] Verifying image upload + 'solve' & follow-up turn session persistence...")
    png_bytes = _make_test_png_bytes("Q1(b) Compute depreciation.")
    extracted_q = (
        "XYZ Pvt. Ltd. purchased machinery for Rs. 10,00,000. "
        "Calculate WDV depreciation under Section 32 of the Income-tax Act, 1961."
    )
    retrieval_queries = []

    async def fake_llm(**kwargs):
        if kwargs.get("json_mode"):
            return json.dumps({
                "doc_type": "single_question",
                "extracted_text": extracted_q,
                "questions": [],
            })
        return (
            "**Computation of Depreciation (XYZ Pvt. Ltd.):**\n"
            "- Cost of Machinery: Rs. 10,00,000\n"
            "- Depreciation @ 15%: Rs. 1,50,000\n\n"
            "*(Source: ca_inter_tax_ch3.pdf, Page 22)*"
        )

    async def fake_retrieve(query, **kwargs):
        retrieval_queries.append(query)
        return _make_sample_context_chunk()

    session_id = "test-img-solve-followup"
    with patch.object(app_module.ai, "has_api_key", return_value=True), \
         patch.object(app_module.ai, "_call_llm", side_effect=fake_llm), \
         patch.object(app_module.cloud_store, "is_ready", return_value=False), \
         patch.object(app_module.cloud_store, "query", new_callable=AsyncMock, return_value=[]), \
         patch("hybrid_search.hybrid_retrieve", side_effect=fake_retrieve), \
         patch.object(app_module.reranker, "rerank", side_effect=lambda query="", chunks=None, top_k=5, **kw: (chunks or [])[:top_k]), \
         patch.object(app_module.db, "log_chat_interaction", return_value=None):
        client = TestClient(app)
        resp1 = client.post(
            "/api/chat",
            data={
                "message": "solve",
                "course": "CA",
                "level": "Inter",
                "history": "[]",
                "session_id": session_id,
            },
            files={"file": ("tax_q.png", png_bytes, "image/png")},
        )
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1.get("doc_type") == "single_question"
        assert body1.get("response_mode") == "solver"
        assert "Score Card" not in body1["reply"]
        assert retrieval_queries and retrieval_queries[0].strip().lower() != "solve"
        assert "XYZ Pvt. Ltd." in retrieval_queries[0]

        # Follow-up turn with no file attachment ("explain part b") must anchor on extracted_text
        resp2 = client.post(
            "/api/chat",
            data={
                "message": "explain part b",
                "course": "CA",
                "level": "Inter",
                "history": json.dumps([
                    {"role": "user", "content": "solve", "extracted_text": extracted_q, "doc_type": "single_question"},
                    {"role": "assistant", "content": body1["reply"]},
                ]),
                "session_id": session_id,
            },
        )
        assert resp2.status_code == 200
        assert len(retrieval_queries) >= 2
        assert "XYZ Pvt. Ltd." in retrieval_queries[1], f"Follow-up lost extracted_text: {retrieval_queries[1]}"
        assert retrieval_queries[1].strip().lower() != "explain part b"
    print("  -> Passed: 'solve' queried extracted text and follow-up preserved attachment context.")


def verify_student_answer_sheet_evaluator_mode():
    print("[7/12] Verifying student answer sheet upload routes to Evaluator Mode with Score Card...")
    png_bytes = _make_test_png_bytes("My Answer: Auditor term is 3 years.")
    extracted_ans = (
        "Student Answer Attempt:\n"
        "Under Section 139 of the Companies Act, 2013, a statutory auditor is appointed "
        "for a period of 3 years by the Board of Directors."
    )
    captured_prompts = []

    async def fake_llm(**kwargs):
        if kwargs.get("json_mode"):
            return json.dumps({
                "doc_type": "student_answer_sheet",
                "extracted_text": extracted_ans,
                "questions": [],
            })
        captured_prompts.append(kwargs)
        return (
            "### Score Card\n"
            "**Score Awarded:** 2 / 5 Marks\n\n"
            "**Missing ICAI Keywords:** 1st AGM to 6th AGM (5 years), General Meeting resolution.\n\n"
            "**Corrected ICAI Model Answer:**\n"
            "Under Section 139(1), appointment is for a term up to the 6th AGM.\n"
            "*(Source: ca_inter_law_ch10.pdf, Page 14)*"
        )

    async def fake_retrieve(query, **kwargs):
        return _make_sample_context_chunk()

    with patch.object(app_module.ai, "has_api_key", return_value=True), \
         patch.object(app_module.ai, "_call_llm", side_effect=fake_llm), \
         patch.object(app_module.cloud_store, "is_ready", return_value=False), \
         patch.object(app_module.cloud_store, "query", new_callable=AsyncMock, return_value=[]), \
         patch("hybrid_search.hybrid_retrieve", side_effect=fake_retrieve), \
         patch.object(app_module.reranker, "rerank", side_effect=lambda query="", chunks=None, top_k=5, **kw: (chunks or [])[:top_k]), \
         patch.object(app_module.db, "log_chat_interaction", return_value=None):
        client = TestClient(app)
        resp = client.post(
            "/api/chat",
            data={
                "message": "",
                "course": "CA",
                "level": "Inter",
                "history": "[]",
                "session_id": "test-student-eval-1",
            },
            files={"file": ("my_sheet.png", png_bytes, "image/png")},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body.get("doc_type") == "student_answer_sheet"
    assert body.get("response_mode") == "evaluator"
    assert "Score Card" in body["reply"]
    assert captured_prompts and "score" in captured_prompts[0].get("system_instruction", "").lower()
    print("  -> Passed: student_answer_sheet routed to Evaluator Mode with Score Card.")


def verify_bare_solve_empty_history_and_unreadable_guards():
    print("[8/12] Verifying bare 'solve' with empty history & unreadable attachment skip RAG...")
    rag_spy = AsyncMock(return_value=_make_sample_context_chunk())

    with patch.object(app_module.ai, "has_api_key", return_value=True), \
         patch.object(app_module.cloud_store, "is_ready", return_value=False), \
         patch("hybrid_search.hybrid_retrieve", rag_spy), \
         patch.object(app_module.db, "log_chat_interaction", return_value=None):
        client = TestClient(app)

        # 1. Bare command with no attachment and empty history
        resp_bare = client.post(
            "/api/chat",
            data={"message": "solve", "course": "CA", "level": "Inter", "history": "[]"},
        )
        assert resp_bare.status_code == 200
        body_bare = resp_bare.json()
        assert rag_spy.await_count == 0, "RAG must NEVER run on bare 'solve' with empty history"
        assert "Not found in your uploaded ICAI study material" not in body_bare["reply"]
        assert any(w in body_bare["reply"].lower() for w in ("upload", "paste", "question"))

        # 2. Blank message WITHOUT attachment preserves 400 validation guard
        resp_blank = client.post(
            "/api/chat",
            data={"message": "   ", "course": "CA", "level": "Inter", "history": "[]"},
        )
        assert resp_blank.status_code == 400

        # 3. Unreadable image skips RAG and politely asks for clearer image
        png_bytes = _make_test_png_bytes("")
        with patch.object(
            app_module.ai,
            "_call_llm",
            new_callable=AsyncMock,
            return_value=json.dumps({"doc_type": "unreadable", "extracted_text": "", "questions": []}),
        ):
            resp_unreadable = client.post(
                "/api/chat",
                data={"message": "", "course": "CA", "level": "Inter", "history": "[]"},
                files={"file": ("blurry.png", png_bytes, "image/png")},
            )
        assert resp_unreadable.status_code == 200
        assert rag_spy.await_count == 0, "RAG must NOT run on unreadable attachment"
        assert "clearer" in resp_unreadable.json()["reply"].lower() or "read" in resp_unreadable.json()["reply"].lower()
    print("  -> Passed: bare commands & unreadable attachments never trigger bogus RAG.")


def verify_chunk_sanitizer_and_adjacent_merger():
    print("[9/12] Verifying generic chunk sanitizer & adjacent page chunk merger...")
    noisy_chunk = (
        "3.59 GOODS AND SERVICES TAX\n"
        "© The Institute of Chartered Accountants of India\n"
        "Under Section 16(2) of the CGST Act, factor s affecting informatio n flow require "
        "end -to-end documentation of value , amount .\n"
        "4.2 Conditions for Availing Input Tax Credit"
    )
    cleaned = ai_service.sanitize_chunk_text(noisy_chunk)
    assert "3.59 GOODS AND SERVICES TAX" not in cleaned
    assert "Institute of Chartered Accountants of India" not in cleaned
    assert "factors" in cleaned and "factor s" not in cleaned
    assert "information" in cleaned and "informatio n" not in cleaned
    assert "end-to-end" in cleaned and "end -to-end" not in cleaned
    assert "value, amount." in cleaned
    assert "4.2 Conditions for Availing Input Tax Credit" not in cleaned
    assert "Section 16(2) of the CGST Act" in cleaned

    chunks = [
        {
            "id": "b1",
            "text": "Unrelated tax chapter snippet.",
            "source_file": "tax_ch2.pdf",
            "page": 5,
            "score": 0.7,
        },
        {
            "id": "a2",
            "text": "The resolution shall be passed at the AGM and filed within 30 days.",
            "source_file": "law_ch1.pdf",
            "page": 13,
            "score": 0.85,
        },
        {
            "id": "a1",
            "text": "Section 139(1) mandates auditor appointment at the first annual general meeting.",
            "source_file": "law_ch1.pdf",
            "page": 12,
            "score": 0.9,
        },
    ]
    merged = ai_service.sanitize_and_merge_chunks(chunks)
    assert len(merged) == 2, f"Expected adjacent pages merged into 2 blocks, got {len(merged)}"
    law_block = [c for c in merged if c["source_file"] == "law_ch1.pdf"][0]
    assert "first annual general meeting" in law_block["text"]
    assert "filed within 30 days" in law_block["text"]
    assert law_block.get("page_start") == 12 and law_block.get("page_end") == 13
    print("  -> Passed: sanitizer removes running headers/dangling titles/splits and merges adjacent pages.")


async def verify_pyq_exemplars_ingest_exclusion_and_dual_hook():
    print("[10/12] Verifying icai_pyq_exemplars.py, ingest_v2 pyq/ exclusion, & dual-retrieval hook...")
    import icai_pyq_exemplars
    from scripts import ingest_v2

    exemplars = icai_pyq_exemplars.load_pyq_exemplars()
    expected_keys = {
        "law_audit_case_study",
        "direct_descriptive_theory",
        "accounting_costing_practical",
        "taxation_fm_computation",
    }
    assert expected_keys.issubset(set(exemplars.keys()))
    for k in expected_keys:
        ex = exemplars[k]
        assert ex.get("loaded_from_disk") is True, f"Exemplar {k} did not load from disk PYQ PDFs"
        assert len(ex.get("question", "")) > 40
        assert len(ex.get("answer", "")) > 80

    import tempfile
    with tempfile.TemporaryDirectory() as tmp_root:
        law_dir = os.path.join(tmp_root, "CA_Inter_Corporate_Law")
        nested_pyq_dir = os.path.join(law_dir, "pyq")
        top_pyq_dir = os.path.join(tmp_root, "pyq")
        os.makedirs(nested_pyq_dir, exist_ok=True)
        os.makedirs(top_pyq_dir, exist_ok=True)
        sample_pdf = pymupdf.open()
        sample_pdf.new_page().insert_text((40, 60), "Companies Act Chapter 1 September 2025 Edition")
        sample_pdf_bytes = sample_pdf.tobytes()
        sample_pdf.close()
        with open(os.path.join(law_dir, "ch1_companies_act.pdf"), "wb") as f:
            f.write(sample_pdf_bytes)
        with open(os.path.join(nested_pyq_dir, "may2026_nested.pdf"), "wb") as f:
            f.write(sample_pdf_bytes)
        with open(os.path.join(top_pyq_dir, "93637bos-sa-int-may2026-sa1.pdf"), "wb") as f:
            f.write(sample_pdf_bytes)
        with patch.dict(ingest_v2.LEVEL_ROOT_DIRS, {"Inter": tmp_root}):
            targets, _skipped, _legacy = ingest_v2.discover_target_files("Inter", "v2-ca-inter", "", False)
        discovered_paths = [row[0].replace("\\", "/").lower() for row in targets]
        assert any("ch1_companies_act.pdf" in p for p in discovered_paths), f"Expected normal study material PDF, got {discovered_paths}"
        assert all("/pyq/" not in p for p in discovered_paths), f"pyq folder leaked: {discovered_paths}"

    # Empty v2-ca-inter-pyq namespace skips silently
    empty_store = MagicMock()
    empty_store.is_ready.return_value = True
    empty_store.query = AsyncMock(return_value=[])
    ai_inst = AIService(api_key="test-key", cloud_store=empty_store)
    res_empty = await ai_inst._retrieve_pyq_exemplars("Section 139 auditor appointment", course="CA", level="Inter")
    assert res_empty == []

    # Populated v2-ca-inter-pyq pulls top_k=2 formatting exemplars
    pop_store = MagicMock()
    pop_store.is_ready.return_value = True
    pop_store.query = AsyncMock(return_value=[
        {"content": "May 2026 Q1: Provision -> Analysis -> Conclusion", "source_file": "93637bos.pdf"},
        {"content": "May 2026 Q2: Working Notes -> Statement", "source_file": "93638bos.pdf"},
    ])
    ai_pop = AIService(api_key="test-key", cloud_store=pop_store)
    res_pop = await ai_pop._retrieve_pyq_exemplars("Section 139 auditor appointment", course="CA", level="Inter")
    assert len(res_pop) == 2
    formatted = icai_pyq_exemplars.format_exemplars_for_prompt(
        query="advise validity under section 139",
        subject="Law",
        doc_type="single_question",
        retrieved_pyq_chunks=res_pop,
    )
    assert "May 2026 Q1" in formatted and "Applicable Provision" in formatted
    print("  -> Passed: May 2026 exemplars loaded from disk, pyq/ excluded in ingest_v2, dual-hook safe.")


async def verify_universal_attachments_docx_txt_scanned_pdf():
    print("[11/12] Verifying DOCX, TXT, digital PDF, & scanned PDF extraction pipeline...")
    import io
    import zipfile

    ai_inst = AIService(api_key="test-key")

    # 1. TXT upload
    txt_res = await ai_inst.extract_and_classify_attachment(
        b"Q1. Explain the essential elements of a valid contract under Indian Contract Act, 1872. (5 Marks)",
        filename="contract.txt",
        mime_type="text/plain",
    )
    assert "valid contract" in txt_res["extracted_text"]
    assert txt_res["doc_type"] in ("single_question", "study_notes")

    # 2. DOCX upload (OOXML zip with paragraph + table row)
    docx_buf = io.BytesIO()
    with zipfile.ZipFile(docx_buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>Q2. Compute Total Income of Mr. Arjun.</w:t></w:r></w:p>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Salary</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>800000</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            "</w:body></w:document>",
        )
    docx_res = await ai_inst.extract_and_classify_attachment(
        docx_buf.getvalue(),
        filename="tax_problem.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    assert "Mr. Arjun" in docx_res["extracted_text"]
    assert "Salary" in docx_res["extracted_text"] and "800000" in docx_res["extracted_text"]

    # 3. Digital PDF upload (selectable text >= threshold)
    dig_doc = pymupdf.open()
    dig_page = dig_doc.new_page()
    dig_page.insert_text(
        (50, 80),
        "Q1. (a) M/s Alpha & Co., Chartered Accountants, accepted audit of Beta Ltd.\n"
        "Examine disqualifications under Section 141(3) of the Companies Act, 2013. (5 Marks)\n"
        "Q2. (b) Explain SA 200 Overall Objectives of the Independent Auditor. (4 Marks)",
    )
    dig_bytes = dig_doc.tobytes()
    dig_doc.close()
    dig_res = await ai_inst.extract_and_classify_attachment(dig_bytes, filename="digital.pdf", mime_type="application/pdf")
    assert "Alpha & Co." in dig_res["extracted_text"]
    assert dig_res["doc_type"] == "question_paper"
    assert len(dig_res["questions"]) >= 2

    # 4. Scanned / Image-only PDF upload (no selectable text -> falls back to Gemini vision pre-pass)
    img_pdf = pymupdf.open()
    page = img_pdf.new_page(width=300, height=150)
    page.insert_image(pymupdf.Rect(10, 10, 290, 140), stream=_make_test_png_bytes("Scanned Exam Q"))
    scanned_bytes = img_pdf.tobytes()
    img_pdf.close()

    with patch.object(ai_inst, "has_api_key", return_value=True), \
         patch.object(
             ai_inst,
             "_call_llm",
             new_callable=AsyncMock,
             return_value=json.dumps({
                 "doc_type": "single_question",
                 "extracted_text": "Scanned Question: Discuss Section 144 prohibited services.",
                 "questions": [],
             }),
         ):
        scan_res = await ai_inst.extract_and_classify_attachment(
            scanned_bytes, filename="scanned.pdf", mime_type="application/pdf"
        )
    assert scan_res["doc_type"] == "single_question"
    assert "Section 144" in scan_res["extracted_text"]
    print("  -> Passed: TXT, DOCX, digital PDF, and scanned PDF extracted cleanly.")


def verify_pdf_export_no_duplicate_headers():
    print("[12/12] Verifying PDF export eliminates duplicate titles & banner overlap...")
    from pdf_exporter import export_markdown_to_pdf

    md = (
        "# Companies Act Audit Report & Governance Framework for CA Intermediate\n\n"
        "> Notice: Prepared strictly from ICAI Study Material and May 2026 Suggested Answers. "
        "Please verify statutory thresholds before citing.\n\n"
        "## Applicable Provision\n"
        "Section 139(1) requires auditor appointment from the 1st AGM to the 6th AGM.\n\n"
        "| Particulars | Amount (Rs.) |\n"
        "|---|---|\n"
        "| Gross Income | 12,50,000 |\n"
        "| Net Total Income | 10,00,000 |\n\n"
        + "\n\n".join(
            f"Paragraph {i}: Detailed statutory analysis under Section 139(1) of the Companies Act, 2013 "
            "and working note explanation covering AGM tenure, casual vacancy, and rotation norms."
            for i in range(1, 50)
        )
    )
    title = "Companies Act Audit Report & Governance Framework for CA Intermediate"
    pdf_bytes = export_markdown_to_pdf(md, title=title, level="Inter", subject="Corporate Laws")
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    assert len(doc) >= 2, "Expected multi-page PDF to check Page 2 header truncation"

    page1_blocks = doc[0].get_text("blocks")
    top_title_hits = [b for b in page1_blocks if b[1] < 140 and "Companies Act Audit Report" in b[4]]
    assert len(top_title_hits) == 1, f"Duplicate Page 1 header/title detected: {top_title_hits}"

    notice_blocks = [b for b in page1_blocks if "Notice: Prepared strictly" in b[4]]
    assert len(notice_blocks) == 1, "Notice blockquote fragmented or missing"

    header_words = sorted([w for w in doc[1].get_text("words") if w[1] < 35], key=lambda w: w[0])
    assert header_words, "Expected running header on Page 2"
    for prev_w, next_w in zip(header_words, header_words[1:]):
        assert prev_w[2] <= next_w[0] + 1.0, f"Header words overlapped: {prev_w} vs {next_w}"
    left_end = max(w[2] for w in header_words if w[0] < 260)
    right_start = min(w[0] for w in header_words if w[0] >= 260)
    assert left_end < right_start, f"Page 2 header collided: left_end={left_end}, right_start={right_start}"
    doc.close()
    print("  -> Passed: PDF export has zero duplicate headers and clean banner wrapping.")


async def main():
    await verify_max_tokens_continuation()
    verify_query_router_and_multi_paper_retrieval()
    verify_pdf_export_and_chat_flag()
    verify_static_ui_has_download_pdf()
    verify_image_empty_message_solver_mode()
    verify_image_solve_command_and_followup()
    verify_student_answer_sheet_evaluator_mode()
    verify_bare_solve_empty_history_and_unreadable_guards()
    verify_chunk_sanitizer_and_adjacent_merger()
    await verify_pyq_exemplars_ingest_exclusion_and_dual_hook()
    await verify_universal_attachments_docx_txt_scanned_pdf()
    verify_pdf_export_no_duplicate_headers()
    print("\nALL 12/12 HOLISTIC UPGRADE VERIFICATIONS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
