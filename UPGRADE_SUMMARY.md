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
  - Production database `data/app.db` was partially accessed prior to strict DB guard enforcement: 25 test query rows from 2026-11-22 were logged to `chat_log` during baseline and early test runs, and an empty `chunk_fts` virtual table was initialized. No production rows were deleted or overwritten. Absolute isolation is now enforced via startup assertion guards in all scripts requiring `ALLOW_PROD_DB=1` to ever touch `data/app.db`.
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

### A. Multi-Question Evaluation Suite (`eval_verbatim.py` across 12 Exam Questions on `data/app_staging.db`)
Measured across 12 representative exam questions spanning CA Foundation, Intermediate, and Final using verified metrics from `scripts/metrics.py`:

| Metric | Measured Value (12-Question Suite) | Notes |
| :--- | :--- | :--- |
| **Two-Section Format Compliance** | **12 / 12 (100.0%)** | Valid `Section 1 — Exact ICAI Provision` and `Section 2 — Simple Explanation` |
| **Material Grounded Rate** | **5 / 12 (41.7%)** | Fully covered by retrieved study material chunks |
| **Partial Grounded Rate** | **7 / 12 (58.3%)** | Partial coverage: quotes covered portion and provides structured coverage note |
| **General Knowledge Fallback Rate** | **0 / 12 (0.0%)** | All 12 questions received grounded or partially-grounded answers |
| **Average Top Chunk Score** | **0.7019** | Reranked relevance score from Pinecone + FlashRank CPU reranker |
| **Average Section 1 4-Gram Overlap** | **56.03%** | Overlap between Section 1 and full retrieved chunk contents |
| **Average Quote Verbatim Rate** | **31.91%** | Percentage of quoted statutory excerpts in Section 1 verified verbatim in chunks |
| **Average Quoted Word Share** | **21.88%** | Percentage of Section 1 total words inside verified verbatim quotes |

> **Note on Baseline Comparison:** In the legacy codebase, Two-Section format compliance was 0.0% by construction because the prompt did not request that format. Similarly, verbatim quote tracking was not measured in legacy code. A direct "Net Improvement" calculation against a 0% baseline is an artifact of introducing new formatting constraints, not an empirical delta.

---

### B. Namespace Retrieval & Structural Comparison (`compare_namespaces.py` across 4 Identical Queries)
Side-by-side comparison between Legacy Production (`ca-inter`) and Staging Verbatim (`v2_verbatim`):

| Metric | Legacy `ca-inter` (Production) | Staging `v2_verbatim` (Staging) | Difference | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Multi-Column Markdown Tables Preserved** | **0 / 4 (0.0%)** | **4 / 4 (100.0%)** | **+4** | `pdfplumber` extracts tables intact into Markdown |
| **Cross-Page Continuity** | ❌ Cut at page boundaries | ✅ Continuous chunking | N/A | Provisions preserved across page breaks |
| **Superscript Footnote Detachment** | ❌ Fused (e.g. `Section 21`) | ✅ Detached (`Section 2 [^1]`) | N/A | Baseline font-size coordinate detection |
| **Average Top Chunk Score** | **0.7605** | **0.7144** | **-0.0461** | Legacy dense vs hybrid RRF candidates |
| **Average 4-Gram Overlap %** | **80.42%** | **52.57%** | **-27.85%** | Legacy outperformed on 3 of 4 questions |
| **Average Quote Verbatim Rate %** | **40.42%** | **25.83%** | **-14.59%** | Quoted segments verified verbatim in chunks |
| **Average Quoted Word Share %** | **28.80%** | **32.06%** | **+3.26%** | Share of Section 1 words in verified quotes |

#### Why Legacy `ca-inter` Outperformed Staging `v2_verbatim` on 4-Gram Overlap in 3 of 4 Questions:
Legacy `ca-inter` scored higher 4-gram overlap on Q1 (100.0% vs 70.83%), Q2 (77.18% vs 67.31%), and Q3 (73.86% vs 0.0%) for two structural reasons:
1. **Catalog Completeness**:
   - The production `ca-inter` namespace holds **55+ complete chapters** spanning all CA Intermediate subjects.
   - The staging `v2_verbatim` namespace holds **only 2 sample chapters** (Law Ch 4 and GST Ch 1) ingested during Sprint 2 testing.
   - For Q3 (CGST Act Section 7 & Schedule I), the relevant statutory schedule text was present in production `ca-inter` but absent from the 2 chapters ingested into `v2_verbatim`. As designed, `v2_verbatim` correctly disclosed that the specific schedule was not in the uploaded excerpts (scoring 0.0% verbatim overlap), whereas `ca-inter` retrieved from the full catalog.
2. **Table Density vs Prose Flow**:
   - In `v2_verbatim`, `pdfplumber` extracts complex tax slabs and conditions as Markdown tables (`| ... | --- | ... |`). When the model writes Section 1 in continuous legal prose, n-gram matching against table markup produces lower phrase overlap scores than matching against plain unstructured text, even though table preservation is academically superior.

---

### C. Mock Format Smoke-Check (`scripts/eval_questions.py`)
- **Execution Mode**: Mock smoke-check (replaces BOTH LLM generation and Pinecone retrieval with mock data).
- **Result**: 10 / 10 passed (100.0%) format, LaTeX glitch, and telemetry-leak filters.
- **Scope Clarification**: This is a format smoke-check validating FastAPI routing and response serialization. It does NOT evaluate live retrieval accuracy or live LLM grounding.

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
