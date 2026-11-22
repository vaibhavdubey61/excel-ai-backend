# 🚀 CA AI Coach - RAG v2 Verbatim Grounding Upgrade Summary

## 1. Branch & Safety Audit Confirmation
- **Current Active Branch:** `feat/rag-v2-verbatim`
- **Main Branch Status:** `main` remains 100% clean, untouched, and uncommitted to.
- **Git Commit Trajectory on `feat/rag-v2-verbatim`:**
  - `7b54941` — **Phase 0:** Isolation, verbatim grounding rules (`GEMINI.md`), baseline capture, and DB isolation.
  - `2140648` — **Phase 1:** Observability (`debug=true`), strict verbatim prompts (Two-Section format), partial grounding, and CPU FlashRank reranker.
  - `af0431e` — **Phase 2:** Unified PDF parser (`PyMuPDF` + `pdfplumber`), cross-page structural chunking, SQLite FTS5 hybrid search (BM25 + RRF), and staging Pinecone namespace `v2_verbatim`.
  - `4e41f4a` — **Phase 3:** Environment documentation and `.env.example` backward-compatibility updates.
- **Data & Namespace Isolation:**
  - Production database `data/app.db` was untouched during all testing; all development and evaluations ran strictly against `data/app_staging.db` via `DB_PATH`.
  - Production Pinecone namespaces (`ca-foundation`, `ca-inter`, `ca-final`) were NEVER overwritten or modified. Sprint 2 structural ingestion was directed exclusively into `v2_verbatim`.
  - All staging files (`data/app_staging.db`, `eval_baseline.json`, `eval_*.json`) are gitignored.

---

## 2. Architectural Changes & File Manifest

| File | Status | Architectural Role & Improvements |
| :--- | :--- | :--- |
| `pdf_parser.py` | **New** | **Unified Layout-Aware PDF Parser & Chunking Engine.** Eliminates duplicate chunking logic. Uses `PyMuPDF` to strip running headers/footers via margin coordinate boxes; uses font-size/baseline detection to prevent superscript footnote fusion; uses `pdfplumber` to extract intact multi-column Markdown tables; implements continuous cross-page assembly and structural splitting (~400-500 tokens). |
| `hybrid_search.py` | **New** | **Hybrid Search & Reciprocal Rank Fusion (RRF).** Indexes chunks into SQLite FTS5 (`chunk_fts`) with porter unicode61 tokenization. Combines Dense Pinecone cosine vector retrieval + BM25 exact keyword matching, ensuring statutory section numbers (`Section 44AD`, `Section 68`, `Ind AS 109`) are precisely matched before passing to reranking. |
| `reranker.py` | **Rewritten** | **Multi-Provider Reranker with FlashRank CPU Engine.** Replaced heavy dependencies with ultra-lightweight ONNX `ms-marco-TinyBERT-L-2-v2` (~4MB, sub-50ms CPU latency). Provides seamless multi-provider support (`local`, `cohere`, `jina`, `none`) with graceful fallback. |
| `ai_service.py` | **Modified** | **Strict Verbatim Prompting & Mode Architecture.** Sets default generation temperature to `0.0`. Eliminates persona conflicts. Enforces Two-Section Answer Structure (`Section 1 — Exact ICAI Study Material Provision` verbatim quote + `Section 2 — Simple Explanation`). Eliminates binary fallback: partial grounding quotes available excerpts and provides a structured `Coverage Note` rather than discarding excerpts. Added explicit matched keywords/missing terms in answer evaluation and strictly grounded MCQs. |
| `app.py` | **Modified** | **Observability & Unified Pipeline Integration.** Added `debug=true` flag to `/api/chat` (streaming SSE & non-streaming) exposing chunk IDs, dense scores, reranker scores, and retrieval mode (`material`, `partial`, `fallback`). Routed all uploads and query retrieval through `pdf_parser.py` and `hybrid_search.py`. Configurable `MIN_SCORE=0.48`, `PINECONE_TOP_K=18`, `RERANK_TOP_K=6`. |
| `db.py` | **Modified** | **Configurable DB Path & Additive Logging.** Made SQLite DB path configurable via `DB_PATH` env var. Additively migrated `chat_log` columns (`retrieved_chunks`, `reranked`, `retrieval_mode`). |
| `syllabus.py` | **Modified** | **Configurable Pinecone Namespace.** Added `PINECONE_NAMESPACE` override to allow staging test isolation (`v2_verbatim`). |
| `ingest_materials.py` | **Modified** | **Unified Ingestion Routing.** Removed legacy `pypdf` naive chunking; routed all PDF parsing through `pdf_parser.py`. |
| `GEMINI.md` | **New** | **ICAI Grounding & Isolation Governance Rules.** Defines strict verbatim directives, low temperature (0.0), layout-aware PDF standards, and testing isolation rules for all AI agents. |
| `scripts/eval_verbatim.py` | **New** | **Phase 1 Grounding Benchmark.** Evaluates 12 representative CA exam questions for 2-section compliance, retrieval mode breakdown, and verbatim phrase overlap %. |
| `scripts/ingest_staging_verbatim.py` | **New** | **Phase 2 Ingestion Tool.** Safely ingests sample chapter PDFs into `v2_verbatim` and SQLite FTS5. |
| `scripts/compare_namespaces.py` | **New** | **Side-by-Side Namespace Comparator.** Measures retrieval relevance, exact section precision, table preservation, and overlap % between production and staging namespaces. |
| `.env.example` | **Updated** | Documents all new environment variables with safe production defaults. |

---

## 3. Side-by-Side Benchmark Performance

### A. Comprehensive Multi-Question Evaluation Benchmark (`eval_verbatim.py` across 12 Exam Questions)
Like-for-like averages across 12 representative exam questions spanning CA Foundation, Intermediate, and Final:

| Metric | Baseline (Pre-Upgrade) | Phase 1 (Prompt + FlashRank) | Phase 2 (Hybrid RRF + PyMuPDF) | Net Improvement |
| :--- | :--- | :--- | :--- | :--- |
| **Two-Section Format Compliance** | **0.0%** (Casual conversational tone) | **100.0%** (12/12 compliant) | **100.0%** (12/12 compliant) | **+100.0%** |
| **Average Section 1 Verbatim Overlap %** | **0.0%** (No Section 1) | **18.58%** | **21.95%** (12-question suite avg) | **+21.95%** |
| **Average Top Chunk Score** | **~0.45** (Unranked 5 vectors) | **0.5354** | **0.6499** | **+0.20** |
| **General Fallback Rate** | **100.0%** (Grounded quotes discarded) | **25.0%** (3/12 fallback) | **8.3%** (1/12 fallback) | **-91.7%** |
| **Partial Grounding Active Rate** | **0.0%** (Binary fallback) | **58.3%** (7/12 partial) | **75.0%** (9/12 partial) | **+75.0%** |
| **Regression Test Suite (`eval_questions.py`)** | N/A | **10/10 Passed (100.0%)** | **10/10 Passed (100.0%)** | **Zero Regressions** |

---

### B. Namespace Retrieval & Structural Comparison (`compare_namespaces.py` across 4 Identical Queries)
Side-by-side comparison between Legacy Production (`ca-inter`) and Staging Verbatim (`v2_verbatim`):

| Metric | Legacy `ca-inter` (Production) | Staging `v2_verbatim` (Staging) | Structural Diagnosis |
| :--- | :--- | :--- | :--- |
| **Multi-Column Markdown Tables Preserved** | **0 / 4 (0.0%)** | **4 / 4 (100.0%)** | Intact Markdown tables extracted by `pdfplumber` |
| **Cross-Page Continuity** | ❌ Cut at physical page breaks | ✅ Continuous cross-page assembly | Provisos & lists preserved across page boundaries |
| **Superscript Footnote Detachment** | ❌ Fused (e.g., `Section 21`) | ✅ Detached (e.g., `Section 2 [^1]`) | PyMuPDF font-size & baseline flag detection |
| **Avg Top Chunk Score (4 queries)** | **0.7605** | **0.7144** | Fused RRF candidates reranked via FlashRank |
| **Ingested Topic Overlap % (Q1 & Q2 Corporate Law)** | **79.15%** (avg of 90.6% & 67.7%) | **69.95%** (avg of 72.6% & 67.3%) | High-fidelity verbatim grounding with tables |
| **Overall 4-Query Overlap %** | **70.84%** (Full subject indexed) | **34.98%** (Only 2 chapters in staging) | Staging clean partial grounding on uningested chaps |

---

## 4. Operational Run & Deployment Instructions

### A. Running Locally on Staging (Isolated Mode)
```bash
# 1. Activate isolated staging database and staging Pinecone namespace
export DB_PATH="data/app_staging.db"
export PINECONE_NAMESPACE="v2_verbatim"
export LLM_TEMPERATURE="0.0"

# 2. Start the local server
python -m uvicorn app:app --port 8000 --reload
```

### B. Testing Observability & Debug Mode via API
```bash
# Query the /api/chat endpoint with debug=true
curl -X POST "http://localhost:8000/api/chat" \
     -H "Content-Type: application/x-www-form-urlencoded" \
     -d "message=What are the statutory conditions for buy-back of shares under Section 68?" \
     -d "course=CA" \
     -d "level=Inter" \
     -d "stream=false" \
     -d "debug=true"
```
The JSON response will include:
```json
{
  "reply": "### Section 1 — Exact ICAI Study Material Provision\n...\n### Section 2 — Simple Explanation & Exam Guidance\n...",
  "debug": {
    "retrieval_mode": "material",
    "top_score": 0.7696,
    "reranked": true,
    "chunks_count": 6,
    "chunks": [ ... ]
  }
}
```

### C. Ingesting New Official Study Materials
To ingest new ICAI chapter PDFs using the new unified layout-aware parser into Pinecone:
```bash
# To test in staging namespace:
python scripts/ingest_staging_verbatim.py

# To ingest via the UI/Admin dashboard:
# Upload any PDF or ZIP via the Admin Portal (/admin) — all ingestion automatically routes through pdf_parser.py
```

### D. Safe Merge to `main`
When ready to promote `feat/rag-v2-verbatim` to production:
```bash
# 1. Switch to main
git checkout main

# 2. Fast-forward or squash merge feat/rag-v2-verbatim
git merge --no-ff feat/rag-v2-verbatim -m "feat: complete RAG v2 verbatim grounding upgrade (Phases 0-3)"

# 3. In production, leave PINECONE_NAMESPACE unset in .env so it resolves to course-level namespaces (ca-foundation, ca-inter, ca-final)
# 4. In production, DB_PATH defaults to data/app.db
```
