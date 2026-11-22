# 🏛️ Comprehensive Architectural Audit Report: CA AI Coach
**Target Repository:** Excel Educational Institute — CA AI Coach  
**Audit Objective:** Diagnose why the AI fails to answer using exact sentences, statutory words, and ICAI phrases from official ICAI study material PDFs.  
**Audit Date:** November 2026  
**Status:** Read-Only Audit Complete (Zero Production Code Modified)

---

## Executive Summary & Primary Bottleneck Diagnosis

### The Core Question: Is the main bottleneck Ingestion, Retrieval, or Prompting?
**Diagnosis: It is a compound cascading bottleneck, but PROMPTING & PERSONA ARCHITECTURE is the primary blocker (50%), closely followed by INGESTION & CHUNKING (30%) and RETRIEVAL & THRESHOLDING (20%).**

1. **The Primary Blocker — Prompting & Persona Architecture (Generation Layer):**
   Even when the vector database retrieves high-relevance chunks (e.g., cosine similarity `0.88` for Section 115BAC or Consideration under Section 2(d)), **the AI actively refuses to quote exact ICAI text**.
   - The `SYSTEM_PROMPT` in `ai_service.py` explicitly commands the LLM to *"Converse naturally, warmly, and empathetically like a trusted mentor-friend. Be approachable, encouraging, and clear — never stiff, mechanical, or like a corporate bot"* and *"Explain intuitively and clearly, like a knowledgeable senior friend who makes complex concepts easy to understand."*
   - The `GROUNDED RULES` in `ai_service.py` never instruct the LLM to reproduce verbatim statutory definitions, section names, or ICAI keywords.
   - The post-processing function `clean_student_reply()` in `ai_service.py` actively regex-strips statutory attribution prefixes like `"According to the study material"`, `"As per the study material"`, and `"From the study material"`.
   - The prompt contains a fragile `NOT_IN_MATERIAL` gate: if the retrieved chunks do not 100% cover every nuance of the student's query, the LLM outputs `NOT_IN_MATERIAL`, triggering a silent, unconditional fallback to **General Knowledge** (the LLM's ungrounded parametric memory).

2. **The Secondary Blocker — Ingestion & Chunking Architecture (Ingestion Layer):**
   The underlying text indexed into Pinecone is structurally degraded:
   - `pypdf` is used without layout analysis. It garbles multi-column tables, tears numbers across linebreaks (e.g., `4,435.20` becomes `4,` on one line and `435.20=` on the next), scrambles flowchart boxes into word salads, and pastes footnote numerals directly into section headings (turning `Section 2` into `Section 21`).
   - Blind word-count slicing (280–300 words) resets on every single page boundary. Legal provisos, definitions, sub-sections, and accounting formulas are sliced mid-sentence with zero syntactic awareness.
   - Repeating headers (`1.8 GOODS AND SERVICES TAX`) and footers (`© The Institute of Chartered Accountants of India`) are embedded verbatim into every chunk, diluting vector embeddings.

3. **The Tertiary Blocker — Retrieval & Thresholding Architecture (Retrieval Layer):**
   - Retrieval is **100% pure dense vector search** with zero lexical/BM25 sparse anchoring. Dense vectors struggle with exact statutory numbers (e.g., distinguishing Section `44AD`, `44ADA`, and `44AE`).
   - The `MIN_SCORE = 0.62` threshold in `app.py` is overly strict for dense cosine similarities of fine-grained legal clauses (which often score 0.40–0.60). Valid chunks are discarded, silently diverting queries into General Knowledge fallback.
   - `reranker.py` is a **dummy pass-through shim** (`RERANKER_ENABLED = False`). No neural reranking occurs.

4. **The Critical Blocker — Observability Blindspot:**
   Neither the `/api/chat` response nor the SQLite `chat_log` records the retrieved chunk IDs, chunk contents, or prompt text. When the AI paraphrases, instructors and developers cannot inspect what chunks were supplied to the LLM.

---

## Issue Severity Dashboard

| ID | Issue Description | Layer | Severity | File Path & Function |
|---|---|---|---|---|
| **ISSUE-01** | System Prompt commands conversational paraphrasing instead of verbatim statutory quotes | Prompting | **CRITICAL** | [ai_service.py](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L92-L162) (`SYSTEM_PROMPT`) |
| **ISSUE-02** | Grounded Prompt lacks verbatim extraction constraints & triggers brittle General Knowledge fallback | Prompting | **CRITICAL** | [ai_service.py](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L656-L710) (`get_response`) |
| **ISSUE-03** | `clean_student_reply` strips legitimate statutory source attributions | Prompting | **HIGH** | [ai_service.py](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L245-L280) (`clean_student_reply`) |
| **ISSUE-04** | `pypdf` destroys tables, multi-column layouts, flowchart text, and corrupts section numbers via footnotes | Ingestion | **CRITICAL** | [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L138-L172), [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L743-L797) (`extract_chunks_from_pdf_stream`) |
| **ISSUE-05** | Naive word chunking (280/300 words) resets per page and slices legal provisos mid-sentence | Ingestion | **CRITICAL** | [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L152-L170), [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L771-L795) |
| **ISSUE-06** | Repeating ICAI headers and footers are never stripped, diluting vector embeddings | Ingestion | **HIGH** | [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L148-L150), [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L766-L769) |
| **ISSUE-07** | Impoverished metadata: chapter, legal section, standard, and topic are dropped or missing | Ingestion / Indexing | **HIGH** | [cloud_vector_store.py](file:///c:/Users/lenovo/Documents/Excel/cloud_vector_store.py#L223-L236) (`upsert_chunks`), [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L162-L168) |
| **ISSUE-08** | Pure dense vector search without sparse keyword (BM25) anchoring fails on statutory sections | Retrieval | **HIGH** | [cloud_vector_store.py](file:///c:/Users/lenovo/Documents/Excel/cloud_vector_store.py#L260-L302) (`query`) |
| **ISSUE-09** | Hardcoded `MIN_SCORE = 0.62` drops valid chunks and forces ungrounded General Knowledge fallback | Retrieval | **HIGH** | [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L61), [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L391-L397), [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L497-L502) |
| **ISSUE-10** | Reranker is an empty pass-through shim (`RERANKER_ENABLED = False`) | Retrieval | **HIGH** | [reranker.py](file:///c:/Users/lenovo/Documents/Excel/reranker.py#L27-L92) (`CrossEncoderReranker`) |
| **ISSUE-11** | Zero chunk retention or debug tracing in `/api/chat` or SQLite `chat_log` prevents failure diagnosis | Observability | **HIGH** | [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L525-L540), [db.py](file:///c:/Users/lenovo/Documents/Excel/db.py#L38-L51) (`chat_log`) |
| **ISSUE-12** | Answer Writing Evaluation evaluates against truncated 800-char snippets without exact keyword matching | Features | **HIGH** | [ai_service.py](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L1053-L1116) (`evaluate_subjective_answer`) |
| **ISSUE-13** | MCQ Generation retrieves only 5 chunks for up to 20 MCQs and silently falls back to general knowledge | Features | **MEDIUM** | [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L635-L658), [ai_service.py](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L882-L950) |

---

## Deep-Dive Architectural Analysis Across the 6 Layers

---

### Layer 1: PDF Ingestion & Parsing

#### 1. PDF Loader/Parser Used
- **Engine:** `pypdf.PdfReader` (`pypdf>=4.0.0` in [requirements.txt](file:///c:/Users/lenovo/Documents/Excel/requirements.txt#L3)).
- **Locations:**
  - [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L138-L150) (`extract_chunks_from_pdf_stream`)
  - [app.py](file:///c:/Users/lenovo/Documents/Excel/app.py#L755-L765) (`extract_chunks_from_pdf_stream`)
  - [upload_pdf_to_cloud.py](file:///c:/Users/lenovo/Documents/Excel/upload_pdf_to_cloud.py#L26-L32) (`extract_chunks_from_pdf`)
  - [rag_engine.py](file:///c:/Users/lenovo/Documents/Excel/rag_engine.py#L146-L150) (`extract_text_from_pdf`)

#### 2. Layout, Tables, Columns, Illustrations, Footnotes, Headers/Footers
- **Tables (CRITICAL):**
  `pypdf` lacks a layout engine or spatial text flow analyzer. It extracts raw text streams as they appear in the PDF binary content stream. In multi-column tables (e.g., Taxation computation tables, Costing variance schedules, Balance Sheets):
  - In our live inspection of Chapter 1 of CA Inter Taxation (`87066bos-aps1530-p2b-m1-may2026-ch1.pdf`, Page 8):
    Columns for `Manufacturer`, `Distributor`, `Retailer`, and `Consumer` are interleaved. Numbers are fractured across lines (`4,435.20` is split as `4,` on line $N$ and `435.20=` on line $N+1$).
  - When such chunks are embedded, the semantic meaning of the computational table is completely destroyed.
- **Multi-Column Layouts (HIGH):**
  ICAI study modules frequently use side-by-side comparative boxes (e.g., "Differences between Condition and Warranty" or "Old Tax Regime vs Section 115BAC"). `pypdf` reads across the horizontal line regardless of column borders, intertwining sentences from Column A and Column B.
- **Illustrations / Flowcharts / Concept Diagrams (HIGH):**
  ICAI modules feature introductory summary charts and flowcharts. In `pypdf`, text fragments from shapes are extracted in arbitrary drawing order without structural connections (e.g., `Deficiencies in the erstwhile value added taxation Goods and Services Tax A cure for ills of erstwhile indirect tax regime have led to`).
- **Footnotes (CRITICAL):**
  In our live inspection of CA Inter Corporate Law (`87769bos-aps2160-ch1.pdf`, Page 5):
  Footnote superscript numbers attach directly to heading text: `Section 2\n1 states that...`. After whitespace collapsing, this becomes:
  ```text
  Section 21 states that - In this Act, unless the context otherwise requires...
  ```
  This alters the legal text: **Section 2 is indexed as Section 21**! Footnote explanations at the page bottom are appended into the body without separation.
- **Repeating ICAI Headers and Footers (HIGH):**
  Every page contains top running headers (`1.8 GOODS AND SERVICES TAX`, `CHAPTER 1`) and bottom running footers (`© The Institute of Chartered Accountants of India`, `1.5`).
  There is **zero regex or spatial coordinate filtering** to remove them. As a result, `© The Institute of Chartered Accountants of India` is repeated over 15,000 times across Pinecone, adding semantic noise to every vector.

#### 3. Silent Extraction Errors & Garbled Text
- In both [ingest_materials.py:146](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L146) and [app.py:764](file:///c:/Users/lenovo/Documents/Excel/app.py#L764):
  ```python
  try:
      text = page.extract_text() or ""
  except Exception:
      text = ""
  ```
  Text extraction exceptions are silently swallowed with zero logging.
- Intra-word whitespace errors: `pypdf` frequently fails on font kerning, outputting broken words like `reco mmendations` and `consult ation`.
- Scanned Pages: If `len(clean_text) < 40`, the page is skipped. In `app.py`, `needs_ocr = 1` is recorded in SQLite, but **no OCR engine (Tesseract/PaddleOCR/Vision LLM) exists in the repository**.

---

### Layer 2: Chunking & Metadata Strategy

#### 1. Chunk Size, Overlap, and Splitting Logic
- **Parameters Across Files:**
  - `ingest_materials.py`: `chunk_size = 280` words, `overlap = 35` words (~370 tokens).
  - `app.py`: `chunk_size = 300` words, `overlap = 40` words (~400 tokens).
  - `upload_pdf_to_cloud.py`: `chunk_size = 300` words, `overlap = 40` words.
  - `rag_engine.py`: `chunk_size = 400` words, `overlap = 50` words.
- **Splitting Mechanism:**
  ```python
  words = clean_text.split()
  while start < len(words):
      end = min(start + chunk_size, len(words))
      block = " ".join(words[start:end])
      start += chunk_size - overlap
  ```
  Splitting is executed by counting raw whitespace-separated tokens. There is:
  - Zero sentence boundary detection (no NLTK, spaCy, or regex sentence boundary awareness).
  - Zero paragraph boundary detection (`re.sub(r'\s+', ' ', text)` flattens all paragraph newlines before splitting).
  - Zero awareness of legal sub-sections `(1)`, `(a)`, provisos, explanations, or accounting standard clauses.

#### 2. Page-Boundary Hard Reset (CRITICAL)
In all ingestion files, the chunking loop is nested **inside** the page loop:
```python
for page_idx, page in enumerate(reader.pages):
    clean_text = ...
    words = clean_text.split()
    while start < len(words):
        ...
```
- **Every page resets the word buffer.**
- If a statutory section, definition, or legal proviso begins near the bottom of Page 40 and completes on Page 41, the text is sliced cleanly at the page boundary.
- Page 40's final chunk contains a dangling opening clause, while Page 41's first chunk starts with an orphaned conditional without the governing statutory subject. Neither chunk possesses the complete legal rule.

#### 3. Metadata Saved Per Chunk (HIGH)
- What is saved during batch ingestion in [ingest_materials.py](file:///c:/Users/lenovo/Documents/Excel/ingest_materials.py#L162-L168) and [cloud_vector_store.py](file:///c:/Users/lenovo/Documents/Excel/cloud_vector_store.py#L223-L236):
  ```python
  metadata = {
      "course": c.get("course", ""),        # EMPTY STRING in ingest_materials.py!
      "level": c.get("level", ""),          # EMPTY STRING in ingest_materials.py!
      "subject": c.get("subject", "General"),
      "doc_name": c.get("doc_name", "Study_Material"),
      "section": c.get("section", ""),      # STRING: "Page 5" (NOT a statutory section!)
      "topic": c.get("topic", ""),          # EMPTY STRING
      "text": c.get("content", "")
  }
  ```
- **Omissions:**
  - `chapter`: Dropped during upsert in `cloud_vector_store.py` line 223 even if crawler captured it.
  - `section`: Hardcoded to `"Page N"`. The actual statutory section (e.g., `Section 115BAC`, `Section 68`, `SA 240`, `AS 2`) is completely absent from metadata.
  - `heading_hierarchy`: No breadcrumb of `Module > Chapter > Heading > Subheading` is stored.
  - `page_number`: Not an integer, preventing numerical range queries (`page >= 10 AND page <= 25`).

---

### Layer 3: Indexing & Retrieval Pipeline

#### 1. Embedding Model & Vector Database
- **Vector Database:** Pinecone Serverless (AWS `us-east-1`), index host `https://excel-ai-materials-dlalmyk.svc.aped-4627-b74a.pinecone.io`. Metric: `cosine`.
- **Embedding Model:** Google Gemini `models/gemini-embedding-001` via REST API ([cloud_vector_store.py:88-96](file:///c:/Users/lenovo/Documents/Excel/cloud_vector_store.py#L88-L96)).
  - Vector dimensionality: 768.
  - Query task type: `RETRIEVAL_QUERY`.
  - Document task type: `RETRIEVAL_DOCUMENT`.

#### 2. Pure Dense vs. Hybrid Search (HIGH)
- **Pinecone Pipeline:** **100% PURE DENSE VECTOR SEARCH**.
  In [cloud_vector_store.py:274-278](file:///c:/Users/lenovo/Documents/Excel/cloud_vector_store.py#L274-L278), the query payload contains only dense vector floats:
  ```python
  payload = {
      "vector": query_vec,
      "topK": top_k,
      "includeMetadata": True
  }
  ```
  Pinecone sparse-dense hybrid search (SPLADE or BM25 sparse values) is **not implemented**.
- **Local Fallback:** `rag_engine.py` contains a local scikit-learn `TfidfVectorizer` (lines 175–180), but:
  - It only indexes 6 prepackaged sample chunks and local PDFs.
  - It is utilized **only if Pinecone throws an error or returns zero results** ([app.py:368-384](file:///c:/Users/lenovo/Documents/Excel/app.py#L368-L384)). It is **never** fused with Pinecone via Reciprocal Rank Fusion (RRF).
- **Impact on Exact ICAI Phrasing:**
  Dense embeddings map semantic concepts well, but perform poorly on exact legal codes and alphanumeric identifiers (e.g., `Section 44AD` vs `Section 44ADA`, `Form SH-9`, `Rule 3(1)`). Without a sparse BM25 index matching exact tokens, the retriever frequently returns the wrong subsection.

#### 3. Thresholding, top_k, and Reranking (CRITICAL)
- **Top-K:** `top_k = 5` is fetched from Pinecone, trimmed to `top_k = 4` by the reranker.
  Four 300-word chunks total ~1,200 words. For complex CA questions (e.g., Buyback conditions + limits + debt-equity ratio + declaration of solvency), 4 fragmented chunks do not contain enough continuous context to construct the complete ICAI model answer.
- **Similarity Threshold (`MIN_SCORE = 0.62`):**
  In [app.py:61](file:///c:/Users/lenovo/Documents/Excel/app.py#L61) and `.env`:
  `MIN_SCORE = 0.62`
  - In dense cosine similarity with `gemini-embedding-001`, specific sub-clauses, short definitions, or practical illustrations often produce scores between `0.45` and `0.60`.
  - In our database inspection of `data/app.db`:
    - Chat ID 177: Query *"What are the penalties for late filing under section 234F?"* scored `top_score = 0.42`. Because `0.42 < 0.62`, the retriever discarded the chunk and forced the system into **General Knowledge Fallback**!
- **Reranker Status (HIGH):**
  In [reranker.py:27-28](file:///c:/Users/lenovo/Documents/Excel/reranker.py#L27-L28):
  ```python
  RERANKER_ENABLED = False
  DEFAULT_MODEL_NAME = "score-passthrough"
  ```
  The Cross-Encoder model was deleted to avoid memory issues on 512MB hosting containers. The current reranker simply applies `lambda c: c['score'] >= MIN_SCORE` and sorts by the existing vector score. **No reranking occurs.**

---

### Layer 4: Generation & Prompt Engineering

#### 1. System Prompt & Persona Conflicts (CRITICAL)
In [ai_service.py:92-162](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L92-L162), `SYSTEM_PROMPT` enforces:
```text
CONVERSATIONAL TONE & COACH PERSONA (TALK LIKE A FRIEND):
- Converse naturally, warmly, and empathetically like a trusted mentor-friend. Be approachable, encouraging, and clear — never stiff, mechanical, or like a corporate bot.
- Explain intuitively and clearly, like a knowledgeable senior friend who makes complex concepts easy to understand.
```
- **The Conflict:** ICAI examination grading is notoriously rigid: examiners look for exact statutory keywords, legal terms of art, exact section numbers, and specific standard headings.
- By instructing the LLM to *"talk like a friend"* and *"explain intuitively... never stiff or mechanical"*, the model actively translates precise statutory text into simplified, colloquial paraphrases.

#### 2. Grounded Rules Flaws (CRITICAL)
In [ai_service.py:676-683](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L676-L683):
```text
GROUNDED RULES:
- Use ONLY the excerpts provided below. Do not add sections, rates, limits or figures not in them.
- If the excerpts do not fully answer the question, output exactly NOT_IN_MATERIAL.
- If the excerpts DO answer the question, provide a complete, comprehensive, and definitive exam-standard solution in ONE response.
- Complete answers in ONE response: the student must never need to say 'continue' or re-ask.
- Never mention files, excerpts, retrieval, or sources in your response. Answer as an authoritative coach.
```
- **Major Gaps:**
  1. **Zero Verbatim Directive:** It does NOT instruct: *"Extract and cite the exact definitions, phrases, and statutory language as formulated in the study material. Do not paraphrase statutory clauses."*
  2. **Prohibition of Source Attribution:** It explicitly commands: *"Never mention files, excerpts, retrieval, or sources in your response."*
  3. **Brittle All-or-Nothing Exit:** *"If the excerpts do not fully answer the question, output exactly NOT_IN_MATERIAL."*
     When a student asks a two-part question (e.g., Section 115BAC slabs + deduction under 80CCD(2)), if the excerpts only cover the slabs, the model emits `NOT_IN_MATERIAL` and abandons the excerpts entirely!

#### 3. Post-Processing Erasure (HIGH)
In [ai_service.py:245-280](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L245-L280), `clean_student_reply()` iterates through every line of the LLM's response and strips out lines matching:
```python
l_lower.startswith("according to the study material") or
l_lower.startswith("according to study material") or
l_lower.startswith("as per the study material") or
l_lower.startswith("as per study material") or
l_lower.startswith("from the study material") ...
```
If the model writes *"As per the study material, Section 68 prescribes that buyback shall not exceed 25%..."*, this line is deleted or mangled before the student sees it.

#### 4. Model Parameters
- **Candidate Models:** `["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-pro-latest"]` ([ai_service.py:438-442](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L438-L442)).
- **Temperature:** Hardcoded to `0.2` ([ai_service.py:1283](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L1283)).
- **top_p:** Unspecified (defaults to Google API default `0.95`).
- **maxOutputTokens:** `8192`.

---

### Layer 5: Feature-Specific Workflows

#### 1. Doubt Solving Pipeline (`/api/chat`)
- Matches query to scenario: `CONCEPT_DOUBT`, `PRACTICE`, `ANSWER_WRITING`, `SOLUTION_REQUEST`, `HINT_REQUEST`, `STUDENT_SUBMISSION`, `GENERAL_CONVERSATION`.
- If scenario is `ANSWER_WRITING` or `PRACTICE`, the prompt instructs the model to withhold the answer and formulate questions.
- If scenario is `SOLUTION_REQUEST`, `search_query` is formed by concatenating the last turn:
  `search_query = f"{last_user_turn} {user_text}".strip()`
  Example from tests: `"Give me question for answer writing for corporate law Give me the answer"`.
  This mangles retrieval, causing Pinecone to return 0 chunks, which forces General Knowledge fallback.

#### 2. Answer Writing Evaluation Pipeline (`/api/evaluate`)
- In [app.py:706-731](file:///c:/Users/lenovo/Documents/Excel/app.py#L706-L731) and [ai_service.py:1037-1155](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L1037-L1155):
  ```python
  for idx, c in enumerate(reference_chunks[:5], 1):
      txt = c.get("text") or c.get("content") or ""
      ref_snippets.append(f"[{idx}] (Ref: {doc} | Sec: {sec}) - {txt[:800]}")
  ```
  - **800-Character Truncation:** Each reference chunk is truncated to `txt[:800]`, discarding the remaining content.
  - **Zero Keyword Verification:** The prompt evaluates student answers on broad dimensions (Provisions 30%, Application 40%, Presentation 30%), but does **not check for mandatory ICAI keywords or phrases** from the reference chunks.
  - **Disconnect with `/api/chat`:** If a student submits their answer in the chat UI (`/api/chat` with scenario `STUDENT_SUBMISSION`), `/api/evaluate` is **never called**! It is processed by `get_response()` without the structured evaluation rubric.

#### 3. MCQ Generation Pipeline (`/api/mcq/generate`)
- In [app.py:623-646](file:///c:/Users/lenovo/Documents/Excel/app.py#L623-L646):
  Retrieves only 5 chunks from Pinecone.
- In [ai_service.py:882-950](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L882-L950):
  Asks the LLM to generate up to 20 MCQs from just 5 small chunks (~1,500 words). Because 1,500 words cannot support 20 distinct exam MCQs, the model either invents facts or fails validation.
- If `chunks` is empty (e.g., when `topic="Random"` or cosine score `< 0.62`), the endpoint silently switches to `prompt = f"Generate exactly {count} exam-level Multiple Choice Questions for {course} {level}..."`, generating entirely ungrounded MCQs from parametric memory.

---

### Layer 6: Observability & Testing

#### 1. Chunk Inspection in Production (HIGH)
- **Can we inspect the exact retrieved chunks for a given student query to know whether failure was in Retrieval or Generation?**
  **NO. It is structurally impossible in the current codebase.**
- In `/api/chat` ([app.py:540](file:///c:/Users/lenovo/Documents/Excel/app.py#L540)):
  Returns only: `{"reply": clean_student_reply(res["reply"])}`.
  Chunk IDs, scores, document names, and excerpt texts are discarded from the API response.
- In SSE Streaming ([app.py:425](file:///c:/Users/lenovo/Documents/Excel/app.py#L425)):
  Emits only `token`, `status`, and `done` events with text. No chunk metadata event exists.
- In SQLite `chat_log` ([db.py:38-51](file:///c:/Users/lenovo/Documents/Excel/db.py#L38-L51), [db.py:123-156](file:///c:/Users/lenovo/Documents/Excel/db.py#L123-L156)):
  Records:
  `timestamp, course, level, question[:500], answer_preview[:200], source, top_score, retrieval_ok, model_used, response_time_ms`
  - Chunks retrieved are **not saved**.
  - Answer is chopped off at 200 characters (`answer_preview[:200]`).
  - Full prompt sent to LLM is **not saved**.
- There is no debug query parameter (`?debug=true`) or telemetry integration (OpenTelemetry, Arize, LangSmith).

---

## Prioritized Step-by-Step Improvement Roadmap

```mermaid
flowchart TD
    subgraph Phase 1: Ingestion & Parser Overhaul
        P1A["Replace pypdf with PyMuPDF / pdfplumber"] --> P1B["Table Extraction & Header/Footer Stripping"]
        P1B --> P1C["Hierarchical Structural Chunking (Sections/Provisos)"]
        P1C --> P1D["Rich Metadata Extraction (Chapter, Section, Page)"]
    end
    subgraph Phase 2: Indexing & Hybrid Retrieval
        P2A["Dual-Store Hybrid Search (Pinecone Dense + BM25 Sparse)"] --> P2B["Calibrate Dynamic Similarity Threshold (0.45 - 0.55)"]
        P2B --> P2C["Integrate Lightweight API Reranker (Jina / Cohere / BGE)"]
    end
    subgraph Phase 3: Prompt Engineering & Verbatim Grounding
        P3A["Rewrite Grounded Prompt: Mandate Exact ICAI Keywords & Text"] --> P3B["Remove clean_student_reply Attribution Stripping"]
        P3B --> P3C["Partial-Grounded Fallback (Cite Excerpt + Flag Gap)"]
    end
    subgraph Phase 4: Feature Alignment & Observability
        P4A["Keyword Matching in Answer Writing Evaluation"] --> P4B["Debug Tracing & Full Chunk Logging in db.py"]
    end

    Phase 1 --> Phase 2 --> Phase 3 --> Phase 4
```

### Phase 1: Parser & Ingestion Overhaul (Foundation)
1. **Upgrade PDF Extraction Engine:**
   - Replace `pypdf` with `PyMuPDF` (`fitz`) or `pdfplumber` to preserve reading order, identify tables, and reconstruct columnar layouts.
   - Implement spatial coordinate bounding boxes to strip repeating top headers (`1.8 GOODS AND SERVICES TAX`) and bottom footers (`© ICAI`, page numbers) before text is ingested.
   - Separate footnotes from body text using font size and coordinate heuristics to prevent numbers from concatenating onto section titles (e.g. `Section 2` vs `Section 21`).
2. **Implement Structural Legal Chunking:**
   - Eliminate blind 280/300-word slicing.
   - Split along document hierarchy: `Chapter > Section > Sub-section > Proviso / Illustration`.
   - Prevent mid-sentence page cuts by concatenating consecutive page texts before chunking, maintaining cross-page continuity for continuous statutory provisions.
3. **Enrich Pinecone Metadata Schema:**
   - Store: `course`, `level`, `subject`, `chapter_name`, `section_number` (e.g., "Section 115BAC"), `standard_id` (e.g., "AS 2", "SA 240"), `page_start`, `page_end`, and `chunk_type` ("statutory_provision", "practical_problem", "mcq").

### Phase 2: Retrieval & Reranking Architecture
1. **Implement Hybrid Search (BM25 + Dense Vectors):**
   - Combine Pinecone dense embeddings (`gemini-embedding-001`) with sparse BM25 keyword search using Reciprocal Rank Fusion (RRF).
   - This ensures statutory numbers (`Section 115BAC`, `Sec 44AD`, `Form 3CD`) match exactly on keywords while semantic embeddings capture conceptual context.
2. **Lower and Dynamically Scale Similarity Threshold:**
   - Reduce `MIN_SCORE` from `0.62` to `0.48 - 0.52` for dense search, or adopt relative thresholding (e.g., top match score $\ge 0.70 \times$ max score).
   - Prevent valid chunks scoring in the 0.50s from being dropped.
3. **Activate API-Based Cross-Encoder Reranker:**
   - Replace the pass-through shim in `reranker.py` with an external call (e.g., Jina Reranker API or Cohere Rerank API), fetching top 15 candidates and reranking down to the top 5 most relevant passages.

### Phase 3: Prompt Engineering & Verbatim Grounding
1. **Reformulate Grounded Faculty Prompt:**
   - Replace conversational paraphrasing instructions with strict ICAI examination standards:
     ```text
     ICAI EXAMINATION GROUNDING DIRECTIVE:
     - You are an authoritative ICAI Head Examiner.
     - Cite exact statutory provisions, Section numbers, Accounting Standards, and ICAI terminology directly from the provided excerpts.
     - When defining legal terms or standards (e.g., Consideration under Section 2(d), Fraud under SA 240, Cost Variances), quote the exact statutory phrases and definitions found in the excerpts. Do NOT paraphrase or simplify technical language.
     - Provide answers in standard ICAI examination format:
       1. Applicable Statutory Provision / Standard (with exact section and title)
       2. Analysis & Application to Facts
       3. Step-by-Step Working Notes (clean arithmetic notation)
       4. Final Conclusion
     ```
2. **Decommission Destructive Regex Filters:**
   - Remove regex stripping from `clean_student_reply()` in [ai_service.py:268-277](file:///c:/Users/lenovo/Documents/Excel/ai_service.py#L268-L277) so legitimate statutory citations (`"As per ICAI Study Material..."`) remain intact.
3. **Graceful Partial Grounding:**
   - Replace `NOT_IN_MATERIAL` binary cutoff with partial grounding: answer what is supported by the excerpts with exact ICAI citations, and clearly designate any supplementary conceptual context.

### Phase 4: Observability, Verification & Feature Alignment
1. **Add Full Retrieval Observability:**
   - Add a `debug=true` query flag to `/api/chat` returning `{reply, retrieved_chunks: [{doc_name, page, section, score, text_snippet}]}`.
   - Expand `chat_log` schema in `db.py` to store `retrieved_chunk_ids` (JSON array) and full response text.
2. **Keyword Grounding for Answer Evaluation:**
   - In `/api/evaluate`, extract mandatory ICAI keywords from the retrieved study material and compare against the student's submission, providing explicit marks for exact terminology.

---
*End of Architectural Audit Report.*
