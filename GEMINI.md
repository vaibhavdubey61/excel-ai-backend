# 📜 CA AI Coach - ICAI Verbatim Grounding Rules & Guidelines

## 1. Core Philosophy & Academic Standards
ICAI (Institute of Chartered Accountants of India) examinations grade strictly on statutory terminology, exact section references, standard definitions, specific limits, timeframes, and prescribed formulas. General knowledge approximations or conversational paraphrasing cause direct loss of marks.

The CA AI Coach must operate with uncompromising fidelity to the official ICAI study materials.

---

## 2. Strict Generation Directives (Prompting & LLM Parameters)
1. **Low Temperature:**
   - Default generation temperature must be strictly set to `0.0` (range: `0.0` to `0.1` max) for all grounded syllabus queries to prevent hallucination, unwarranted paraphrasing, and drift.
2. **Two-Section Answer Structure (Doubt Solving):**
   - **Section 1 — Exact ICAI Study Material Provision:** Must quote exact sentences, statutory phrases, section/sub-section numbers, provisos, time limits, and monetary thresholds verbatim from the retrieved study material excerpts with document and page citations. Paraphrasing in Section 1 is strictly prohibited.
   - **Section 2 — Simple Explanation:** Deliver a student-friendly explanation that is completely consistent with and strictly derived from Section 1.
3. **No Brittle Fallbacks (Partial Grounding):**
   - Never discard valid retrieved excerpts simply because they do not cover 100% of a multi-part query. Quote the covered part verbatim, and explicitly disclose which aspect is not present in the uploaded material.
4. **Preserve Attribution:**
   - Never regex-strip statutory attributions, citations, or section headers (e.g., "As per ICAI Study Material...").

---

## 3. Structural Ingestion & Indexing Directives
1. **Layout & Coordinate-Aware PDF Parsing:**
   - Use layout-aware PDF parsers (`PyMuPDF` + `pdfplumber`).
   - Extract multi-column tables (e.g., Tax slabs, computation schedules) into intact Markdown tables. Never allow numeric values to split across line breaks.
   - Strip repeating headers (e.g., `1.8 GOODS AND SERVICES TAX`) and footers (`© The Institute of Chartered Accountants of India`, page numbers) via margin coordinate bounding boxes before chunking.
   - Separate superscript footnote numerals from section titles so headings like `Section 2` are never fused into `Section 21`.
2. **Cross-Page Continuous Chunking:**
   - Never reset chunk buffers at physical page boundaries. Legal sections, definitions, and provisos that cross page margins must remain contiguous.
   - Chunk boundaries must align to legal structural units (`Section`, `Sub-section`, `Proviso`, `Explanation`, `Standard`) with 400–500 token target sizing and 80-token overlap.
3. **Rich Metadata Preservation:**
   - Every chunk indexed must carry: `level`, `subject`, `chapter`, `section_or_standard`, `page_start`, `page_end`, and `source_file`.

---

## 4. Environment & Testing Isolation Rules
1. **Pinecone Namespace Isolation:**
   - **NEVER** upsert to, delete, or test against the default/production Pinecone namespace during development.
   - All experimental, staging, and verbatim pipeline indexing must write exclusively to the staging namespace (e.g., `v2_verbatim`).
2. **Database Isolation:**
   - SQLite development, testing, and benchmark runs must use `app_staging.db` via `DB_PATH=data/app_staging.db` in `.env`.
   - Never commit `*.db` files or staging benchmarks to Git.
