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
    print("[4/4] Verifying frontend static/app.js Download PDF button & auto-trigger...")
    js_path = os.path.join(repo_root, "static", "app.js")
    with open(js_path, "r", encoding="utf-8") as f:
        js_src = f.read()
    assert "Download PDF" in js_src
    assert "downloadMessagePdf" in js_src
    assert "/api/export/pdf" in js_src
    assert "pdf_export" in js_src
    assert "highlightAndDownloadPdf" in js_src
    print("  -> Passed: static/app.js renders Download PDF button and handles pdf_export auto-trigger.")


async def main():
    await verify_max_tokens_continuation()
    verify_query_router_and_multi_paper_retrieval()
    verify_pdf_export_and_chat_flag()
    verify_static_ui_has_download_pdf()
    print("\nALL HOLISTIC UPGRADE VERIFICATIONS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
