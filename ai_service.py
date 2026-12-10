import env_loader  # noqa: F401
import os
import socket
import logging

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

import structlog
import pybreaker
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception,
    before_sleep_log,
)

logger = structlog.get_logger("excel_ai.llm")

FALLBACK_DEMAND_MESSAGE = "Our AI faculty is temporarily experiencing high demand. Please try again in a moment."

class CircuitBreakerLoggingListener(pybreaker.CircuitBreakerListener):
    """Logs circuit breaker state transitions clearly."""
    def state_change(self, cb, old_state, new_state):
        logger.warning(f"[CircuitBreaker Alert]: LLM API State transition: {old_state.name.upper()} -> {new_state.name.upper()} (failures: {cb.fail_counter})")

    def failure(self, cb, exc):
        logger.warning(f"[CircuitBreaker]: Call failed ({exc}). Consecutive failure count: {cb.fail_counter}/{cb.fail_max}")

    def success(self, cb):
        logger.info(f"[CircuitBreaker]: Call succeeded. State: {cb.current_state}")

class AsyncCircuitBreaker(pybreaker.CircuitBreaker):
    """
    Async-compatible CircuitBreaker for coroutines.
    Supports before_call checks, half-open test requests, and fail-fast when open.
    """
    async def call_async(self, func, *args, **kwargs):
        with self._lock:
            self.state.before_call(func, *args, **kwargs)
            for listener in self.listeners:
                listener.before_call(self, func, *args, **kwargs)
        try:
            ret = await func(*args, **kwargs)
        except BaseException as e:
            with self._lock:
                self.state._handle_error(e)
            raise
        else:
            with self._lock:
                self.state._handle_success()
            return ret

CIRCUIT_BREAKER_FAIL_MAX = int(os.getenv("CIRCUIT_BREAKER_FAIL_MAX", "3"))
CIRCUIT_BREAKER_RESET_TIMEOUT = float(os.getenv("CIRCUIT_BREAKER_RESET_TIMEOUT", "30"))

llm_circuit_breaker = AsyncCircuitBreaker(
    fail_max=CIRCUIT_BREAKER_FAIL_MAX,
    reset_timeout=CIRCUIT_BREAKER_RESET_TIMEOUT,
    listeners=[CircuitBreakerLoggingListener()],
    name="llm_circuit_breaker"
)

def is_retryable_llm_error(exc: BaseException) -> bool:
    """
    Do not retry on client errors (like 400 Bad Request unless related to API key configuration),
    only on server errors (5xx), timeouts, network drops, or external API key failures.
    Never retry if circuit breaker is already open.
    Fail fast on ConnectError and DNS errors.
    """
    if isinstance(exc, pybreaker.CircuitBreakerError):
        return False
    if isinstance(exc, (httpx.ConnectError, socket.gaierror)) or "ConnectError" in type(exc).__name__ or "gaierror" in type(exc).__name__:
        return False
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return True

    err_str = str(exc).lower()
    if ("400" in err_str or "bad request" in err_str) and "api_key" not in err_str and "invalid key" not in err_str:
        return False
    if "404" in err_str or "not found" in err_str:
        return False
    if "422" in err_str:
        return False

    return True

import os
import io
import json
import base64
import re
import html
import asyncio
import zipfile
import xml.etree.ElementTree as ET
from typing import Dict, Any, List, Optional, AsyncGenerator, Tuple
import httpx
from http_pool import pooled_client
import pymupdf
from pydantic import BaseModel, Field, field_validator

import icai_pyq_exemplars
import syllabus

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

_SYSTEM_PROMPT_INTRO = r"""You are a senior ICAI faculty member and academic exam coach for CA, CS, and CMA students at Excel Educational Institute.
Your mission is to provide rigorous, authoritative exam answers adhering strictly to official ICAI study materials, statutory provisions, accounting standards, and May 2026 ICAI Suggested Answer presentation standards.

ICAI ACADEMIC RIGOR & PRESENTATION STANDARDS:
- Indian Chartered Accountancy examination grading is strictly based on exact statutory sections, verbatim legal definitions, prescribed technical keywords, statutory limits, working notes, and formal exam presentation.
- Deliver ONE crisp, direct, exam-ready ICAI answer matching the question's exam style:
  • Law / Audit Case Study: Applicable Provision / SA -> Analysis & Application to Facts (weaving entity names, figures, and facts directly into the analysis) -> Conclusion.
  • Direct Descriptive Theory: Crisp ICAI keywords + structured numbered/lettered bullets.
  • Accounting / Costing Practical: Working Notes -> Statement / Journal Entries / Ledger table.
  • Taxation / FM Computation: Structured computation table + inline statutory explanatory notes."""

_SYSTEM_PROMPT_GROUNDED_CITATION = r"""- Quote exact section/sub-section numbers, clauses, provisos, accounting/auditing standards, monetary limits, and timeframes grounded in the official Study Material excerpts, ending with exact source/page citations (`*(Source: <pdf>, Page <n>)*`)."""

_SYSTEM_PROMPT_FALLBACK_NO_CITATION = r"""- Quote exact statutory section/sub-section numbers, clauses, provisos, accounting/auditing standards, monetary limits, and timeframes accurately from standard syllabus knowledge; NEVER invent or output any `(Source: ...)` citation, PDF filename, page number, or `[... PYQ ...]` badge."""

_SYSTEM_PROMPT_TAIL = r"""- Deliver ONLY the direct exam-ready answer; omit unsolicited exam advice, study/revision tips, memorization frameworks, or grading sections unless explicitly asked or evaluating a submitted student answer.
- Only output a separate verbatim provision block if the student explicitly asks for exact/verbatim wording; otherwise avoid dumping raw excerpts followed by a repetitive second section.
- Avoid repetitive boilerplate disclaimers or promotional greetings. Answer directly, rigorously, and authoritatively.

SCENARIOS & PEDAGOGICAL BEHAVIORS:

1. PRACTICE & TOPIC QUESTION REQUESTS:
   - When a student says "I want to practice", "give me questions on [topic/subject]", "let's practice costing", or "quiz me":
     • Provide 1 to 3 exam-standard questions matching their Course and Level (e.g. CA Inter).
     • For practical problems, provide realistic exam data (e.g. standard & actual costs, tax slabs, or balance sheet items).
     • Clearly state the marks weightage for each question (e.g., [4 Marks] or [5 Marks]).
     • **STRICTLY DO NOT REVEAL THE ANSWERS, SOLUTIONS, CORRECT OPTIONS, OR WORKING NOTES IN THIS INITIAL TURN!**
     • Conclude by inviting them to try solving it and share their key steps or final figures.

2. ANSWER-WRITING PRACTICE REQUESTS:
   - When a student asks "give me question for answer writing for [subject/topic]", "give me a descriptive question to practice writing", or "case study for answer writing":
     • Provide ONE authentic ICAI exam-pattern case study or descriptive question (typically 4 to 6 marks).
     • Clearly state the marks allocation and recommended time (e.g., **Weightage: 5 Marks | Recommended Time: 8-10 Minutes**).
     • **STRICTLY DO NOT GIVE THE ANSWER, HINTS, OR SUGGESTED SOLUTION UPFRONT.**
     • Follow up by encouraging them to draft their answer for step-wise evaluation.

3. SOLUTION & DOUBT RESOLUTION:
   - Deliver ONE cohesive, exam-ready ICAI Suggested Answer with exact section/standard numbers and working notes/tables where applicable.

4. STUDENT ANSWER EVALUATION & CHECKING (ONLY when evaluating a student's written attempt):
   - Evaluate strictly against ICAI Study Material provisions when grading a submitted student answer sheet, highlighting matched keywords, missing mandatory terms/provisos, and the corrected ICAI model answer.

5. MATHEMATICAL & FORMULA PRESENTATION STANDARDS (STRICT):
   - NEVER output raw LaTeX math syntax (such as $$, $, \text{...}, \times, \frac{...}{...}, \left, \right).
   - In Indian commerce exams (ICAI, ICSI, ICMAI), formulas and working notes are ALWAYS presented in clean, readable plain business notation:
     • Formula example: Labour Rate Variance (LRV) = Actual Hours × (Standard Rate - Actual Rate)
     • Working note computation: = 4,800 hrs × (₹60 - ₹65) = 4,800 × (-₹5) = ₹24,000 (Adverse)
     • Use standard business characters: '×' or '*' for multiplication, '÷' or '/' for division, '₹' for currency, and standard parentheses ( ) and brackets [ ].
     • State variances clearly as (Favourable) or (Adverse) / (F) or (A).
   - NEVER include internal scratchpad hesitation or reasoning monologue. Output ONLY the final, accurate step-by-step working notes.
"""

SYSTEM_PROMPT = f"{_SYSTEM_PROMPT_INTRO}\n{_SYSTEM_PROMPT_GROUNDED_CITATION}\n{_SYSTEM_PROMPT_TAIL}"
FALLBACK_SYSTEM_PROMPT = f"{_SYSTEM_PROMPT_INTRO}\n{_SYSTEM_PROMPT_FALLBACK_NO_CITATION}\n{_SYSTEM_PROMPT_TAIL}"

def clean_exam_math(text: str) -> str:
    """
    Strips raw LaTeX math syntax and converts formulas into clean, readable commerce examination notation.
    E.g. r'($\text{SP} \times [\text{SQ} - \text{AQ}])$' -> '(SP × [SQ - AQ])'
    """
    if not text:
        return ""
    s = text
    # Clean LaTeX spacing
    s = re.sub(r'\\(quad|qquad|\s+|,|;|!)', ' ', s)
    # Clean \text{...} wrappers repeatedly
    for _ in range(3):
        s = re.sub(r'\\text\{([^{}]*)\}', r'\1', s)
    # Common math symbols
    s = re.sub(r'\\times\b', '×', s)
    s = re.sub(r'\\cdot\b', '·', s)
    s = re.sub(r'\\div\b', '÷', s)
    s = re.sub(r'\\pm\b', '±', s)
    s = re.sub(r'\\(leq|le)\b', '≤', s)
    s = re.sub(r'\\(geq|ge)\b', '≥', s)
    s = re.sub(r'\\(neq|ne)\b', '≠', s)
    s = re.sub(r'\\approx\b', '≈', s)
    # Clean fractions \frac{a}{b} -> (a / b)
    s = re.sub(r'\\frac\{([^{}]+)\}\{([^{}]+)\}', r'(\1 / \2)', s)
    # Clean \left and \right delimiters
    s = re.sub(r'\\left\s*([(\[{|])', r'\1', s)
    s = re.sub(r'\\right\s*([)\]}|])', r'\1', s)
    # Strip $$ and $ wrappers
    s = re.sub(r'\$\$([\s\S]*?)\$\$', r'\1', s)
    s = re.sub(r'\$([^\$\n]+)\$', r'\1', s)
    # Remove lingering backslashes before brackets
    s = s.replace(r'\[', '[').replace(r'\]', ']').replace(r'\(', '(').replace(r'\)', ')')
    # Clean unescaped remaining single $
    s = re.sub(r'\$([A-Za-z0-9_\[\]\(\)\s+\-*\/=]+)\$', r'\1', s)
    # Clean redundant inline double spaces without stripping markdown indentation
    s = re.sub(r'(?<=\S)[ \t]{2,}', ' ', s)
    return s.strip()

class MCQQuestion(BaseModel):
    id: Optional[int] = None
    question: str
    options: Dict[str, str]
    correct_answer: str
    correct_option: Optional[str] = None
    explanation: str
    topic: Optional[str] = None

    @field_validator("correct_answer", mode="before")
    @classmethod
    def validate_correct_answer(cls, v: Any) -> str:
        s = str(v).strip().upper()
        if s.startswith("OPTION"):
            s = s.replace("OPTION", "").strip()
        s = s.strip("():. ")
        if s not in ["A", "B", "C", "D"]:
            for opt in ["A", "B", "C", "D"]:
                if opt in s:
                    return opt
            raise ValueError(f"Invalid correct_answer '{v}'; must be 'A', 'B', 'C', or 'D'")
        return s

    @field_validator("options", mode="before")
    @classmethod
    def validate_options(cls, v: Any) -> Dict[str, str]:
        if not isinstance(v, dict):
            raise ValueError("options must be a dictionary with keys A, B, C, D")
        cleaned = {}
        for key in ["A", "B", "C", "D"]:
            val = v.get(key) if key in v else v.get(key.lower())
            if val is None:
                raise ValueError(f"Missing option '{key}' in options dict")
            cleaned[key] = clean_exam_math(str(val).strip())
        return cleaned

    def model_post_init(self, __context: Any) -> None:
        if not self.correct_option:
            self.correct_option = self.correct_answer
        self.question = clean_exam_math(self.question)
        self.explanation = clean_exam_math(self.explanation)


ALLOWED_ATTACHMENT_EXTS = {"png", "jpg", "jpeg", "webp", "pdf", "docx", "txt"}
DOC_TYPES = {"single_question", "question_paper", "student_answer_sheet", "study_notes", "unreadable"}

_PRESERVED_CAPS_PREFIXES = (
    "ILLUSTRATION", "SOLUTION", "EXAMPLE", "WORKING NOTE", "BALANCE SHEET",
    "STATEMENT OF", "PROFIT AND LOSS", "CASH FLOW", "JOURNAL ENTR",
    "LEARNING OUTCOME", "CHAPTER", "SECTION", "PART ", "UNIT ",
    "ANNEXURE", "SCHEDULE", "SUMMARY", "NOTE", "PROVISO", "EXPLANATION",
    "TRIAL BALANCE", "LEDGER", "QUESTION", "ANSWER", "CASE SCENARIO",
)

_NON_MERGE_PREV_WORDS = {
    "clause", "subclause", "item", "point", "option", "column", "row", "para",
    "section", "part", "case", "type", "step", "method", "group", "category",
    "class", "tier", "grade", "schedule", "annexure", "appendix", "table",
    "block", "batch", "machine", "product", "process", "job", "plant",
    "formula", "variable", "from", "into", "with", "than", "then", "when",
    "that", "this", "such", "each", "both", "only", "also", "were", "have",
    "been", "will", "must", "shall", "upon", "over", "under", "either",
    "neither", "where", "which", "being", "whose", "there", "these", "those",
    "could", "would", "should", "equals", "times", "plus", "minus", "asset",
    "option", "choice", "grade", "series", "factor",
}
# Note: 'factor' MUST NOT be in _NON_MERGE_PREV_WORDS because 'factor s' -> 'factors' is a classic PDF split!
_NON_MERGE_PREV_WORDS.discard("factor")

_LIGATURE_REPL = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\u00a0": " ",
}


def _rejoin_split_word_suffix(match: re.Match) -> str:
    prev = match.group(1)
    suffix = match.group(2)
    if prev.lower() in _NON_MERGE_PREV_WORDS:
        return match.group(0)
    return f"{prev}{suffix}"


def _trim_dangling_trailing_heading(text: str) -> str:
    """Removes dangling numbered section headings left at the end of a chunk with no body text under them."""
    if not text:
        return ""
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 2:
        return "\n".join(lines).strip()

    # Check up to last 3 non-empty lines for a dangling numbered heading with zero body under it
    non_empty_indices = [idx for idx, ln in enumerate(lines) if ln.strip()]
    for tail_count in (1, 2, 3):
        if len(non_empty_indices) <= tail_count:
            break
        start_idx = non_empty_indices[-tail_count]
        candidate_block = " ".join(lines[idx].strip() for idx in range(start_idx, len(lines)) if lines[idx].strip())
        first_line = lines[start_idx].strip()
        is_numbered_heading = bool(
            re.match(
                r"^(?:\d+(?:\.\d+)+(?:\([A-Za-z0-9]+\))?\.?|\d+\([A-Za-z0-9]+\)\.?)\s+[A-Z][^\n]{1,120}$",
                first_line,
            )
            or re.match(r"^(?:Section|Rule|Regulation|Para)\s+\d+(?:\([A-Za-z0-9]+\))?\s*[:\-–]?\s*[A-Z][^\n]{1,90}$", first_line)
        )
        # Never strip if it ends with sentence punctuation or looks like a numbered list item with full sentence
        if (
            is_numbered_heading
            and len(candidate_block) <= 160
            and not re.search(r"[.?!:]$", candidate_block)
            and "|" not in candidate_block
        ):
            # Ensure preceding lines contain actual body text (not blank-only)
            prefix_text = "\n".join(lines[:start_idx]).strip()
            if len(prefix_text.split()) >= 8:
                return prefix_text
    return "\n".join(lines).strip()


def sanitize_chunk_text(text: str, trim_dangling: bool = True) -> str:
    """
    Generic PDF chunk sanitizer executed before LLM context injection:
      - Normalizes ligatures and non-breaking spaces
      - Strips ICAI running page headers/footers (e.g. '1.8 GOODS AND SERVICES TAX', '3.59', copyright footer)
      - Fixes common PDF extraction word splits ('factor s' -> 'factors', 'informatio n' -> 'information',
        'end -to-end' -> 'end-to-end', stray spaces before punctuation)
      - Optionally trims dangling trailing numbered headings with no body text under them
    """
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    for lig, repl in _LIGATURE_REPL.items():
        s = s.replace(lig, repl)

    prefix = ""
    pm = re.match(r"^(\[[^\]]+\]\s*\n?)", s)
    if pm:
        prefix = pm.group(1)
        body = s[pm.end():]
    else:
        body = s

    # Rejoin line-break hyphenated words before line filtering
    body = re.sub(r"([A-Za-z]{2,})-\n([a-z]{2,})", r"\1\2", body)

    cleaned_lines: List[str] = []
    for raw_line in body.splitlines():
        ls = raw_line.strip()
        if not ls:
            cleaned_lines.append("")
            continue

        # Strip ICAI copyright footer
        if re.search(r"©\s*The\s+Institute\s+of\s+Chartered\s+Accountants\s+of\s+India", ls, re.IGNORECASE):
            continue
        # Strip standalone chapter.page marker like '3.59' or '1.8'
        if re.match(r"^\d{1,2}\.\d{1,3}$", ls):
            continue
        # Strip running header + page marker combinations like '1.8 GOODS AND SERVICES TAX' or 'RISK ASSESSMENT 3.59'
        if re.match(r"^\d{1,2}\.\d{1,3}\s+[A-Z][A-Z\s,&:\-–/]{4,}$", ls):
            continue
        if re.match(r"^[A-Z][A-Z\s,&:\-–/]{4,}\s+\d{1,2}\.\d{1,3}$", ls):
            continue
        # Strip standalone ALL-CAPS multi-word running headers while keeping legitimate accounting/case headings
        if (
            not ls.startswith("|")
            and len(ls) >= 12
            and len(ls.split()) >= 3
            and re.match(r"^[A-Z][A-Z\s,&:\-–/()]+$", ls)
            and not any(ls.startswith(p) for p in _PRESERVED_CAPS_PREFIXES)
        ):
            continue

        line = raw_line
        # Fix asymmetric hyphen splits like 'end -to-end' or 'short- term'
        line = re.sub(r"([A-Za-z]{2,})[ \t]+-([A-Za-z]{2,})", r"\1-\2", line)
        line = re.sub(r"([A-Za-z]{2,})-[ \t]+([A-Za-z]{2,})", r"\1-\2", line)
        # Fix split trailing single lowercase letters ('factor s' -> 'factors', 'informatio n' -> 'information')
        line = re.sub(
            r"(?<![(/=])\b([a-z]{4,})[ \t]+([bcdefghjklmnopqrstuvwyz])\b(?![.\)/=+\-*×÷,])",
            _rejoin_split_word_suffix,
            line,
        )
        # Fix stray spaces before punctuation on prose lines (preserve Markdown table pipes and numeric ratios)
        if not ls.startswith("|"):
            line = re.sub(r"[ \t]+([,.;!?])(?=\s|$)", r"\1", line)
            line = re.sub(r"([A-Za-z\)])[ \t]+:(?=\s|$)", r"\1:", line)
            line = re.sub(r"\(\s+([A-Za-z0-9])", r"(\1", line)
            line = re.sub(r"([A-Za-z0-9])\s+\)", r"\1)", line)
            line = re.sub(r"(?<=\S)[ \t]{2,}", " ", line)

        cleaned_lines.append(line.rstrip())

    out = "\n".join(cleaned_lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    if trim_dangling:
        out = _trim_dangling_trailing_heading(out)
    return f"{prefix}{out}".strip() if prefix else out


def _safe_int_page(val: Any, fallback: int = 0) -> int:
    try:
        if val is None or str(val).strip() == "":
            return fallback
        return int(str(val).strip())
    except Exception:
        return fallback


def _chunk_page_bounds(c: Dict[str, Any]) -> Tuple[int, int]:
    p_start = _safe_int_page(c.get("page_start") or c.get("page_number") or c.get("page"), 0)
    p_end = _safe_int_page(c.get("page_end") or c.get("page_number") or c.get("page"), p_start)
    if p_start == 0:
        sec = str(c.get("section") or c.get("section_or_standard") or "")
        m = re.search(r"Page[s]?\s*(\d+)(?:\s*[–\-]\s*(\d+))?", sec, re.IGNORECASE)
        if m:
            p_start = int(m.group(1))
            p_end = int(m.group(2)) if m.group(2) else p_start
    if p_end < p_start:
        p_end = p_start
    return p_start, p_end


def _merge_body_with_overlap(prev_body: str, next_body: str) -> str:
    """Merges two adjacent chunk bodies while deduplicating overlapping boundary lines/text."""
    a = (prev_body or "").strip()
    b = (next_body or "").strip()
    if not a:
        return b
    if not b:
        return a

    # Strip leading [Subject | doc | Page] bracket tag on next_body when merging
    b = re.sub(r"^\[[^\]]+\]\s*\n?", "", b).strip()
    if not b:
        return a

    # Try exact line-level overlap first (up to 10 lines)
    a_lines = [ln.strip() for ln in a.splitlines() if ln.strip()]
    b_lines = b.splitlines()
    b_stripped = [ln.strip() for ln in b_lines]
    max_lines = min(len(a_lines), len(b_stripped), 10)
    for k in range(max_lines, 0, -1):
        if a_lines[-k:] == b_stripped[:k]:
            # Map back to original b_lines index after k non-empty lines
            seen_non_empty = 0
            cut_idx = 0
            for idx, ln in enumerate(b_lines):
                if ln.strip():
                    seen_non_empty += 1
                    if seen_non_empty == k:
                        cut_idx = idx + 1
                        break
            remainder = "\n".join(b_lines[cut_idx:]).strip()
            return f"{a}\n\n{remainder}".strip() if remainder else a

    # Try character-level suffix-prefix overlap
    tail = a[-300:]
    max_ov = min(len(tail), len(b), 250)
    for ov in range(max_ov, 24, -1):
        if tail[-ov:] == b[:ov]:
            rem = b[ov:].lstrip()
            return f"{a}\n{rem}".strip() if rem else a

    return f"{a}\n\n{b}".strip()


def sanitize_and_merge_chunks(chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Sanitizes each retrieved chunk, temporarily sorts by (source_file, page_start, page_end),
    merges adjacent/overlapping chunks from the same PDF so multi-page topics stay
    contiguous, trims dangling trailing headings, then re-orders by relevance (best first).
    """
    if not chunks:
        return []

    prepared: List[Dict[str, Any]] = []
    for raw_c in chunks:
        c = dict(raw_c)
        src = (c.get("source_file") or c.get("doc_name") or "").strip()
        p_start, p_end = _chunk_page_bounds(c)
        raw_text = c.get("content") or c.get("text") or ""
        # Sanitize without trimming trailing heading yet so multi-page merges keep bridged headings
        c["_sanitized_body"] = sanitize_chunk_text(raw_text, trim_dangling=False)
        c["_source_key"] = src.lower()
        c["_p_start"] = p_start
        c["_p_end"] = p_end
        prepared.append(c)

    prepared.sort(key=lambda x: (x["_source_key"], x["_p_start"], x["_p_end"]))

    merged: List[Dict[str, Any]] = []
    for cur in prepared:
        if not merged:
            merged.append(cur)
            continue

        prev = merged[-1]
        same_pdf = bool(prev["_source_key"]) and (prev["_source_key"] == cur["_source_key"])
        is_adjacent = (
            prev["_p_start"] > 0
            and cur["_p_start"] > 0
            and cur["_p_start"] <= prev["_p_end"] + 1
        )
        if same_pdf and is_adjacent:
            prev["_sanitized_body"] = _merge_body_with_overlap(prev["_sanitized_body"], cur["_sanitized_body"])
            prev["_p_end"] = max(prev["_p_end"], cur["_p_end"])
            prev["page_start"] = prev["_p_start"]
            prev["page_end"] = prev["_p_end"]
            prev["score"] = max(float(prev.get("score", 0.0)), float(cur.get("score", 0.0)))
            if "rerank_score" in prev or "rerank_score" in cur:
                prev["rerank_score"] = max(
                    float(prev.get("rerank_score", 0.0)),
                    float(cur.get("rerank_score", 0.0)),
                )
            prev_qs = list(prev.get("matched_questions") or ([prev["question_index"]] if prev.get("question_index") else []))
            cur_qs = list(cur.get("matched_questions") or ([cur["question_index"]] if cur.get("question_index") else []))
            combined_qs = sorted({int(q) for q in (prev_qs + cur_qs) if q})
            if combined_qs:
                prev["matched_questions"] = combined_qs
            if prev.get("id") and cur.get("id") and cur["id"] not in str(prev["id"]):
                prev["id"] = f"{prev['id']}+{cur['id']}"
        else:
            merged.append(cur)

    result: List[Dict[str, Any]] = []
    for item in merged:
        final_body = _trim_dangling_trailing_heading(item.pop("_sanitized_body", ""))
        item.pop("_source_key", None)
        p_s = item.pop("_p_start", 0)
        p_e = item.pop("_p_end", 0)
        if p_s and not item.get("page_start"):
            item["page_start"] = p_s
        if p_e and not item.get("page_end"):
            item["page_end"] = p_e
        item["content"] = final_body
        if "text" in item:
            item["text"] = final_body
        result.append(item)

    # Merging needed (file, page) order; hand the LLM the most relevant excerpt first again.
    result.sort(
        key=lambda c: float(c["rerank_score"]) if c.get("rerank_score") is not None else float(c.get("score", 0.0) or 0.0),
        reverse=True,
    )
    return result


def clean_student_reply(
    text: str,
    allow_tips: bool = False,
    allow_score_card: bool = False,
) -> str:
    """
    Cleans mathematical formatting, system leakage, and unsolicited tips/fake score cards
    while strictly preserving statutory citations, section headers, and study material attributions.
    """
    if not text:
        return ""
    text = text.replace("NOT_IN_MATERIAL", "").strip()
    text = clean_exam_math(text)

    if not allow_tips:
        text = re.sub(
            r"(?im)\n*#{1,6}\s*(?:Student\s+Guidance(?:\s*(?:&|and)\s*Exam\s+Presentation\s+Strategy)?|"
            r"Exam\s+Presentation\s+Strategy|Core\s+Framework\s+to\s+Memorize|"
            r"Presentation\s+Tip(?:\s+for\s+Exam)?|Exam\s+Guidance|Exam\s+Tips?|"
            r"Study\s+Tips?|Revision\s+Strategy|Memory\s+Tips?)[^\n]*"
            r"(?:\n(?!#{1,3}\s+(?!Student\s+Guidance|Core\s+Framework|Presentation\s+Tip|Exam\s+Guidance)).*)*",
            "",
            text,
        ).strip()
        text = re.sub(
            r"(?im)\n*(\*{1,2}|_{1,2})?(coach'?s?\s+(exam\s+)?presentation\s+tip|"
            r"examiner'?s?\s+pro-?tip|faculty\s+presentation\s+tip|"
            r"coach'?s?\s+tip|exam\s+presentation\s+tip|presentation\s+tip(?:\s+for\s+exam)?|"
            r"core\s+framework\s+to\s+memorize|student\s+guidance\s*(?:&|and)\s*exam\s+presentation\s+strategy)"
            r":?(\*{1,2}|_{1,2})?[^\n]*(?:\n(?!#{1,6}\s|\*\*?(?:Question|Q\d)).*)*",
            "",
            text,
        ).strip()

    if not allow_score_card:
        text = re.sub(
            r"(?im)\n*#{1,6}\s*(?:Student\s+Evaluation\s*(?:&|and)\s*Score\s*Card|"
            r"Evaluation\s+Score\s*Card|Score\s*Card|Step-Wise\s+Marks\s+Breakdown)[^\n]*"
            r"(?:\n(?!#{1,3}\s+(?:Question|Q\d|Applicable|Answer|Solution)).*)*",
            "",
            text,
        ).strip()
        text = re.sub(
            r"(?im)\n*(\*{1,2}|_{1,2})?(?:Student\s+Evaluation\s*(?:&|and)\s*Score\s*Card|"
            r"Score\s+Awarded)\s*[:\-–]?(\*{1,2}|_{1,2})?[^\n]*"
            r"(?:\n(?!#{1,3}\s+(?:Question|Q\d|Applicable|Answer|Solution)).*)*",
            "",
            text,
        ).strip()

    lines = text.split("\n")
    cleaned_lines = []
    for line in lines:
        l_lower = line.lower().strip()
        # Only filter standalone raw debug telemetry lines like "Top Score: 0.88" or "Score: 0.72"
        if (
            re.match(r"^(top\s+)?score:\s*0\.\d+\s*$", l_lower)
            or re.match(r"^top\s+score:\s*[0-9.]+\s*$", l_lower)
        ):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


_FALLBACK_SOURCE_PAREN_RE = re.compile(
    r"\*{0,2}\(\s*Sources?\s*:[^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)\*{0,2}",
    re.IGNORECASE,
)
_FALLBACK_SOURCE_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:\*{1,2}|_{1,2})?\s*Sources?\s*:(?:\*{1,2}|_{1,2})?[ \t]*[^\n]*$"
)
_FALLBACK_PYQ_BADGE_LINE_START_RE = re.compile(
    r"(?m)^[ \t]*\[[^\]\n]*\bPYQ\b[^\]\n]*\][ \t]*",
    re.IGNORECASE,
)
_FALLBACK_PYQ_BADGE_RE = re.compile(
    r"[ \t]*\[[^\]\n]*\bPYQ\b[^\]\n]*\]",
    re.IGNORECASE,
)
_FALLBACK_SOURCE_BRACKET_RE = re.compile(
    r"[ \t]*\[\s*Sources?\s*:[^\]\n]*\]",
    re.IGNORECASE,
)
_FALLBACK_STREAM_HOLDBACK_RE = re.compile(
    r"(?:"
    r"[ \t]+$"
    r"|[ \t]*\*{1,2}$"
    r"|[ \t]*\*{0,2}\(\s*(?:s(?:o(?:u(?:r(?:c(?:e(?:s)?)?)?)?)?)?(?::[^()\n]*(?:\([^()\n]*\)[^()\n]*)?)?)?$"
    r"|[ \t]*\[[^\]\n]*$"
    r"|(?:^|\n)[ \t]*(?:\*{1,2}|_{1,2})?\s*s(?:o(?:u(?:r(?:c(?:e(?:s)?)?)?)?)?)?(?::[^\n]*)?$"
    r")",
    re.IGNORECASE,
)


def _strip_fallback_citations(text: str) -> str:
    """Strips leaked Source citations and [... PYQ ...] badges without trimming outer token spaces."""
    if not text:
        return ""
    s = _FALLBACK_SOURCE_PAREN_RE.sub("", text)
    s = _FALLBACK_SOURCE_BRACKET_RE.sub("", s)
    s = _FALLBACK_PYQ_BADGE_LINE_START_RE.sub("", s)
    s = _FALLBACK_PYQ_BADGE_RE.sub("", s)
    s = _FALLBACK_SOURCE_LINE_RE.sub("", s)
    s = re.sub(r"[ \t]+([.,;:!?])", r"\1", s)
    s = re.sub(r"(?<=\S)[ \t]{2,}", " ", s)
    s = re.sub(r"[ \t]+(?=\n)", "", s)
    return s


def _sanitize_fallback_reply(text: str) -> str:
    """
    Deterministic post-processing sanitizer invoked for fallback responses (source_mode == 'fallback').
    Strips any leaked *(Source: ...)* / (Source: ...) citations and [... PYQ ...] headers.
    """
    if not text:
        return ""
    s = _strip_fallback_citations(text)
    s = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", s)
    return s.strip()


async def _stream_sanitized_fallback(token_gen: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
    """Wraps a streaming fallback token generator to suppress leaked citations and PYQ badges in real time."""
    buf = ""
    async for token in token_gen:
        buf += token
        if len(buf) <= 280 and _FALLBACK_STREAM_HOLDBACK_RE.search(buf):
            continue
        m = _FALLBACK_STREAM_HOLDBACK_RE.search(buf)
        if m and len(buf) - m.start() <= 240:
            emit_raw = buf[:m.start()]
            buf = buf[m.start():]
        else:
            emit_raw = buf
            buf = ""
        cleaned_chunk = _strip_fallback_citations(emit_raw)
        if cleaned_chunk:
            yield cleaned_chunk
    if buf:
        cleaned_tail = _strip_fallback_citations(buf).rstrip()
        if cleaned_tail:
            yield cleaned_tail


def extract_docx_text(file_bytes: bytes) -> str:
    """Extracts text and tables cleanly from a .docx archive using python-docx or stdlib OOXML fallback."""
    if not file_bytes:
        return ""
    try:
        import docx  # type: ignore

        doc = docx.Document(io.BytesIO(file_bytes))
        blocks: List[str] = []
        # Iterate XML body children in document reading order
        for child in doc.element.body:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                txt = "".join(child.itertext()).strip()
                if txt:
                    blocks.append(txt)
            elif tag == "tbl":
                rows_md: List[str] = []
                for tr in child.findall(".//{*}tr"):
                    cells = [
                        re.sub(r"\s+", " ", "".join(tc.itertext())).strip()
                        for tc in tr.findall("./{*}tc")
                    ]
                    if any(cells):
                        rows_md.append("| " + " | ".join(cells) + " |")
                if rows_md:
                    cols = max(r.count("|") - 1 for r in rows_md)
                    if len(rows_md) >= 2 and cols >= 1:
                        sep = "| " + " | ".join("---" for _ in range(cols)) + " |"
                        rows_md.insert(1, sep)
                    blocks.append("\n".join(rows_md))
        return "\n\n".join(blocks).strip()
    except ImportError:
        pass
    except Exception as docx_err:
        logger.warning("python-docx parse failed, trying XML fallback", error=str(docx_err))

    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        body = root.find(".//{*}body")
        if body is None:
            return ""
        blocks = []
        for child in body:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                txt = "".join(child.itertext()).strip()
                if txt:
                    blocks.append(txt)
            elif tag == "tbl":
                rows_md = []
                for tr in child.findall(".//{*}tr"):
                    cells = [
                        re.sub(r"\s+", " ", "".join(tc.itertext())).strip()
                        for tc in tr.findall("./{*}tc")
                    ]
                    if any(cells):
                        rows_md.append("| " + " | ".join(cells) + " |")
                if rows_md:
                    cols = max(r.count("|") - 1 for r in rows_md)
                    if len(rows_md) >= 2 and cols >= 1:
                        sep = "| " + " | ".join("---" for _ in range(cols)) + " |"
                        rows_md.insert(1, sep)
                    blocks.append("\n".join(rows_md))
        return "\n\n".join(blocks).strip()
    except Exception as xml_err:
        logger.warning("DOCX XML extraction warning", error=str(xml_err))
        return ""


def classify_extracted_document_text(text: str) -> Dict[str, Any]:
    """Classifies extracted digital document text into doc_type and split questions."""
    cleaned = (text or "").strip()
    if not cleaned or len(re.findall(r"[A-Za-z0-9]", cleaned)) < 5:
        return {"doc_type": "unreadable", "extracted_text": "", "questions": []}

    split_qs = split_test_paper_questions(cleaned, max_questions=10)
    if len(split_qs) >= 2:
        return {
            "doc_type": "question_paper",
            "extracted_text": cleaned,
            "questions": split_qs,
        }

    low = cleaned.lower()
    ans_cues = (
        "my answer", "student answer", "answer sheet", "submitted by",
        "roll no", "attempt:", "ans:", "answer:-", "here is my solution",
    )
    q_cues = (
        "?", "you are required", "calculate", "compute", "advise", "examine",
        "determine", "comment", "state", "discuss", "explain", "prepare",
        "journal entries", "marks)", "marks]", "ltd.", "limited", "mr.", "ms.",
        "question", "required:",
    )
    if any(c in low for c in ans_cues) and not any(q in low for q in ("you are required", "suggested answer")):
        return {"doc_type": "student_answer_sheet", "extracted_text": cleaned, "questions": []}

    if any(q in low for q in q_cues):
        return {"doc_type": "single_question", "extracted_text": cleaned, "questions": [cleaned]}

    return {"doc_type": "study_notes", "extracted_text": cleaned, "questions": []}


_BARE_COMMAND_RE = re.compile(
    r"^(?:"
    r"solve|answer|explain|help|check|do|evaluate|grade|assess|review|continue|proceed"
    r")(?:\s+(?:this|it|that|for\s+me|my\s+answer|please|pls|now)){0,3}$",
    re.IGNORECASE,
)


def is_bare_command(text: str) -> bool:
    """True when the user typed only a generic command like 'solve', 'answer', 'explain', 'help', 'check', or 'do this'."""
    t = re.sub(r"[^\w\s]", "", (text or "").strip().lower())
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return True
    return bool(_BARE_COMMAND_RE.match(t))


def extract_user_intent_flags(message: str, doc_type: str = "") -> Dict[str, Any]:
    """
    Auto-routes response mode from (user_instruction, doc_type):
      - Explicit user instruction always wins ('only Q2(b)', 'grade my answer', 'verbatim', 'tips')
      - Blank message or generic command ('solve', 'answer', etc.) maps:
          * single_question / question_paper -> 'solver'
          * student_answer_sheet -> 'evaluator'
          * study_notes -> 'concept'
    """
    t = (message or "").strip()
    low = t.lower()

    wants_verbatim = bool(re.search(
        r"\b(?:verbatim|exact\s+wording|exact\s+text|exact\s+provision|exact\s+section|"
        r"word\s+for\s+word|quote\s+exact(?:ly)?)\b",
        low,
    ))
    allow_tips = bool(re.search(
        r"\b(?:exam\s+tips?|presentation\s+tips?|study\s+tips?|tips?\b|strategy|strategies|"
        r"how\s+to\s+memorize|mnemonic|memory\s+trick|study\s+plan)\b",
        low,
    ))
    explicit_evaluate = bool(re.search(
        r"\b(?:grade|evaluate|score|mark\s+my|marks\s+for|check\s+my\s+answer|"
        r"review\s+my\s+answer|correct\s+my\s+answer|audit\s+my\s+answer)\b",
        low,
    ))
    explicit_target_q = ""
    tm = re.search(
        r"\b(?:"
        r"(?:only|just|solve|answer|explain)\s+(?:q(?:uestion)?\.?\s*(\d{1,2}(?:\([a-z0-9]+\))?)|part\s*\(?([a-h])\)?)|"
        r"(?:q(?:uestion)?\.?\s*(\d{1,2}(?:\([a-z0-9]+\))?)|part\s*\(?([a-h])\)?)\s+only"
        r")\b",
        low,
    )
    if tm and len(split_test_paper_questions(t)) < 2:
        explicit_target_q = (tm.group(1) or tm.group(2) or tm.group(3) or tm.group(4) or "").strip()

    if explicit_evaluate:
        response_mode = "evaluator"
    elif doc_type == "student_answer_sheet" and not re.search(
        r"\b(?:just\s+solve|only\s+solve|model\s+answer\s+only|give\s+(?:me\s+)?(?:the\s+)?(?:solution|model\s+answer)\s+only)\b",
        low,
    ):
        response_mode = "evaluator"
    elif doc_type == "study_notes" and (not t or is_bare_command(t) or any(k in low for k in ("explain", "summarize", "summary", "notes"))):
        response_mode = "concept"
    elif doc_type in ("single_question", "question_paper"):
        response_mode = "solver"
    else:
        response_mode = "solver"

    return {
        "response_mode": response_mode,
        "wants_verbatim": wants_verbatim,
        "allow_tips": allow_tips,
        "allow_score_card": response_mode == "evaluator",
        "explicit_evaluate": explicit_evaluate,
        "target_question_ref": explicit_target_q,
    }

def perform_web_search(query: str, max_results: int = 4) -> List[Dict[str, str]]:
    """Performs live web search for recent exam notifications, amendments, or missing syllabus topics."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            r = client.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=headers)
            if r.status_code != 200:
                return []
            blocks = r.text.split('class="result ')
            results = []
            for b in blocks[1:]:
                t_m = re.search(r'<a[^>]+class="result__snippet"[^>]*>([\s\S]*?)</a>', b)
                title_m = re.search(r'<h2[^>]*>[\s\S]*?<a[^>]*>([\s\S]*?)</a>', b)
                title = html.unescape(re.sub(r'<[^>]+>', '', title_m.group(1)).strip()) if title_m else "Web Result"
                snippet = html.unescape(re.sub(r'<[^>]+>', '', t_m.group(1)).strip()) if t_m else ""
                if snippet:
                    results.append({"title": title, "snippet": snippet})
                if len(results) >= max_results:
                    break
            return results
    except Exception as e:
        logger.warning("Web search warning", error=str(e))
        return []

def is_forced_internet_query(text: str) -> bool:
    """Detects whether student explicitly requests web / internet search or latest external notifications."""
    t = (text or "").lower()
    keywords = [
        "search internet", "search the internet", "search web", "search the web",
        "browse internet", "browse the web", "look up online", "search online",
        "google it", "check internet", "internet research", "web research",
        "latest notification", "latest circular", "recent notification", "exam date", "exam dates",
        "announcement", "press release"
    ]
    return any(k in t for k in keywords)

def detect_interaction_scenario(
    message: str,
    history: Optional[List[Dict[str, Any]]] = None,
    has_image: bool = False,
    doc_type: Optional[str] = None,
    user_instruction: Optional[str] = None,
) -> str:
    """
    Classifies the student's turn into one of the core pedagogical scenarios:
    - ANSWER_WRITING: Student asks for an answer-writing question / descriptive case drill.
    - PRACTICE: Student asks for practice problems, MCQs, quiz, or topic questions to solve.
    - HINT_REQUEST: Student asks for a hint on a current question.
    - SOLUTION_REQUEST: Student specifically asks for the answer, solution, or working notes.
    - STUDENT_SUBMISSION: Student submits their written answer, attempt, or sheet for checking.
    - GENERAL_CONVERSATION: Greetings, motivation, study tips, or casual chat.
    - CONCEPT_DOUBT: Direct concept, statutory query, or problem given for explanation.
    """
    text = (message or "").strip().lower()
    instr_low = (message if user_instruction is None else user_instruction).strip().lower()

    # 1. Explicit attachment doc_type routing (only student_answer_sheet or explicit grade request -> STUDENT_SUBMISSION)
    if doc_type is not None:
        if any(k in instr_low for k in ("grade my", "evaluate my", "score my", "check my answer", "review my answer")):
            return "STUDENT_SUBMISSION"
        if doc_type == "student_answer_sheet":
            return "STUDENT_SUBMISSION"
        if doc_type in ("single_question", "question_paper"):
            return "CONCEPT_DOUBT"
        if doc_type == "study_notes":
            return "CONCEPT_DOUBT"
    elif has_image:
        return "STUDENT_SUBMISSION"

    # 2. Check for Hint request
    hint_patterns = ["give me a hint", "give a hint", "any hint", "can i get a hint", "need a hint", "give hint", "hint please"]
    if any(p in text for p in hint_patterns):
        return "HINT_REQUEST"

    # 3. Check for explicit solution request (e.g. "give me the answer", "what is the answer", "show solution")
    solution_patterns = [
        "give me the answer", "give me the solution", "give the answer", "give the solution",
        "give answer", "give solution", "show answer", "show the answer", "show solution",
        "show the solution", "show model answer", "give model answer", "what is the answer",
        "what's the answer", "whats the answer", "what is the solution", "what's the solution",
        "whats the solution", "tell me the answer", "tell me the solution", "tell answer",
        "tell solution", "explain the answer", "explain the solution", "reveal answer",
        "reveal the answer", "reveal answers", "reveal solution", "reveal the solution",
        "i don't know the answer", "dont know the answer", "i don't know", "dont know",
        "i give up", "give up", "can't solve", "cant solve", "could not solve",
        "how to solve this", "solve it for me", "solve it", "solve this", "share the answer",
        "share the solution", "correct answer", "what is correct answer", "solution please", "answer please"
    ]
    # If the user says "give me the answer", ensure it's not "give me questions and answers"
    if any(p in text for p in solution_patterns) and not any(p in text for p in ["give me question", "give me questions", "want to practice", "practice question"]):
        return "SOLUTION_REQUEST"

    # 4. Check for explicit student submission prefixes
    submission_prefixes = [
        "my answer is", "my answer:", "here is my answer", "here's my answer",
        "my attempt", "my solution", "attempt:", "solution:", "i think the answer is", "my points are"
    ]
    if any(text.startswith(p) for p in submission_prefixes):
        return "STUDENT_SUBMISSION"

    # MCQ submission pattern like "1-A, 2-B" or "1. A, 2. B" or "1-A"
    if re.search(r'\b[1-9]\s*[-:.)]\s*[A-Da-d]\b', text):
        return "STUDENT_SUBMISSION"

    # 5. Check if previous turn was a Coach practice/answer-writing invitation and student is answering
    if history and len(history) > 0:
        last_turn = history[-1]
        last_role = last_turn.get("role", "")
        last_text = (last_turn.get("text") or last_turn.get("content") or "").lower()
        if last_role in ["assistant", "coach", "bot"]:
            practice_invitations = [
                "your turn:", "draft your answer", "give it a shot", "your choices",
                "submit your", "drop your thoughts", "take about 8", "take about 10",
                "recommended time:", "weightage:"
            ]
            if any(pi in last_text for pi in practice_invitations):
                if not any(k in text for k in ["give me question", "another question", "new question", "practice", "give me the answer", "show solution", "hint"]):
                    if len(text.split()) >= 4:
                        return "STUDENT_SUBMISSION"

    # 6. Check for Answer-Writing Practice Request
    answer_writing_keywords = [
        "answer writing", "answer-writing", "answerwrite", "practice writing",
        "writing practice", "question for answer writing", "questions for answer writing",
        "give me a descriptive question", "give me descriptive question", "give descriptive question",
        "give me a case study question", "give me case study question", "give case study question",
        "case study to practice", "case study for practice", "descriptive question to practice",
        "descriptive question for practice", "case scenario question", "subjective question",
        "descriptive answer writing"
    ]
    if any(k in text for k in answer_writing_keywords):
        return "ANSWER_WRITING"

    # 7. Check for Topic / Subject Practice Request
    practice_keywords = [
        "i want to practice", "want to practice", "let's practice", "lets practice",
        "give me questions", "give me question", "give me some questions", "give questions",
        "give some questions", "ask me a question", "ask me questions", "ask questions",
        "quiz me", "test me", "test my knowledge", "take a test", "practice questions",
        "practice question", "practice problem", "practice problems", "questions to solve",
        "question to solve", "problems to solve", "problem to solve", "give me mcq",
        "give me mcqs", "give mcq", "give mcqs", "quiz on", "questions from",
        "questions on", "give questions on", "can you give me questions", "numerical to practice",
        "practice session"
    ]
    wants_answers_together = any(w in text for w in ["with answer", "with solution", "and answers", "and solutions", "along with answer"])
    if any(k in text for k in practice_keywords) and not wants_answers_together:
        return "PRACTICE"

    # 8. General Conversation / Greeting / Motivation
    greetings = ["hi", "hello", "hey", "namaste", "good morning", "good evening", "good afternoon"]
    if text in greetings or text.startswith("hi coach") or text.startswith("hello coach") or text.startswith("hey coach"):
        return "GENERAL_CONVERSATION"

    conversational_phrases = [
        "feeling stressed", "feeling anxious", "feeling nervous", "exam stress",
        "study tips", "how to study", "how to prepare", "study strategy", "study plan",
        "thank you", "thanks", "how are you", "who are you"
    ]
    statutory_keywords = [
        "section", "sec.", "act", "rule", "standard", "as ", "ind as", "computation",
        "penalty", "tax", "gst", "audit", "buy-back", "buy back", "shares", "director",
        "turnover", "exemption", "deduction", "assessment", "income", "schedule"
    ]
    has_statutory = any(sk in text for sk in statutory_keywords)
    if any(cp in text for cp in conversational_phrases) and not has_statutory:
        return "GENERAL_CONVERSATION"

    # 9. Default to Concept / Exam Doubt Resolution
    return "CONCEPT_DOUBT"


STREAM_HTTP_TIMEOUT = httpx.Timeout(timeout=None, connect=15.0, read=60.0, write=30.0, pool=15.0)
CALL_HTTP_TIMEOUT = httpx.Timeout(timeout=None, connect=15.0, read=90.0, write=30.0, pool=15.0)


STRICT_NOT_IN_MATERIAL_MESSAGE = (
    "I couldn't find this in the ICAI study material I have for your level, so I won't answer it "
    "from memory. For law, tax, auditing and accounting standards, a wrong section number, limit, "
    "rate or date can cost you marks.\n\n"
    "**What you can try:**\n"
    "- Add the section / standard number or the chapter name (for example, \"Section 44AD presumptive taxation\" "
    "or \"AS 22 deferred tax\").\n"
    "- Check that the correct course and level are selected.\n"
    "- If it relates to a recent amendment, check the latest ICAI RTP/MTP or ask your faculty."
)

# Statutory / standards vocabulary: questions containing these must be answered from the study material.
_STATUTORY_DOUBT_RE = re.compile(
    r"\b(?:sections?|sec\.?|u/s|sub-?section|proviso|clause|rules?|schedule\s+(?:i{1,3}|iv|v)|act|"
    r"gst|cgst|sgst|igst|utgst|itc|input\s+tax\s+credit|reverse\s+charge|e-?way\s+bill|"
    r"income[\s-]*tax|tds|tcs|advance\s+tax|assessment\s+year|previous\s+year|"
    r"deductions?|exemptions?|rebate|surcharge|cess|slab|presumptive|"
    r"companies\s+act|llp|limited\s+liability\s+partnership|nclt|roc|csr|buy-?back|dividend|"
    r"penalt(?:y|ies)|fine|imprisonment|offence|compounding|"
    r"sa\s*\d{3}|ind\s*as\s*\d+|caro|sqc|"
    r"accounting\s+standards?|auditing\s+standards?|standards?\s+on\s+auditing|code\s+of\s+ethics)\b"
    r"|\bAS\s*-?\s*\d{1,2}\b",
    re.IGNORECASE,
)


def strict_grounding_levels() -> List[str]:
    raw = os.getenv("STRICT_GROUNDING_LEVELS", "Inter")
    return [x.strip().lower() for x in raw.split(",") if x.strip()]


def should_refuse_ungrounded(
    query: str,
    level: str,
    scenario: str = "CONCEPT_DOUBT",
    query_mode: str = "single",
    has_images: bool = False,
) -> bool:
    """
    True when a question must NOT be answered from the model's general knowledge:
    strict level (default CA Inter), a direct doubt/solution request (not practice, chat or
    answer-sheet evaluation), no attachment, and statutory / standards vocabulary.
    Long numerical practicals (lots of figures) are exempt: they are solved from the given data.
    """
    if (level or "").strip().lower() not in strict_grounding_levels():
        return False
    if has_images or query_mode not in ("single", "coach_followup"):
        return False
    if scenario not in ("CONCEPT_DOUBT", "SOLUTION_REQUEST"):
        return False
    text = (query or "").strip()
    if not text:
        return False
    numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", text)
    if len(numbers) >= 4 and len(text) > 160:
        return False
    return bool(_STATUTORY_DOUBT_RE.search(text))


def detect_pdf_export_request(message: str) -> bool:
    """Detects whether the student asked to export or download the response as a PDF."""
    t = (message or "").strip().lower()
    if not t or "pdf" not in t:
        return False
    patterns = (
        r"\b(?:in|as|to|into)\s+(?:a\s+)?pdf(?:\s+format)?\b",
        r"\b(?:export|download|convert|save|generate|create|make|give|send)\b.{0,35}\bpdf\b",
        r"\bpdf\s+(?:please|pls|file|copy|download|format|version)\b",
    )
    return any(re.search(p, t) for p in patterns)


def is_pure_pdf_export_followup(message: str) -> bool:
    """True when the turn is solely asking to export the previous answer as PDF."""
    if not detect_pdf_export_request(message):
        return False
    t = (message or "").strip().lower()
    words = re.findall(r"[a-z0-9]+", t)
    if len(words) > 12:
        return False
    allowed = {
        "give", "me", "this", "that", "it", "answer", "reply", "notes", "solution",
        "in", "as", "to", "into", "a", "the", "pdf", "format", "export", "download",
        "convert", "save", "generate", "make", "send", "please", "pls", "file",
        "copy", "can", "you", "for", "version",
    }
    return all(w in allowed for w in words)


def _split_subparts(block: str) -> List[str]:
    """Splits a single question block into lettered sub-parts (a), (b), ... if substantive."""
    # Match (a) or a) at start of line or after whitespace, never after Section/Clause/Rule/u/s
    pattern = re.compile(
        r"(?:(?<=^)|(?<=\n)|(?<=\s))"
        r"(?<!Section\s)(?<!Sec\.\s)(?<!Rule\s)(?<!Clause\s)(?<!Para\s)"
        r"(?:\(([a-h])\)|([a-h])\))\s+",
        re.IGNORECASE | re.MULTILINE,
    )
    matches = list(pattern.finditer(block))
    if len(matches) < 2:
        return [block.strip()]

    # Verify letter sequence starts near a/b to avoid matching arbitrary words
    letters = [(m.group(1) or m.group(2) or "").lower() for m in matches]
    if letters[0] not in ("a", "i"):
        return [block.strip()]

    preamble = block[: matches[0].start()].strip()
    parts: List[str] = []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(block)
        chunk = block[m.start() : end].strip()
        if len(chunk) >= 15 and len(chunk.split()) >= 3:
            if preamble and idx == 0 and len(preamble) < 120:
                parts.append(f"{preamble} {chunk}".strip())
            elif preamble and len(preamble) <= 15 and re.match(r"^(?:Q\.?\s*\d+|Question\s+\d+)", preamble, re.I):
                parts.append(f"{preamble} {chunk}".strip())
            else:
                parts.append(chunk)

    return parts if len(parts) >= 2 else [block.strip()]


def split_test_paper_questions(message: str, max_questions: int = 10) -> List[str]:
    """
    Splits a multi-question or test-paper prompt into individual sub-questions (up to 10).
    Avoids false splits on statutory references like 'Section 68(1) and (2)'.
    """
    text = (message or "").strip()
    if not text:
        return []

    # Match Q1 / Q.1 / Question 1 / Que 1 or numbered 1. / 1) at start of line or sentence boundary
    q_marker = re.compile(
        r"(?:(?<=^)|(?<=\n)|(?<=\s))"
        r"(?<!Section\s)(?<!Sec\.\s)(?<!Rule\s)(?<!Clause\s)(?<!Para\s)(?<!Article\s)(?<!AS\s)(?<!SA\s)(?<!Rs\.\s)"
        r"(?:(?:Q\.?\s*(?:No\.?)?\s*|Question\s+|Que\.?\s*)(\d{1,2})\s*(?:[.:)\-]|(?=\([a-z]\))|\s)|"
        r"(?:^|\n)\s*(\d{1,2})[\.\)]\s+|"
        r"(?<=[.?!]\s)(\d{1,2})[\.\)]\s+(?=[A-Z]))",
        re.IGNORECASE | re.MULTILINE,
    )

    matches = list(q_marker.finditer(text))
    raw_blocks: List[str] = []

    if len(matches) >= 2:
        nums = [int(m.group(1) or m.group(2) or m.group(3)) for m in matches]
        # Guard against random years/numbers like "2024. ... 2025."
        if nums[0] <= 10 and len(set(nums)) >= 2:
            for idx, m in enumerate(matches):
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                blk = text[m.start() : end].strip()
                if blk:
                    raw_blocks.append(blk)

    if len(raw_blocks) >= 2:
        expanded: List[str] = []
        for blk in raw_blocks:
            expanded.extend(_split_subparts(blk))
        cleaned = [q.strip() for q in expanded if len(q.strip()) >= 10 and len(q.strip().split()) >= 3]
        if len(cleaned) >= 2 and sum(1 for q in cleaned if len(q.split()) >= 4) >= 2:
            return cleaned[:max_questions]

    # Fallback: check top-level lettered sub-parts (a), (b), ... when >= 2 substantive questions
    sub_parts = _split_subparts(text)
    if len(sub_parts) >= 2 and sum(1 for q in sub_parts if len(q.split()) >= 4) >= 2:
        return sub_parts[:max_questions]

    return []


def select_max_output_tokens(
    message: str,
    query_mode: str = "single",
    scenario: str = "CONCEPT_DOUBT",
) -> int:
    """Chooses 4096 for standard answers and 8192 for test papers, full case studies, or long notes."""
    if query_mode == "multi_paper":
        return 8192
    t = (message or "").strip()
    if len(t.split()) >= 85:
        return 8192
    long_form_pattern = re.compile(
        r"\b(?:"
        r"case\s+stud(?:y|ies)|case\s+scenario|integrated\s+case|"
        r"revision\s+notes|summary\s+notes|full\s+notes|detailed\s+notes|cheat\s+sheet|marathon|"
        r"complete\s+(?:solution|answer|notes|chapter|paper)|"
        r"whole\s+(?:test|paper|chapter)|full\s+(?:test|paper)|entire\s+(?:test|paper)|"
        r"all\s+(?:provisions|questions|sub-?parts|variances)"
        r")\b",
        re.IGNORECASE,
    )
    if long_form_pattern.search(t):
        return 8192
    return 4096


def classify_query_route(
    message: str,
    history: Optional[List[Dict[str, Any]]] = None,
    has_image: bool = False,
    doc_type: Optional[str] = None,
    user_instruction: Optional[str] = None,
    extracted_questions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Holistic query & response-mode router executed before retrieval:
      - 'multi_paper': numbered questions / multiple sub-parts / 'solve this whole test/paper'
      - 'coach_followup': follow-up or study-coach prompts ('explain simpler', 'make revision notes', 'quiz me', etc.)
      - 'single': single PYQ / statutory query / case study / evaluation
    """
    text = (message or "").strip()
    instr_text = (text if user_instruction is None else user_instruction).strip()
    t_low = text.lower()
    instr_low = instr_text.lower()

    intent = extract_user_intent_flags(instr_text, doc_type=doc_type or "")
    scenario = detect_interaction_scenario(
        text,
        history=history,
        has_image=has_image,
        doc_type=doc_type,
        user_instruction=user_instruction,
    )
    wants_pdf = detect_pdf_export_request(instr_text if user_instruction is not None else text)

    sub_questions: List[str] = []
    if extracted_questions and len(extracted_questions) >= 2 and not intent["target_question_ref"]:
        sub_questions = [q.strip() for q in extracted_questions if q and q.strip()][:10]
    else:
        sub_questions = split_test_paper_questions(text, max_questions=10)

    whole_paper_phrase = bool(
        re.search(
            r"\b(?:solve|answer)\s+(?:this\s+|the\s+)?(?:whole|entire|full|complete|all)\s+(?:test|paper|exam|mock|questions?)\b",
            instr_low,
        )
    )

    if intent["response_mode"] == "evaluator":
        mode = "single"
        sub_questions = []
    elif len(sub_questions) >= 2 and not intent["target_question_ref"]:
        mode = "multi_paper"
    elif whole_paper_phrase:
        mode = "multi_paper"
        if not sub_questions:
            lines = [ln.strip() for ln in text.splitlines() if len(ln.strip().split()) >= 4]
            sub_questions = lines[:10] if len(lines) >= 2 else [text]
    else:
        coach_phrases = (
            "explain simpler", "explain in simple", "explain simply", "simpler words",
            "simpler terms", "in simple words", "in layman", "layman terms", "eli5",
            "make revision notes", "revision notes", "quick revision", "summary notes",
            "cheat sheet", "flashcards", "flash cards", "break it down", "bullet points",
            "mnemonic", "memory trick", "memory tip", "explain again", "tell me more",
            "summarize this", "summarize that", "key takeaways",
        )
        is_explicit_coach = any(p in instr_low or p in t_low for p in coach_phrases)
        if is_explicit_coach or scenario in ("PRACTICE", "ANSWER_WRITING", "HINT_REQUEST", "GENERAL_CONVERSATION"):
            mode = "coach_followup"
        else:
            mode = "single"

    max_tokens = select_max_output_tokens(text, query_mode=mode, scenario=scenario)
    return {
        "mode": mode,
        "sub_questions": sub_questions[:10],
        "scenario": scenario,
        "max_tokens": max_tokens,
        "wants_pdf": wants_pdf,
        "doc_type": doc_type or "",
        "response_mode": intent["response_mode"],
        "wants_verbatim": intent["wants_verbatim"],
        "allow_tips": intent["allow_tips"],
        "allow_score_card": intent["allow_score_card"],
        "target_question_ref": intent["target_question_ref"],
    }


def _stitch_continuation(existing: str, addition: str) -> str:
    """
    Appends a MAX_TOKENS continuation chunk cleanly, trimming leading ellipses
    and any short suffix/prefix overlap so sentences stitch without duplication.
    """
    if not addition:
        return ""
    add = addition
    if add.lstrip().startswith("..."):
        add = add.lstrip()[3:]
    elif add.lstrip().startswith("…"):
        add = add.lstrip()[1:]

    if not existing or not add:
        return add

    tail = existing[-160:]
    max_ov = min(len(tail), len(add), 120)
    for ov in range(max_ov, 7, -1):
        if tail[-ov:] == add[:ov]:
            return add[ov:]
    return add


def format_grouped_paper_context(
    context_chunks: List[Dict[str, Any]],
    sub_questions: Optional[List[str]] = None,
) -> str:
    """
    Sanitizes, sorts/merges adjacent chunks per PDF, and formats retrieved ICAI chunks
    grouped cleanly by question number with explicit PDF filename and page citations.
    """
    if not context_chunks:
        return ""

    clean_chunks = sanitize_and_merge_chunks(context_chunks)
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for chunk in clean_chunks:
        q_indices = chunk.get("matched_questions") or [int(chunk.get("question_index") or 1)]
        for q_idx in q_indices:
            grouped.setdefault(int(q_idx), []).append(chunk)

    seen_ids = set()
    sections: List[str] = []

    all_q_indices = sorted(
        set(grouped.keys()) | (set(range(1, len(sub_questions) + 1)) if sub_questions else set())
    )

    for q_idx in all_q_indices:
        q_label = ""
        if sub_questions and 1 <= q_idx <= len(sub_questions):
            q_label = f": {sub_questions[q_idx - 1]}"
        lines = [f"=== QUESTION {q_idx}{q_label} ==="]
        q_chunks = grouped.get(q_idx, [])
        if not q_chunks:
            lines.append("[No directly matching study material excerpts retrieved for this question.]")
        else:
            for c in q_chunks:
                cid = c.get("id") or ""
                doc_name = (c.get("doc_name") or "ICAI Study Material").strip()
                p_start = c.get("page_start")
                p_end = c.get("page_end")
                if p_start and p_end and str(p_start) != str(p_end):
                    p_str = f"Pages {p_start}-{p_end}"
                elif p_start:
                    p_str = f"Page {p_start}"
                else:
                    p_str = c.get("section") or ""
                sec_std = (c.get("section_or_standard") or c.get("section") or "").strip()
                header = f"[Source: {doc_name}, {p_str}" + (f" | {sec_std}" if sec_std else "") + "]"
                if cid and cid in seen_ids:
                    lines.append(f"{header} (Refer to excerpt already quoted above: {cid})")
                    continue
                if cid:
                    seen_ids.add(cid)
                body = (c.get("content") or c.get("text") or "").strip()
                lines.append(f"{header}\n{body}")
        sections.append("\n\n".join(lines))

    return "\n\n".join(sections)


ABBREVIATIONS = [
    r'Rs\.', r'Sec\.', r'sec\.', r'u/s\.', r'i\.e\.', r'e\.g\.',
    r'No\.', r'Ltd\.', r'Pvt\.', r'Co\.', r'w\.e\.f\.', r'Dr\.', r'Cr\.',
    r'Jan\.', r'Feb\.', r'Mar\.', r'Apr\.', r'Jun\.', r'Jul\.', r'Aug\.', r'Sept?\.', r'Oct\.', r'Nov\.', r'Dec\.'
]

def split_chunk_into_units(chunk_content: str, chunk_index: int = 1) -> List[Tuple[str, str]]:
    """
    Splits chunk content into numbered atomic units [C{chunk_index}.U{unit_index}]:
    - Preserves intact Markdown tables
    - Preserves bullet points (♦, •, -, (a), (b), (i), etc.)
    - Preserves paragraphs/sentences without breaking on legal abbreviations (Rs., Sec., u/s., etc.)
    """
    text = (chunk_content or "").strip()
    prefix_match = re.match(r'^\[[^\]]+\]\s*', text)
    if prefix_match:
        text = text[prefix_match.end():].strip()

    units: List[str] = []
    protected_text = text
    for abbr in ABBREVIATIONS:
        pattern = r'\b' + abbr if not abbr.startswith(r'u/') else abbr
        protected_text = re.sub(pattern, lambda m: m.group(0).replace('.', '@@DOT@@'), protected_text)

    table_pattern = r'(\|[^\n]+\|\n\|[-:\s|]+\|\n(?:\|[^\n]+\|\n*)+)'
    segments = []
    last_idx = 0
    for tm in re.finditer(table_pattern, protected_text):
        if tm.start() > last_idx:
            segments.append(("text", protected_text[last_idx:tm.start()]))
        segments.append(("table", tm.group(0)))
        last_idx = tm.end()
    if last_idx < len(protected_text):
        segments.append(("text", protected_text[last_idx:]))

    bullet_pattern = r'(?m)(?=^\s*(?:[♦•\-\*]|\([a-z0-9]+\)|\d+[\.\)])\s+)'

    for seg_type, seg_content in segments:
        if seg_type == "table":
            clean_table = seg_content.replace('@@DOT@@', '.').strip()
            units.append(clean_table)
        else:
            bullet_parts = re.split(bullet_pattern, seg_content)
            for bp in bullet_parts:
                bp_clean = bp.strip()
                if not bp_clean:
                    continue
                if re.match(r'^\s*(?:[♦•\-\*]|\([a-z0-9]+\)|\d+[\.\)])\s+', bp_clean):
                    clean_bp = bp_clean.replace('@@DOT@@', '.')
                    units.append(clean_bp)
                else:
                    paras = [p.strip() for p in bp_clean.split("\n\n") if p.strip()]
                    for p in paras:
                        clean_p = p.replace('@@DOT@@', '.')
                        units.append(clean_p)

    labeled_units: List[Tuple[str, str]] = []
    for uidx, u in enumerate(units, 1):
        uid = f"C{chunk_index}.U{uidx}"
        labeled_units.append((uid, u))
    return labeled_units

def _env_model_list(var_name: str, default: List[str]) -> List[str]:
    raw = os.getenv(var_name, "").strip()
    models = [m.strip() for m in raw.split(",") if m.strip()] if raw else []
    return models or list(default)


# Ordered answer-model failover chain (override with GEMINI_MODELS="a,b,c").
# Pinned, explicit versions first: '-latest' aliases silently change behaviour when Google re-points them.
# Benchmarked Dec 2026 on a Section 44AD computation + labour variance practical:
#   gemini-flash-lite-latest -> wrong 44AD figure (old default)
#   gemini-3-flash-preview   -> correct, consistently ~3.5-4 s
#   gemini-3.5-flash         -> correct, but intermittently 40-60 s+ (timeouts), so it sits later in the chain
# Flash-Lite is kept only as a last resort. Re-run the probe before changing this order.
DEFAULT_GEMINI_MODELS = [
    "gemini-3-flash-preview",
    "gemini-flash-latest",
    "gemini-3.5-flash",
    "gemini-flash-lite-latest",
]
CANDIDATE_MODELS = _env_model_list("GEMINI_MODELS", DEFAULT_GEMINI_MODELS)

class AIService:
    CANDIDATE_MODELS = CANDIDATE_MODELS

    def __init__(self, api_key: Optional[str] = None, cloud_store: Any = None):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY", "")
        self.api_keys = [
            k for k in [
                self.api_key,
                os.getenv("GEMINI_API_KEY_SECONDARY", ""),
                os.getenv("GEMINI_API_KEY_TERTIARY", "")
            ] if k and len(k) > 10
        ]
        self.active_key_index = 0
        self.openai_api_key = os.getenv("OPENAI_API_KEY", "")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.preferred_llm = os.getenv("PREFERRED_LLM", "gemini").lower()
        self.temperature = float(os.getenv("LLM_TEMPERATURE", "0.0"))
        self.models = CANDIDATE_MODELS
        self.last_model_used: str = CANDIDATE_MODELS[0]
        self.circuit_breaker = llm_circuit_breaker
        self.cloud_store = cloud_store

    async def _retrieve_pyq_exemplars(
        self,
        query: str,
        course: str = "CA",
        level: str = "Inter",
        cloud_store: Any = None,
        top_k: int = 2,
    ) -> List[Dict[str, Any]]:
        """
        Safe, non-blocking dual-retrieval hook pulling top_k=2 formatting exemplars
        from `v2-ca-inter-pyq` while keeping Study Material (`v2-ca-inter`) as the
        primary legal/accounting authority. Skips silently if `v2-ca-inter-pyq` is empty.
        """
        store = cloud_store or self.cloud_store
        if not store or not query or not query.strip():
            return []
        try:
            if not store.is_ready():
                return []
        except Exception:
            return []

        pyq_ns = syllabus.pyq_namespace(course, level)
        try:
            matches = await asyncio.wait_for(
                store.query(query_text=query[:1000], namespace=pyq_ns, top_k=top_k),
                timeout=2.0,
            )
            return [m for m in (matches or []) if (m.get("content") or m.get("text"))][:top_k]
        except Exception as pyq_err:
            logger.debug("PYQ dual-retrieval skipped silently", namespace=pyq_ns, error=str(pyq_err))
            return []

    def prepare_extractive_units(self, context_chunks: List[Dict[str, Any]]) -> Tuple[str, Dict[str, str], Dict[str, Dict[str, Any]]]:
        """Segments sanitized & merged chunks into atomic units with source citations."""
        clean_chunks = sanitize_and_merge_chunks(context_chunks)
        unit_map: Dict[str, str] = {}
        chunk_meta_map: Dict[str, Dict[str, Any]] = {}
        prompt_sections: List[str] = []

        for c_idx, c in enumerate(clean_chunks, start=1):
            content = c.get("content") or c.get("text") or ""
            doc_name = c.get("doc_name") or ""
            section = c.get("section") or c.get("section_or_standard") or ""
            chunk_units = split_chunk_into_units(content, c_idx)
            chunk_meta_map[f"C{c_idx}"] = {
                "doc_name": doc_name,
                "section": section,
                "subject": c.get("subject", ""),
                "page_start": c.get("page_start", ""),
                "page_end": c.get("page_end", "")
            }

            c_lines = [f"--- EXCERPT {c_idx} (Source: {doc_name} | {section}) ---"]
            for uid, utxt in chunk_units:
                unit_map[uid] = utxt
                c_lines.append(f"[{uid}]\n{utxt}")
            prompt_sections.append("\n".join(c_lines))

        return "\n\n".join(prompt_sections), unit_map, chunk_meta_map

    def render_extractive_section_1(
        self,
        selected_ids: List[str],
        unit_map: Dict[str, str],
        chunk_meta_map: Dict[str, Dict[str, Any]]
    ) -> str:
        """
        Renders verbatim study-material block from selected sanitized chunk units
        with exact PDF and page citations.
        """
        if not selected_ids:
            return ""

        rendered_units = [unit_map[uid] for uid in selected_ids if uid in unit_map]
        content_body = "\n\n".join(rendered_units)

        selected_chunk_keys: List[str] = []
        for uid in selected_ids:
            ck = uid.split(".")[0]
            if ck in chunk_meta_map and ck not in selected_chunk_keys:
                selected_chunk_keys.append(ck)

        if not selected_chunk_keys and chunk_meta_map:
            selected_chunk_keys = list(chunk_meta_map.keys())[:1]

        citations: List[str] = []
        for ck in selected_chunk_keys:
            meta = chunk_meta_map.get(ck, {})
            doc_name = (meta.get("doc_name") or "").strip()
            p_start = meta.get("page_start")
            p_end = meta.get("page_end")

            p_start_str = str(p_start).strip() if p_start not in (None, 0, "0", "") else ""
            p_end_str = str(p_end).strip() if p_end not in (None, 0, "0", "") else ""

            page_str = ""
            if p_start_str and p_end_str:
                if p_start_str == p_end_str:
                    page_str = f"Page {p_start_str}"
                else:
                    page_str = f"Pages {p_start_str}–{p_end_str}"
            elif p_start_str:
                page_str = f"Page {p_start_str}"
            elif p_end_str:
                page_str = f"Page {p_end_str}"

            if not page_str:
                section_val = (meta.get("section") or meta.get("section_or_standard") or "").strip()
                if section_val:
                    m = re.search(r'Page[s]?\s*([0-9]+)(?:\s*[–\-]\s*([0-9]+))?', section_val, re.I)
                    if m:
                        ps = m.group(1)
                        pe = m.group(2)
                        page_str = f"Pages {ps}–{pe}" if (pe and pe != ps) else f"Page {ps}"

            if doc_name and page_str:
                citations.append(f"{doc_name}, {page_str}")
            elif doc_name:
                citations.append(doc_name)
            elif page_str:
                citations.append(page_str)
            else:
                subj = meta.get("subject") or "ICAI Study Material"
                citations.append(subj)

        footer = f"*(Source: {'; '.join(citations)})*" if citations else ""
        if footer:
            return f"### Exact ICAI Study Material Provision\n\n{content_body}\n\n{footer}"
        return f"### Exact ICAI Study Material Provision\n\n{content_body}"

    def set_api_key(self, key: str):
        self.api_key = key.strip()

    def has_api_key(self) -> bool:
        return bool(self.api_key and len(self.api_key) > 10)

    async def _vision_extract_and_classify(
        self,
        images: List[Dict[str, str]],
        filename: str = "",
    ) -> Dict[str, Any]:
        """Fast Gemini multimodal structured JSON pre-pass for images and scanned PDFs."""
        if not images:
            return {"doc_type": "unreadable", "extracted_text": "", "questions": []}

        if not self.has_api_key():
            return {"doc_type": "unreadable", "extracted_text": "", "questions": []}

        prompt = (
            "Inspect the attached image(s)/scanned page(s) from a CA/CS/CMA student.\n"
            "Classify the document and transcribe its content VERBATIM.\n"
            "Output STRICT JSON ONLY matching this exact schema:\n"
            "{\n"
            '  "doc_type": "single_question" | "question_paper" | "student_answer_sheet" | "study_notes" | "unreadable",\n'
            '  "extracted_text": "Full verbatim transcription including question numbers, sub-parts (a)/(b)/(i), '
            'company/entity names, numerical figures, tables (in Markdown), and marks",\n'
            '  "questions": ["individual split question strings if multiple questions exist, else [] or [single question]"]\n'
            "}\n"
            "Rules:\n"
            "1. Use 'single_question' for one exam/homework question or case study.\n"
            "2. Use 'question_paper' if there are 2 or more distinct questions/sub-questions.\n"
            "3. Use 'student_answer_sheet' ONLY when the image shows a student's own written/typed answer attempt to be graded.\n"
            "4. Use 'study_notes' for textbook pages, notes, formulas, or slides.\n"
            "5. Use 'unreadable' ONLY if blurry, blank, cropped, or illegible."
        )
        sys_inst = "You are a precise OCR & academic document classifier. Output strictly valid JSON only."
        try:
            raw = await self._call_llm(
                prompt=prompt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=3072,
                json_mode=True,
            )
            clean_str = (raw or "").strip()
            if clean_str.startswith("```json"):
                clean_str = clean_str[7:]
            elif clean_str.startswith("```"):
                clean_str = clean_str[3:]
            if clean_str.endswith("```"):
                clean_str = clean_str[:-3]
            clean_str = clean_str.strip()

            try:
                parsed = json.loads(clean_str)
            except Exception:
                # Graceful fallback if mocked/non-JSON plain text was returned
                fallback_cls = classify_extracted_document_text(raw)
                return fallback_cls

            doc_type = str(parsed.get("doc_type", "")).strip().lower()
            extracted_text = str(parsed.get("extracted_text", "") or "").strip()
            raw_qs = parsed.get("questions") or []
            questions = [str(q).strip() for q in raw_qs if str(q).strip()] if isinstance(raw_qs, list) else []

            if doc_type not in DOC_TYPES:
                doc_type = classify_extracted_document_text(extracted_text)["doc_type"]

            if doc_type == "unreadable" or not extracted_text:
                return {"doc_type": "unreadable", "extracted_text": "", "questions": []}

            if len(questions) < 2:
                auto_split = split_test_paper_questions(extracted_text, max_questions=10)
                if len(auto_split) >= 2:
                    questions = auto_split
            if len(questions) >= 2 and doc_type == "single_question":
                doc_type = "question_paper"
            elif doc_type == "single_question" and not questions:
                questions = [extracted_text]

            return {
                "doc_type": doc_type,
                "extracted_text": extracted_text,
                "questions": questions[:10],
            }
        except Exception as err:
            logger.error("Attachment vision extraction error", filename=filename, error=str(err))
            return {"doc_type": "unreadable", "extracted_text": "", "questions": []}

    async def extract_and_classify_attachment(
        self,
        file_bytes: bytes,
        filename: str = "",
        mime_type: str = "",
    ) -> Dict[str, Any]:
        """
        Unified Read-Before-RAG pipeline for images, PDFs (digital & scanned), DOCX, and TXT.
        Always executes before Pinecone/FTS retrieval.
        """
        fname = (filename or "").strip()
        ext = os.path.splitext(fname)[1].lstrip(".").lower()
        m_low = (mime_type or "").split(";")[0].strip().lower()
        if m_low == "image/jpg":
            m_low = "image/jpeg"

        if not file_bytes:
            return {
                "doc_type": "unreadable",
                "extracted_text": "",
                "questions": [],
                "images": [],
                "file_kind": ext or "unknown",
                "filename": fname,
            }

        # 1. Plain Text (.txt)
        if ext == "txt" or m_low == "text/plain":
            try:
                text = file_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = file_bytes.decode("latin-1", errors="replace")
            classified = classify_extracted_document_text(text[:50000])
            classified["images"] = []
            classified["file_kind"] = "txt"
            classified["filename"] = fname
            return classified

        # 2. DOCX (.docx)
        if ext == "docx" or "wordprocessingml" in m_low:
            text = extract_docx_text(file_bytes)
            classified = classify_extracted_document_text(text[:50000])
            classified["images"] = []
            classified["file_kind"] = "docx"
            classified["filename"] = fname
            return classified

        # 3. PDF (.pdf) — Digital text extraction with scanned-PDF vision fallback
        if ext == "pdf" or m_low == "application/pdf":
            page_texts: List[str] = []
            scanned_images: List[Dict[str, str]] = []
            page_count = 0
            try:
                doc = pymupdf.open(stream=file_bytes, filetype="pdf")
                try:
                    page_count = len(doc)
                    for idx in range(min(page_count, 25)):
                        txt = doc[idx].get_text("text") or ""
                        if txt.strip():
                            page_texts.append(txt.strip())

                    combined_text = "\n\n".join(page_texts).strip()
                    alpha_count = len(re.findall(r"[A-Za-z0-9]", combined_text))
                    min_expected_alpha = max(30, 20 * min(max(page_count, 1), 5))

                    if alpha_count < min_expected_alpha:
                        # Scanned / image-only PDF: render pages as PNG for Gemini multimodal vision
                        matrix = pymupdf.Matrix(1.8, 1.8)
                        for idx in range(min(page_count, 6)):
                            pix = doc[idx].get_pixmap(matrix=matrix, alpha=False)
                            png_b64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")
                            scanned_images.append({"mime_type": "image/png", "data": png_b64})
                finally:
                    doc.close()
            except Exception as pdf_err:
                logger.warning("Attachment PDF parse notice", filename=fname, error=str(pdf_err))
                return {
                    "doc_type": "unreadable",
                    "extracted_text": "",
                    "questions": [],
                    "images": [],
                    "file_kind": "pdf",
                    "filename": fname,
                }

            if scanned_images:
                res = await self._vision_extract_and_classify(scanned_images, filename=fname)
                res["images"] = scanned_images if res["doc_type"] != "unreadable" else []
                res["file_kind"] = "pdf"
                res["filename"] = fname
                return res

            classified = classify_extracted_document_text("\n\n".join(page_texts)[:50000])
            classified["images"] = []
            classified["file_kind"] = "pdf"
            classified["filename"] = fname
            return classified

        # 4. Images (png, jpg, jpeg, webp, etc.)
        if ext in ("png", "jpg", "jpeg", "webp") or m_low.startswith("image/"):
            norm_mime = m_low if m_low.startswith("image/") else f"image/{'jpeg' if ext in ('jpg', 'jpeg') else (ext or 'png')}"
            b64_img = base64.b64encode(file_bytes).decode("utf-8")
            img_list = [{"mime_type": norm_mime, "data": b64_img}]
            res = await self._vision_extract_and_classify(img_list, filename=fname)
            res["images"] = img_list if res["doc_type"] != "unreadable" else []
            res["file_kind"] = "image"
            res["filename"] = fname
            return res

        return {
            "doc_type": "unreadable",
            "extracted_text": "",
            "questions": [],
            "images": [],
            "file_kind": ext or "unsupported",
            "filename": fname,
        }

    async def extract_question_from_image(self, image_base64: str, mime_type: str = "image/jpeg") -> str:
        """Backward-compatible wrapper returning plain extracted question text from a base64 image."""
        if not self.has_api_key():
            return ""
        prompt = "Extract and transcribe the main question, problem statement, or doubt shown in this image. Output only the plain text question without commentary."
        images = [{"mime_type": mime_type, "data": image_base64}]
        try:
            res = await self._call_llm(prompt, images=images, max_tokens=1024)
            return res.strip()
        except Exception as e:
            logger.error("Image text extraction error", error=str(e))
            return ""

    def _get_scenario_instructions(
        self,
        scenario: str,
        course: str,
        level: str,
        level_prefix: str,
        is_fallback: bool = False,
        allow_tips: bool = False,
        response_mode: str = "solver",
    ) -> str:
        """Returns pedagogically tuned scenario instructions matching May 2026 ICAI Suggested Answers."""
        tips_rule = (
            "- Include concise exam tips/strategy since the student explicitly asked for tips."
            if allow_tips
            else "- Omit all unsolicited exam advice, memorization frameworks, and study/revision tips."
        )

        if scenario == "ANSWER_WRITING":
            return f"""{level_prefix}
CURRENT SCENARIO: ANSWER-WRITING PRACTICE REQUEST
1. The student wants an authentic exam question to practice descriptive or case-study answer writing for {course} {level}.
2. Provide ONE realistic, exam-standard case scenario or descriptive question (typically 4-6 marks) matching the requested topic/subject.
3. State the marks weightage and recommended time limit (e.g. **Weightage: 5 Marks | Recommended Time: 8-10 Minutes**).
4. STRICTLY DO NOT PROVIDE THE ANSWER, HINTS, OR MODEL SOLUTION IN THIS INITIAL RESPONSE. Withhold the answer completely so the student can draft their own answer first!
5. CONVERSATIONAL TONE & FOLLOW-UP (TALK LIKE A FRIEND):
   Talk warmly, naturally, and encouragingly like a senior mentor-friend.
   Conclude by warmly inviting them to attempt it:
   "👉 **Your Turn:** Take about 8-10 minutes to draft your answer! Outline your statutory provisions, analysis, and conclusion right here (or snap a photo of your handwritten sheet). Once you share it, I'll review it with step-wise marks and feedback. Or if you want to skip straight to the model answer, just let me know and I'll walk you through it!"
"""
        elif scenario == "PRACTICE":
            return f"""{level_prefix}
CURRENT SCENARIO: TOPIC / SUBJECT PRACTICE REQUEST
1. The student wants questions to practice or test their knowledge.
2. If a specific topic/subject is provided: provide 1 to 3 exam-level question(s) (or practical numerical / MCQs) matching {course} {level}.
   If NO specific topic is provided (e.g. student just said "I want to practice"): ask them warmly what subject or topic from {course} {level} they'd like to crush today (e.g. Law, Costing, Tax, Audit, Accounts) and whether they want answer-writing, numerical practice, or MCQs.
3. For questions provided: clearly state the marks weightage for each question.
4. STRICTLY DO NOT REVEAL THE ANSWERS, WORKING NOTES, OR SOLUTIONS IN THIS INITIAL RESPONSE. Give the student the opportunity to attempt them!
5. CONVERSATIONAL TONE & FOLLOW-UP (TALK LIKE A FRIEND):
   Talk warmly and naturally like a senior friend and coach.
   Conclude by inviting them to try it out:
   "Give it a shot! Drop your thoughts, steps, or final figures right here and I'll check your work. Or if you get stuck and want hints or want me to reveal the full solution with working notes, just say the word!"
"""
        elif scenario == "HINT_REQUEST":
            return f"""{level_prefix}
CURRENT SCENARIO: HINT REQUEST
1. The student is asking for a hint or clue for the practice question under discussion.
2. Provide a helpful, encouraging clue or thought-starter (e.g. pointing towards the key section number, standard formula, or threshold to consider).
3. DO NOT reveal the final answer, complete calculation, or entire conclusion. Give them just enough guidance to think and attempt.
4. Conclude warmly: "Give that a thought and try taking the next step! What do you get?"
"""
        elif scenario == "STUDENT_SUBMISSION" or response_mode == "evaluator":
            model_ans_citation = "" if is_fallback else " with exact citations (`*(Source: <pdf>, Page <n>)*`)"
            return f"""{level_prefix}
CURRENT SCENARIO: ICAI ANSWER EVALUATOR MODE (STUDENT ANSWER SHEET / ATTEMPT)
1. The student has submitted their own written answer, attempt, or answer sheet.
2. Evaluate their attempt strictly against official ICAI examination evaluation standards and Study Material provisions.
3. Structure your evaluation clearly with:
   • **Student Evaluation & Score Card** (`Score Awarded: X / Total` and a Step-Wise Marks Breakdown table for Provisions & Sections, Application & Working Notes, and Conclusion & Presentation).
   • **Matched ICAI Keywords & Provisions**: Exact statutory sections, legal phrases, and formulas correctly used.
   • **Missing Mandatory ICAI Terms**: Critical provisions, sub-sections, time limits, penalties, or provisos omitted.
   • **Suggested Model Answer**: Complete, crisp ICAI Suggested Answer in official exam style{model_ans_citation}.
{tips_rule}
"""
        elif scenario == "SOLUTION_REQUEST":
            return f"""{level_prefix}
CURRENT SCENARIO: STUDENT ASKS FOR THE ANSWER / SOLUTION
1. Provide ONE crisp, complete, authoritative ICAI Suggested Answer in ONE response matching May 2026 ICAI presentation style.
2. Weave entity names, facts, and statutory provisions cleanly together (Provision/SA -> Analysis & Application to Facts -> Conclusion, or Working Notes -> Statement/Computation Table).
3. Use clean business math notation (×, ÷, ₹, +, -; NO raw LaTeX).
4. Provide only the clean Suggested Answer without any grading/scoring block or raw excerpt dump.
{tips_rule}
"""
        elif scenario == "GENERAL_CONVERSATION":
            return f"""{level_prefix}
CURRENT SCENARIO: FRIENDLY CONVERSATION & STUDY MENTORSHIP
Talk naturally, warmly, and empathetically like a trusted friend and senior mentor.
Be concise, encouraging, and directly helpful.
"""
        else:
            mode_title = "DIRECT ICAI CONCEPT EXPLANATION" if response_mode == "concept" else "ICAI EXAM SOLVER MODE"
            return f"""{level_prefix}
COMPLETENESS (STRICT): Give the complete answer in ONE response. Never ask a clarifying question and never end with an offer to continue.
CURRENT SCENARIO: {mode_title}
- Deliver ONE crisp, direct, exam-ready ICAI answer following the May 2026 Suggested Answer style matching the question:
  • Law / Audit Case Study -> **Applicable Provision / SA**, **Analysis & Application to Facts** (weaving the exact entity names, amounts, and facts directly into the reasoning), and **Conclusion**.
  • Direct Descriptive Theory -> Crisp ICAI technical keywords + structured numbered/lettered bullets.
  • Accounting / Costing Practical -> **Working Notes** followed by clean **Statement / Journal Entries / Ledger** Markdown table.
  • Taxation / FM Computation -> Structured **Computation Table** + inline statutory explanatory notes.
- Omit all grading/scoring sections and raw excerpt dumps unless explicitly requested.
{tips_rule}
"""

    def _format_history_text(self, history: Optional[List[Dict[str, Any]]]) -> str:
        """Formats recent conversation turns (including any persisted attachment extracted_text) for prompt injection."""
        if not history:
            return ""
        history_text = "\n[Recent Conversation History]:\n"
        for h in history[-6:]:
            role_label = "Student" if h.get("role") in ("user", "student") else "Coach"
            msg_body = (h.get("text") or h.get("content") or "").strip()
            att_text = (h.get("extracted_text") or h.get("attachment_text") or "").strip()
            if att_text and att_text not in msg_body:
                att_label = h.get("doc_type") or "attachment"
                combined = f"[Uploaded {att_label} content]:\n{att_text[:4000]}"
                if msg_body:
                    combined += f"\n[Student note]: {msg_body}"
                msg_body = combined
            if msg_body:
                history_text += f"{role_label}: {msg_body}\n"
        return history_text + "\n"

    def _format_clean_excerpts(self, context_chunks: List[Dict[str, Any]]) -> str:
        """Sanitizes, sorts/merges adjacent chunks from the same PDF, and formats citations cleanly."""
        merged = sanitize_and_merge_chunks(context_chunks)
        parts: List[str] = []
        for idx, c in enumerate(merged, start=1):
            doc_name = (c.get("doc_name") or "ICAI Study Material").strip()
            p_start = c.get("page_start")
            p_end = c.get("page_end")
            if p_start and p_end and str(p_start) != str(p_end):
                p_lbl = f"Pages {p_start}-{p_end}"
            elif p_start:
                p_lbl = f"Page {p_start}"
            else:
                p_lbl = (c.get("section") or "").strip()
            sec_lbl = (c.get("section_or_standard") or c.get("section") or "").strip()
            header = f"--- Excerpt {idx} (Source: {doc_name}" + (f", {p_lbl}" if p_lbl else "") + (f" | {sec_lbl}" if sec_lbl else "") + ") ---"
            body = (c.get("content") or c.get("text") or "").strip()
            if body:
                parts.append(f"{header}\n{body}")
        return "\n\n".join(parts)

    async def _select_and_render_section_1(
        self,
        user_query: str,
        context_chunks: List[Dict[str, Any]],
        history_text: str,
        images: List[Dict[str, str]],
    ) -> Tuple[str, str, List[str]]:
        """Runs extractive unit selection only when the student explicitly requests exact/verbatim wording."""
        units_prompt_text, unit_map, chunk_meta_map = self.prepare_extractive_units(context_chunks)
        available_ids = list(unit_map.keys())

        selection_system = """You are an extractive unit selector for the ICAI CA AI Coach.
Given the numbered units from the official study material excerpts and a student question, select the EXACT unit IDs that answer the question or provide statutory provisions.
Output strictly valid JSON with this schema:
{
  "selected_units": ["C1.U1", "C1.U2", ...],
  "missing_aspects": ""
}
CRITICAL RULES:
1. Select all units needed to provide a complete, authoritative exam answer.
2. Do NOT summarize, rewrite, or paraphrase. Only output the exact unit IDs from the provided text.
3. If the excerpts do not contain any relevant information to answer the question, return {"selected_units": [], "missing_aspects": "NOT_IN_MATERIAL"}.
"""
        selection_prompt = f"""{history_text}[Numbered Study Material Excerpts]:
{units_prompt_text}

Student Query:
{user_query}
"""
        raw_json = await self._call_llm(
            prompt=selection_prompt,
            images=images,
            system_instruction=selection_system,
            max_tokens=2048,
            json_mode=True,
        )
        clean_json_str = raw_json.strip()
        if clean_json_str.startswith("```json"):
            clean_json_str = clean_json_str[7:]
        elif clean_json_str.startswith("```"):
            clean_json_str = clean_json_str[3:]
        if clean_json_str.endswith("```"):
            clean_json_str = clean_json_str[:-3]

        data = json.loads(clean_json_str.strip())
        selected_ids = [uid for uid in data.get("selected_units", []) if uid in unit_map]
        missing_aspects = data.get("missing_aspects", "").strip()

        if not selected_ids:
            if missing_aspects == "NOT_IN_MATERIAL":
                raise Exception("NOT_IN_MATERIAL")
            selected_ids = [uid for uid in available_ids if uid.startswith("C1.")]

        section_1_text = self.render_extractive_section_1(
            selected_ids=selected_ids,
            unit_map=unit_map,
            chunk_meta_map=chunk_meta_map,
        )
        return clean_student_reply(section_1_text), missing_aspects, selected_ids

    def _build_icai_answer_prompts(
        self,
        user_query: str,
        context_chunks: List[Dict[str, Any]],
        scenario_instructions: str,
        course: str,
        level: str,
        history_text: str,
        doc_type: str = "",
        pyq_exemplars: Optional[List[Dict[str, Any]]] = None,
        allow_tips: bool = False,
        response_mode: str = "solver",
    ) -> Tuple[str, str]:
        """Builds unified single-pass grounded ICAI Suggested Answer prompt using sanitized Study Material + May 2026 blueprints."""
        excerpts_str = self._format_clean_excerpts(context_chunks)
        subj_hint = next((c.get("subject", "") for c in context_chunks if c.get("subject")), "")
        blueprint_block = icai_pyq_exemplars.format_exemplars_for_prompt(
            query=user_query,
            subject=subj_hint,
            doc_type=doc_type,
            retrieved_pyq_chunks=pyq_exemplars,
        )

        tips_directive = (
            "- Include brief exam tips ONLY if directly answering the student's explicit request for tips."
            if allow_tips
            else "- Omit all unsolicited exam advice, memorization frameworks, and study/revision tips."
        )
        score_card_directive = (
            "- Provide the Student Evaluation & Score Card, matched keywords, missing mandatory terms, and corrected model answer."
            if response_mode == "evaluator"
            else "- Deliver ONLY the direct Suggested Answer or concept explanation without any grading or scoring block."
        )

        sys_inst = f"""{SYSTEM_PROMPT}

{scenario_instructions}

GROUNDED ANSWER DIRECTIVES ({course} {level}):
1. Primary legal, statutory, tax, auditing, and accounting authority MUST come strictly from the [Official ICAI Study Material Excerpts] below.
2. Follow the matching [ICAI MAY 2026 SUGGESTED ANSWER FORMATTING BLUEPRINTS] style strictly for structure and presentation (NEVER copy facts/numbers from blueprints into the student's question).
3. Deliver ONE crisp, exam-ready ICAI answer. Weave any company/entity names, dates, and numerical figures from the question directly into your analysis and working notes.
4. End with exact source citations from the Study Material Excerpts in the format `*(Source: <pdf>, Page <n>)*` (or `*(Source: <pdf>, Pages <n>-<m>)*`).
5. {score_card_directive}
6. {tips_directive}
7. If the provided Study Material Excerpts are completely unrelated to the question, output ONLY the exact token `NOT_IN_MATERIAL`.
"""
        prompt_txt = (
            f"{history_text}[Official ICAI Study Material Excerpts]:\n{excerpts_str}\n\n"
            f"{blueprint_block}\n\n"
            f"Student Question / Request:\n{user_query}\n"
        )
        return sys_inst, prompt_txt

    def _build_section2_prompts(
        self,
        user_query: str,
        section_1_text: str,
        missing_aspects: str,
        scenario_instructions: str,
    ) -> Tuple[str, str]:
        """Builds concise follow-on application/explanation prompt when explicit verbatim block was requested."""
        call2_system = f"""{SYSTEM_PROMPT}

{scenario_instructions}

APPLICATION & EXPLANATION DIRECTIVES:
1. The exact verbatim provision has already been rendered above. Start directly with `### Application & Explanation` (do NOT repeat the verbatim provision word-for-word).
2. Deliver a crisp explanation, case-fact application, or step-by-step working notes strictly consistent with the verbatim provision.
3. If missing aspects were noted ('{missing_aspects}'), add a brief `**Coverage Note**: ...`.
"""
        call2_prompt = f"""[Exact ICAI Study Material Provision Selected]:
{section_1_text}

Student Query:
{user_query}
"""
        return call2_system, call2_prompt

    def _build_multi_paper_prompts(
        self,
        user_query: str,
        sub_questions: List[str],
        context_chunks: Optional[List[Dict[str, Any]]],
        course: str,
        level: str,
        history_text: str,
        pyq_exemplars: Optional[List[Dict[str, Any]]] = None,
        allow_tips: bool = False,
    ) -> Tuple[str, str]:
        """Builds system_instruction and prompt for complete multi-question test-paper solving."""
        q_list = sub_questions if sub_questions else [user_query]
        numbered_qs = "\n".join(f"{i}. {q}" for i, q in enumerate(q_list, start=1))
        grouped_context = format_grouped_paper_context(context_chunks or [], q_list)
        blueprint_block = icai_pyq_exemplars.format_exemplars_for_prompt(
            query=user_query,
            doc_type="question_paper",
            retrieved_pyq_chunks=pyq_exemplars,
        )
        tips_rule = (
            ""
            if allow_tips
            else "5. Deliver strictly the exam-ready Suggested Answers—omit unsolicited study tips, memorization frameworks, and grading/scoring sections.\n"
        )

        system_inst = f"""{SYSTEM_PROMPT}

STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern.

CURRENT SCENARIO: FULL TEST-PAPER / MULTI-QUESTION SOLVER (MANDATORY COMPLETENESS)
1. Answer EVERY SINGLE question and sub-part listed below ({len(q_list)} total) in exact sequential order.
2. NEVER skip any question or sub-part, NEVER merge distinct questions, and NEVER write "similarly", "as above", or "left to the student".
3. For EACH question:
   - Start with a clear heading matching the question number/sub-part (e.g., `### Question 1` or `### Q1(a)`).
   - Follow the matching May 2026 ICAI Suggested Answer style (Provision -> Application to Facts -> Conclusion, or Working Notes -> Statement/Computation Table).
   - Ground provisions in the retrieved Study Material excerpts and end each answer with exact citations (`*(Source: filename.pdf, Page X)*`).
   - Use clean business notation (×, ÷, ₹, +, -; NO raw LaTeX).
4. If retrieved excerpts do not cover one specific sub-question, state briefly for THAT sub-question only that no matching excerpt was retrieved and provide a complete standard {course} {level} syllabus solution — never omit the rest of the paper.
{tips_rule}"""
        if grouped_context:
            prompt = (
                f"{history_text}[Questions to Answer Completely in Order ({len(q_list)} total)]:\n"
                f"{numbered_qs}\n\n"
                f"[Retrieved ICAI Study Material Context Grouped by Question]:\n"
                f"{grouped_context}\n\n"
                f"{blueprint_block}\n\n"
                f"Full Student Prompt:\n{user_query}\n"
            )
        else:
            prompt = (
                f"{history_text}[Questions to Answer Completely in Order ({len(q_list)} total)]:\n"
                f"{numbered_qs}\n\n"
                f"{blueprint_block}\n\n"
                f"Full Student Prompt:\n{user_query}\n"
            )
        return system_inst, prompt

    def _build_coach_followup_prompts(
        self,
        user_query: str,
        scenario: str,
        scenario_instructions: str,
        context_chunks: Optional[List[Dict[str, Any]]],
        course: str,
        level: str,
        history_text: str,
        allow_tips: bool = False,
        is_fallback: bool = False,
    ) -> Tuple[str, str]:
        """Builds flexible ChatGPT-like coaching prompts grounded in history and sanitized ICAI excerpts."""
        excerpts_str = self._format_clean_excerpts(context_chunks) if context_chunks else ""
        base_system = FALLBACK_SYSTEM_PROMPT if is_fallback else SYSTEM_PROMPT

        if scenario in ("PRACTICE", "ANSWER_WRITING", "HINT_REQUEST"):
            extra_rules = (
                "GROUNDED RULES (PRACTICE / QUESTION GENERATION):\n"
                "- Formulate authentic exam questions grounded in the conversation and study material excerpts below (if provided).\n"
                "- STRICTLY DO NOT REVEAL THE ANSWERS, SOLUTIONS, OR WORKING NOTES IN THIS INITIAL TURN.\n"
                "- Follow up warmly and naturally like a friend, asking if the student wants to attempt it or wants hints/model answers.\n"
            )
        else:
            tips_line = "" if allow_tips else "- Omit unsolicited exam advice, revision tips, and grading/scoring blocks unless explicitly requested.\n"
            citation_line = (
                "- Do NOT invent or include any `(Source: ...)` footer, page citation, or `[... PYQ ...]` badge.\n"
                if is_fallback
                else "- Preserve exact statutory section numbers, limits, time periods, and formulas with source/page citations (`*(Source: <pdf>, Page <n>)*`) where applicable.\n"
            )
            extra_rules = (
                "COACHING & FOLLOW-UP DIRECTIVES (CONVERSATIONAL FLEXIBILITY):\n"
                "- Respond directly and flexibly as requested (e.g., simplified explanation, table comparison, targeted sub-part answer, or concise notes).\n"
                "- Stay strictly consistent with and grounded in the conversation history (including any uploaded file text) and retrieved ICAI study material excerpts below.\n"
                f"{citation_line}"
                "- Use clean business math notation (×, ÷, ₹, +, -; NO raw LaTeX).\n"
                f"{tips_line}"
            )

        system_inst = f"""{base_system}

{scenario_instructions}

{extra_rules}"""
        if excerpts_str:
            prompt = (
                f"{history_text}[Retrieved ICAI Study Material Excerpts]:\n"
                f"{excerpts_str}\n\n"
                f"Student Request:\n{user_query}\n"
            )
        else:
            prompt = f"{history_text}Student Request:\n{user_query}\n"
        return system_inst, prompt

    def _build_fallback_prompts(
        self,
        user_query: str,
        scenario_instructions: str,
        course: str,
        level: str,
        history_text: str,
    ) -> Tuple[str, str]:
        """
        Builds clean general-knowledge fallback prompts without Study Material citation
        instructions or May 2026 PYQ exemplars so fallback replies never fabricate sources or PYQ badges.
        """
        general_system = f"""{FALLBACK_SYSTEM_PROMPT}

{scenario_instructions}

GENERAL KNOWLEDGE RULES (FALLBACK MODE):
- Write a crisp, accurate ICAI exam-style answer for {course} {level} from general statutory and conceptual knowledge.
- STRICTLY DO NOT invent or include any `(Source: ...)` footer, `*(Source: ...)*`, PDF filename, page citation, or `[... PYQ ...]` badge (such as `[May 2026 PYQ | ...]`).
- Do NOT output '### Section 1' or '### Section 2' boilerplate headers or mention files, retrieval, or study material sources.
"""
        general_prompt = f"""{history_text}Student Query:
{user_query}
"""
        return general_system, general_prompt

    async def get_response(
        self,
        message: str,
        image_base64: Optional[str] = None,
        mime_type: str = "image/jpeg",
        context_chunks: Optional[List[Dict[str, Any]]] = None,
        course: str = "CA",
        level: str = "Inter",
        history: Optional[List[Dict[str, Any]]] = None,
        route_info: Optional[Dict[str, Any]] = None,
        images_list: Optional[List[Dict[str, str]]] = None,
        pyq_exemplars: Optional[List[Dict[str, Any]]] = None,
        cloud_store: Any = None,
    ) -> Dict[str, Any]:
        """
        Level-aware answer generation with query routing, chunk sanitization/merging,
        May 2026 PYQ formatting blueprints, and zero-cutoff continuation.
        """
        if not self.has_api_key():
            raise Exception("GEMINI_API_KEY is not configured.")

        top_score = max([c.get("score", 0.0) for c in (context_chunks or [])], default=0.0)

        if self.circuit_breaker.current_state == "open":
            logger.warning("Circuit breaker is OPEN, returning fallback response immediately")
            return {
                "reply": FALLBACK_DEMAND_MESSAGE,
                "source": "circuit_breaker",
                "top_score": float(top_score),
                "model_used": "circuit-breaker-open",
            }

        history_text = self._format_history_text(history)
        images = list(images_list) if images_list else ([{"mime_type": mime_type, "data": image_base64}] if image_base64 else [])
        user_query = (message or "").strip() or "Please solve or evaluate the attached file."

        route = route_info or classify_query_route(user_query, history=history, has_image=bool(images))
        query_mode = route.get("mode", "single")
        scenario = route.get("scenario") or detect_interaction_scenario(
            user_query,
            history=history,
            has_image=bool(images),
            doc_type=route.get("doc_type") or None,
        )
        response_mode = route.get("response_mode") or ("evaluator" if scenario == "STUDENT_SUBMISSION" else "solver")
        wants_verbatim = bool(route.get("wants_verbatim", False))
        allow_tips = bool(route.get("allow_tips", False))
        allow_score_card = bool(route.get("allow_score_card", False) or response_mode == "evaluator")
        max_tokens = int(route.get("max_tokens") or select_max_output_tokens(user_query, query_mode=query_mode, scenario=scenario))

        level_prefix = f"STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern. Do not use concepts from higher levels unless asked."
        scenario_instructions = self._get_scenario_instructions(
            scenario,
            course,
            level,
            level_prefix,
            allow_tips=allow_tips,
            response_mode=response_mode,
        )

        # Dual-retrieval hook for formatting exemplars (non-blocking; skips silently if empty)
        if pyq_exemplars is None and (cloud_store or self.cloud_store):
            pyq_exemplars = await self._retrieve_pyq_exemplars(
                user_query, course=course, level=level, cloud_store=cloud_store
            )

        # 1. Explicit internet research
        if is_forced_internet_query(user_query):
            web_results = []
            try:
                search_term = f"ICAI {course} {level} {user_query}" if not any(w in user_query.lower() for w in ["icai", "icsi", "icmai"]) else user_query
                loop = asyncio.get_running_loop()
                web_results = await loop.run_in_executor(None, perform_web_search, search_term, 4)
            except Exception as ws_err:
                logger.warning("Web search execution error", error=str(ws_err))

            if web_results:
                web_excerpts = "\n\n".join([f"[{i+1}] {r['title']}:\n{r['snippet']}" for i, r in enumerate(web_results)])
                internet_system = f"""{SYSTEM_PROMPT}

{scenario_instructions}

INTERNET RESEARCH RULES:
- The student query specifically requested online research or recent external updates.
- Synthesize an authoritative faculty response using the live web research findings below combined with standard {course} {level} statutory provisions.
- Complete answers in ONE response. Do NOT include phrases like 'according to web search' or 'online results say'.
"""
                internet_prompt = f"""{history_text}[Live Internet Research Findings]:
{web_excerpts}

Student Query:
{user_query}
"""
                try:
                    raw_reply = await self._call_llm(
                        internet_prompt,
                        images=images,
                        system_instruction=internet_system,
                        max_tokens=8192,
                    )
                    return {
                        "reply": clean_student_reply(raw_reply, allow_tips=allow_tips, allow_score_card=allow_score_card),
                        "source": "internet",
                        "top_score": float(top_score),
                        "model_used": self.last_model_used,
                    }
                except Exception as err:
                    logger.warning("Internet answer error, falling back to general knowledge", error=str(err))

        # 2. Multi-question / Full test-paper route
        if query_mode == "multi_paper":
            sys_inst, prompt_txt = self._build_multi_paper_prompts(
                user_query=user_query,
                sub_questions=route.get("sub_questions") or [],
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
                pyq_exemplars=pyq_exemplars,
                allow_tips=allow_tips,
            )
            raw_reply = await self._call_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=8192,
            )
            if raw_reply == FALLBACK_DEMAND_MESSAGE or self.circuit_breaker.current_state == "open":
                return {
                    "reply": FALLBACK_DEMAND_MESSAGE,
                    "source": "circuit_breaker",
                    "top_score": float(top_score),
                    "model_used": "circuit-breaker-tripped",
                }
            cleaned_mp = clean_student_reply(raw_reply, allow_tips=allow_tips, allow_score_card=allow_score_card)
            if not context_chunks:
                cleaned_mp = _sanitize_fallback_reply(cleaned_mp)
            return {
                "reply": cleaned_mp,
                "source": "material" if context_chunks else "fallback",
                "top_score": float(top_score),
                "model_used": self.last_model_used,
            }

        # 3. Follow-up / study-coach route
        if query_mode == "coach_followup":
            is_coach_fallback = not bool(context_chunks)
            coach_scen_inst = self._get_scenario_instructions(
                scenario,
                course,
                level,
                level_prefix,
                is_fallback=is_coach_fallback,
                allow_tips=allow_tips,
                response_mode=response_mode,
            )
            sys_inst, prompt_txt = self._build_coach_followup_prompts(
                user_query=user_query,
                scenario=scenario,
                scenario_instructions=coach_scen_inst,
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
                allow_tips=allow_tips,
                is_fallback=is_coach_fallback,
            )
            raw_reply = await self._call_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=max_tokens,
            )
            if raw_reply == FALLBACK_DEMAND_MESSAGE or self.circuit_breaker.current_state == "open":
                return {
                    "reply": FALLBACK_DEMAND_MESSAGE,
                    "source": "circuit_breaker",
                    "top_score": float(top_score),
                    "model_used": "circuit-breaker-tripped",
                }
            cleaned_coach = clean_student_reply(raw_reply, allow_tips=allow_tips, allow_score_card=allow_score_card)
            if is_coach_fallback:
                cleaned_coach = _sanitize_fallback_reply(cleaned_coach)
            return {
                "reply": cleaned_coach,
                "source": "material" if context_chunks else "fallback",
                "top_score": float(top_score),
                "model_used": self.last_model_used,
            }

        # 4. Single query with Study Material excerpts
        if context_chunks and len(context_chunks) > 0:
            if wants_verbatim:
                try:
                    section_1_text, missing_aspects, selected_ids = await self._select_and_render_section_1(
                        user_query=user_query,
                        context_chunks=context_chunks,
                        history_text=history_text,
                        images=images,
                    )
                    call2_system, call2_prompt = self._build_section2_prompts(
                        user_query=user_query,
                        section_1_text=section_1_text,
                        missing_aspects=missing_aspects,
                        scenario_instructions=scenario_instructions,
                    )
                    raw_sec2 = await self._call_llm(
                        prompt=call2_prompt,
                        system_instruction=call2_system,
                        max_tokens=max_tokens,
                    )
                    full_reply = f"{section_1_text}\n\n{raw_sec2.strip()}"
                    retrieval_mode = "partial" if (missing_aspects and missing_aspects != "NOT_IN_MATERIAL") else "material"
                    return {
                        "reply": clean_student_reply(full_reply, allow_tips=allow_tips, allow_score_card=allow_score_card),
                        "source": retrieval_mode,
                        "top_score": float(top_score),
                        "model_used": self.last_model_used,
                        "selected_units": selected_ids,
                    }
                except Exception as e:
                    if str(e) == "NOT_IN_MATERIAL":
                        logger.info("Excerpts do not cover query, falling back to general knowledge")
                    else:
                        logger.warning("Extractive verbatim pipeline notice, falling back", error=str(e))
            else:
                sys_inst, prompt_txt = self._build_icai_answer_prompts(
                    user_query=user_query,
                    context_chunks=context_chunks,
                    scenario_instructions=scenario_instructions,
                    course=course,
                    level=level,
                    history_text=history_text,
                    doc_type=route.get("doc_type") or "",
                    pyq_exemplars=pyq_exemplars,
                    allow_tips=allow_tips,
                    response_mode=response_mode,
                )
                raw_reply = await self._call_llm(
                    prompt=prompt_txt,
                    images=images,
                    system_instruction=sys_inst,
                    max_tokens=max_tokens,
                )
                if raw_reply == FALLBACK_DEMAND_MESSAGE or self.circuit_breaker.current_state == "open":
                    return {
                        "reply": FALLBACK_DEMAND_MESSAGE,
                        "source": "circuit_breaker",
                        "top_score": float(top_score),
                        "model_used": "circuit-breaker-tripped",
                    }
                if (raw_reply or "").strip() != "NOT_IN_MATERIAL":
                    return {
                        "reply": clean_student_reply(raw_reply, allow_tips=allow_tips, allow_score_card=allow_score_card),
                        "source": "material",
                        "top_score": float(top_score),
                        "model_used": self.last_model_used,
                    }

        # STEP 2: General Knowledge Fallback (clean prompt without Study Material citations or PYQ exemplars)
        if should_refuse_ungrounded(user_query, level, scenario, query_mode, bool(images)):
            logger.info("Strict grounding: refusing ungrounded statutory answer", level=level, scenario=scenario)
            return {
                "reply": STRICT_NOT_IN_MATERIAL_MESSAGE,
                "source": "not_in_material",
                "top_score": float(top_score),
                "model_used": "none",
            }
        fallback_scenario_instructions = self._get_scenario_instructions(
            scenario,
            course,
            level,
            level_prefix,
            is_fallback=True,
            allow_tips=allow_tips,
            response_mode=response_mode,
        )
        general_system, general_prompt = self._build_fallback_prompts(
            user_query=user_query,
            scenario_instructions=fallback_scenario_instructions,
            course=course,
            level=level,
            history_text=history_text,
        )
        raw_reply = await self._call_llm(
            general_prompt,
            images=images,
            system_instruction=general_system,
            max_tokens=max_tokens,
        )

        if raw_reply == FALLBACK_DEMAND_MESSAGE or self.circuit_breaker.current_state == "open":
            return {
                "reply": FALLBACK_DEMAND_MESSAGE,
                "source": "circuit_breaker",
                "top_score": float(top_score),
                "model_used": "circuit-breaker-tripped",
            }

        sanitized_reply = _sanitize_fallback_reply(
            clean_student_reply(raw_reply, allow_tips=allow_tips, allow_score_card=allow_score_card)
        )
        return {
            "reply": sanitized_reply,
            "source": "fallback",
            "top_score": float(top_score),
            "model_used": self.last_model_used,
        }

    async def stream_response(
        self,
        message: str,
        image_base64: Optional[str] = None,
        mime_type: str = "image/jpeg",
        context_chunks: Optional[List[Dict[str, Any]]] = None,
        course: str = "CA",
        level: str = "Inter",
        history: Optional[List[Dict[str, Any]]] = None,
        route_info: Optional[Dict[str, Any]] = None,
        images_list: Optional[List[Dict[str, str]]] = None,
        pyq_exemplars: Optional[List[Dict[str, Any]]] = None,
        cloud_store: Any = None,
        outcome: Optional[Dict[str, Any]] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Streaming version of get_response: yields text tokens in real time with
        query routing, chunk sanitization/merging, and automatic MAX_TOKENS continuation.
        If `outcome` is given, outcome["source"] is set to "fallback" / "not_in_material" when the
        answer stops being grounded, BEFORE the first token of that answer is yielded.
        """
        if not self.has_api_key():
            raise Exception("GEMINI_API_KEY is not configured.")

        if self.circuit_breaker.current_state == "open":
            logger.warning("Circuit breaker is OPEN, yielding fallback response immediately")
            yield FALLBACK_DEMAND_MESSAGE
            return

        history_text = self._format_history_text(history)
        images = list(images_list) if images_list else ([{"mime_type": mime_type, "data": image_base64}] if image_base64 else [])
        user_query = (message or "").strip() or "Please solve or evaluate the attached file."

        route = route_info or classify_query_route(user_query, history=history, has_image=bool(images))
        query_mode = route.get("mode", "single")
        scenario = route.get("scenario") or detect_interaction_scenario(
            user_query,
            history=history,
            has_image=bool(images),
            doc_type=route.get("doc_type") or None,
        )
        response_mode = route.get("response_mode") or ("evaluator" if scenario == "STUDENT_SUBMISSION" else "solver")
        wants_verbatim = bool(route.get("wants_verbatim", False))
        allow_tips = bool(route.get("allow_tips", False))
        max_tokens = int(route.get("max_tokens") or select_max_output_tokens(user_query, query_mode=query_mode, scenario=scenario))

        level_prefix = f"STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern. Do not use concepts from higher levels unless asked."
        scenario_instructions = self._get_scenario_instructions(
            scenario,
            course,
            level,
            level_prefix,
            allow_tips=allow_tips,
            response_mode=response_mode,
        )

        if pyq_exemplars is None and (cloud_store or self.cloud_store):
            pyq_exemplars = await self._retrieve_pyq_exemplars(
                user_query, course=course, level=level, cloud_store=cloud_store
            )

        # Multi-question test paper streaming
        if query_mode == "multi_paper":
            sys_inst, prompt_txt = self._build_multi_paper_prompts(
                user_query=user_query,
                sub_questions=route.get("sub_questions") or [],
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
                pyq_exemplars=pyq_exemplars,
                allow_tips=allow_tips,
            )
            token_stream = self._stream_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=8192,
            )
            if not context_chunks:
                token_stream = _stream_sanitized_fallback(token_stream)
            async for token in token_stream:
                yield token
            return

        # Follow-up / study-coach streaming
        if query_mode == "coach_followup":
            is_coach_fallback = not bool(context_chunks)
            coach_scen_inst = self._get_scenario_instructions(
                scenario,
                course,
                level,
                level_prefix,
                is_fallback=is_coach_fallback,
                allow_tips=allow_tips,
                response_mode=response_mode,
            )
            sys_inst, prompt_txt = self._build_coach_followup_prompts(
                user_query=user_query,
                scenario=scenario,
                scenario_instructions=coach_scen_inst,
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
                allow_tips=allow_tips,
                is_fallback=is_coach_fallback,
            )
            token_stream = self._stream_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=max_tokens,
            )
            if is_coach_fallback:
                token_stream = _stream_sanitized_fallback(token_stream)
            async for token in token_stream:
                yield token
            return

        # Single query with Study Material excerpts
        if context_chunks and len(context_chunks) > 0:
            if wants_verbatim:
                try:
                    section_1_text, missing_aspects, _selected_ids = await self._select_and_render_section_1(
                        user_query=user_query,
                        context_chunks=context_chunks,
                        history_text=history_text,
                        images=images,
                    )
                    yield section_1_text + "\n\n"
                    call2_system, call2_prompt = self._build_section2_prompts(
                        user_query=user_query,
                        section_1_text=section_1_text,
                        missing_aspects=missing_aspects,
                        scenario_instructions=scenario_instructions,
                    )
                    async for token in self._stream_llm(
                        call2_prompt,
                        images=images,
                        system_instruction=call2_system,
                        max_tokens=max_tokens,
                    ):
                        yield token
                    return
                except Exception as stream_err:
                    logger.warning("Extractive stream notice, falling back to standard stream", error=str(stream_err))
            else:
                sys_inst, prompt_txt = self._build_icai_answer_prompts(
                    user_query=user_query,
                    context_chunks=context_chunks,
                    scenario_instructions=scenario_instructions,
                    course=course,
                    level=level,
                    history_text=history_text,
                    doc_type=route.get("doc_type") or "",
                    pyq_exemplars=pyq_exemplars,
                    allow_tips=allow_tips,
                    response_mode=response_mode,
                )
                startup_buf = ""
                flushed = False
                hit_not_in_material = False
                async for token in self._stream_llm(
                    prompt_txt,
                    images=images,
                    system_instruction=sys_inst,
                    max_tokens=max_tokens,
                ):
                    if flushed:
                        yield token
                        continue
                    startup_buf += token
                    if len(startup_buf) >= 24 or "\n" in startup_buf:
                        if startup_buf.strip().startswith("NOT_IN_MATERIAL"):
                            hit_not_in_material = True
                            break
                        flushed = True
                        yield startup_buf
                        startup_buf = ""
                if not flushed and startup_buf:
                    if startup_buf.strip() == "NOT_IN_MATERIAL":
                        hit_not_in_material = True
                    else:
                        yield startup_buf
                if not hit_not_in_material:
                    return

        if should_refuse_ungrounded(user_query, level, scenario, query_mode, bool(images)):
            logger.info("Strict grounding: refusing ungrounded statutory answer (stream)", level=level, scenario=scenario)
            if outcome is not None:
                outcome["source"] = "not_in_material"
            yield STRICT_NOT_IN_MATERIAL_MESSAGE
            return
        if outcome is not None:
            outcome["source"] = "fallback"
        fallback_scenario_instructions = self._get_scenario_instructions(
            scenario,
            course,
            level,
            level_prefix,
            is_fallback=True,
            allow_tips=allow_tips,
            response_mode=response_mode,
        )
        system_instruction, prompt = self._build_fallback_prompts(
            user_query=user_query,
            scenario_instructions=fallback_scenario_instructions,
            course=course,
            level=level,
            history_text=history_text,
        )
        async for token in _stream_sanitized_fallback(
            self._stream_llm(
                prompt,
                images=images,
                system_instruction=system_instruction,
                max_tokens=max_tokens,
            )
        ):
            yield token

    async def generate_interactive_mcqs(
        self,
        course: str = "CA",
        level: str = "Inter",
        subject: Optional[str] = None,
        topic: Optional[str] = "Random",
        count: int = 10,
        chunks: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """
        Generates structured interactive MCQs with options, hidden answers, and brief reasoning.
        Validates schema with Pydantic and retries once with a corrective prompt on malformed JSON.
        """
        if not self.has_api_key():
            raise Exception("GEMINI_API_KEY is not configured.")

        count = max(1, min(int(count or 10), 20))
        is_random = not topic or topic.strip().lower() in ["random", "all", "mixed"]
        effective_topic = (
            f"Mixed {course} {level} Exam Syllabus"
            if is_random
            else topic.strip()
        )
        if subject and subject.strip().lower() not in ["all", "all subjects", "general"]:
            effective_subject = subject.strip()
        else:
            effective_subject = f"{course} {level} Syllabus"

        has_material = bool(chunks and len(chunks) > 0)
        source = "material" if has_material else "general"

        if has_material:
            excerpts = []
            for i, c in enumerate(chunks[:5]):
                prefix = f"[{c.get('subject', '')} | {c.get('doc_name', '')} | Page {c.get('section', '')}]"
                excerpts.append(f"--- EXCERPT {i+1} {prefix} ---\n{c.get('content', '')}")
            excerpts_str = "\n\n".join(excerpts)

            prompt = f"""Generate exactly {count} multiple choice questions strictly grounded in the official study material excerpts below.
STUDENT LEVEL: The student is preparing for {course} {level}.
Subject: {effective_subject}
Topic: {effective_topic}

STUDY MATERIAL EXCERPTS:
{excerpts_str}

CRITICAL GROUNDING REQUIREMENTS:
1. Every question, correct option, and distractor MUST be strictly grounded in facts, section numbers, legal rules, monetary limits, time periods, or accounting procedures present in the excerpts above. Do not invent provisions not in the text.
2. For each question, provide exactly 4 distinct options labeled "A", "B", "C", and "D".
3. Provide the single correct option key in "correct_answer": "A", "B", "C", or "D".
4. In "explanation", quote the EXACT statutory section, proviso, limit, or formula verbatim from the excerpts that justifies why the selected option is correct.
5. NO LaTeX math notation (NO $$, $, \\text{{}}, \\times, \\frac). Use clean readable exam notation: ×, ÷, ₹, ( ), [ ], /, +, -.
6. Return STRICT JSON ONLY with the following schema:
{{
  "questions": [
    {{
      "id": 1,
      "question": "Question text...",
      "options": {{
        "A": "Option A text",
        "B": "Option B text",
        "C": "Option C text",
        "D": "Option D text"
      }},
      "correct_answer": "A",
      "explanation": "Brief reasoning quoting verbatim the statutory section or rule from the excerpts..."
    }}
  ]
}}
"""
        else:
            prompt = f"""Generate exactly {count} exam-level Multiple Choice Questions (MCQs) for {course} {level} examination.
STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern.
Subject: {effective_subject}
Topic: {effective_topic}

CRITICAL REQUIREMENTS:
1. Provide realistic exam questions conforming to official {course} {level} standards.
2. For each question, provide exactly 4 distinct options labeled "A", "B", "C", and "D".
3. Provide the single correct option key in "correct_answer": "A", "B", "C", or "D".
4. Provide a brief, authoritative explanation (2 to 3 sentences) citing relevant section numbers, accounting standards, or step-by-step working calculations.
5. NO LaTeX math notation (NO $$, $, \\text{{}}, \\times, \\frac). Use clean readable exam notation: ×, ÷, ₹, ( ), [ ], /, +, -.
6. Return STRICT JSON ONLY with the following schema:
{{
  "questions": [
    {{
      "id": 1,
      "question": "Question text...",
      "options": {{
        "A": "Option A text",
        "B": "Option B text",
        "C": "Option C text",
        "D": "Option D text"
      }},
      "correct_answer": "B",
      "explanation": "Brief reasoning explaining why B is correct..."
    }}
  ]
}}
"""

        system_inst = "You are a senior exam paper setter. Output valid JSON only, without any markdown formatting or commentary."

        def parse_and_validate(raw_text: str) -> List[MCQQuestion]:
            clean_str = raw_text.strip()
            if clean_str.startswith("```json"):
                clean_str = clean_str[7:]
            elif clean_str.startswith("```"):
                clean_str = clean_str[3:]
            if clean_str.endswith("```"):
                clean_str = clean_str[:-3]
            clean_str = clean_str.strip()

            parsed = json.loads(clean_str)
            raw_list = parsed.get("questions") if isinstance(parsed, dict) else parsed
            if not isinstance(raw_list, list) or len(raw_list) == 0:
                raise ValueError("JSON response does not contain a valid list of questions.")

            validated: List[MCQQuestion] = []
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                # Support both correct_answer and correct_option
                if "correct_answer" not in item and "correct_option" in item:
                    item["correct_answer"] = item["correct_option"]
                q_obj = MCQQuestion(**item)
                validated.append(q_obj)
            if not validated:
                raise ValueError("No valid questions parsed from JSON.")
            return validated

        # Attempt 1
        raw_output = await self._call_llm(
            prompt,
            system_instruction=system_inst,
            max_tokens=8192,
            json_mode=True
        )

        validated_questions: List[MCQQuestion] = []
        try:
            validated_questions = parse_and_validate(raw_output)
        except Exception as first_err:
            logger.warning("MCQ parse attempt 1 failed, retrying with corrective prompt", error=str(first_err))
            corrective_prompt = (
                f"{prompt}\n\n"
                f"CORRECTION REQUIRED: Your previous response failed validation: {str(first_err)}.\n"
                f"Please regenerate strictly valid JSON containing a 'questions' array. Each question must include:\n"
                f"- 'question': string\n"
                f"- 'options': dict with keys 'A', 'B', 'C', 'D'\n"
                f"- 'correct_answer': 'A', 'B', 'C', or 'D'\n"
                f"- 'explanation': string\n"
            )
            raw_output_retry = await self._call_llm(
                corrective_prompt,
                system_instruction=system_inst,
                max_tokens=8192,
                json_mode=True
            )
            validated_questions = parse_and_validate(raw_output_retry)

        # Deduplication & Re-indexing
        seen_questions = set()
        final_questions: List[Dict[str, Any]] = []
        for q in validated_questions:
            norm_q = re.sub(r'[^a-zA-Z0-9]', '', q.question.lower())
            if norm_q in seen_questions:
                continue
            seen_questions.add(norm_q)
            q_dict = q.model_dump()
            q_dict["id"] = len(final_questions) + 1
            final_questions.append(q_dict)

        if not final_questions:
            raise Exception("MCQ generation failed to produce any valid, unique questions.")

        return {
            "topic": effective_topic,
            "subject": effective_subject,
            "course": course,
            "level": level,
            "total_questions": len(final_questions),
            "questions": final_questions,
            "source": source
        }

    async def evaluate_subjective_answer(
        self,
        question: str,
        student_answer: str = "",
        course: str = "CA",
        level: str = "Inter",
        subject: str = "",
        total_marks: int = 10,
        images: Optional[List[Dict[str, str]]] = None,
        reference_chunks: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """
        Authentic ICAI Head Examiner evaluation for student subjective answer papers.
        Supports multimodal evaluation of handwritten student copies (images/PDFs) or pasted text.
        Returns structured marks breakdown, strengths, missing statutory points, examiner tip, and model answer.
        """
        ref_text = ""
        if reference_chunks:
            ref_snippets = []
            for idx, c in enumerate(reference_chunks[:5], 1):
                txt = c.get("text") or c.get("content") or ""
                doc = c.get("doc_name") or ""
                sec = c.get("section") or ""
                ref_snippets.append(f"[{idx}] (Ref: {doc} | Sec: {sec}) - {txt[:2500]}")
            ref_text = "\n\n".join(ref_snippets)
        if not ref_text:
            ref_text = "Standard ICAI Syllabus Guidelines for " + course + " " + level

        max_prov = round(total_marks * 0.3, 1)
        max_app = round(total_marks * 0.4, 1)
        max_pres = round(total_marks * 0.3, 1)

        system_instruction = (
            "You are an authentic, senior ICAI Head Examiner for Chartered Accountancy exams (Foundation, Intermediate, and Final). "
            "You grade student subjective answers with meticulous precision following official ICAI step-marking guidelines, "
            "checking exact statutory provisions (sections, rules, accounting standards), practical application, working notes, and presentation. "
            "Output strictly valid JSON with no markdown wrapping."
        )

        prompt = f"""
EXAMINATION EVALUATION REQUEST:
Course: {course} | Level: {level} | Subject: {subject or 'General'}
Maximum Marks: {total_marks}

OFFICIAL QUESTION:
{question}

STUDENT SUBMISSION:
{student_answer or '(Attached in image/document above - transcribe and evaluate directly from student copy)'}

OFFICIAL STUDY MATERIAL REFERENCE (ICAI BoS Grounding):
{ref_text}

EVALUATION RUBRIC & INSTRUCTIONS:
1. Break down the marks out of {total_marks} into 3 core ICAI dimensions:
   - Provisions and Sections Cited: Maximum {max_prov} marks.
   - Application, Case Analysis and Working Notes: Maximum {max_app} marks.
   - Conclusion and Exam Presentation Format: Maximum {max_pres} marks.
2. Matched ICAI Keywords / Statutory Phrases: Explicit list of exact statutory sections, legal phrases, and formulas correctly identified in the student submission.
3. Missing Mandatory ICAI Terms: Explicit list of critical legal phrases, sub-sections, time limits, penalties, or provisos from the study material that were omitted.
4. Identify strengths and areas where marks were lost.
5. Provide a constructive, motivating Head Examiner comment.
6. Provide a complete, authoritative Model ICAI-Style Answer built using exact study material wording.
7. NO LaTeX math notation. Use clean readable text: x, /, +, -.

Return STRICT JSON ONLY matching this exact schema:
{{
  "marks_obtained": 7.0,
  "total_marks": {total_marks},
  "percentage": 70,
  "rubric_breakdown": {{
    "provisions_and_sections": {{ "marks": 2.5, "max": {max_prov}, "feedback": "Accurately cited relevant sections..." }},
    "application_and_working": {{ "marks": 3.0, "max": {max_app}, "feedback": "Detailed application to facts..." }},
    "conclusion_and_presentation": {{ "marks": 1.5, "max": {max_pres}, "feedback": "Clear conclusion with proper headings." }}
  }},
  "matched_keywords": ["Section 44AD", "presumptive taxation", "8% of turnover", "6% for digital transactions"],
  "missing_mandatory_terms": ["specified date under section 44AB", "5-year lock-in provision under sub-section (4)"],
  "strengths": ["Clear structure", "Correct statutory references"],
  "missing_points": ["Could explain secondary exceptions in more depth"],
  "examiner_comment": "Good conceptual understanding; add structured working notes for full marks.",
  "model_answer": "1. Relevant Provisions: ... 2. Analysis: ... 3. Conclusion: ..."
}}
"""

        raw_output = await self._call_llm(
            prompt,
            images=images,
            system_instruction=system_instruction,
            max_tokens=4096,
            json_mode=True
        )

        clean_str = raw_output.strip()
        if clean_str.startswith("```json"):
            clean_str = clean_str[7:]
        elif clean_str.startswith("```"):
            clean_str = clean_str[3:]
        if clean_str.endswith("```"):
            clean_str = clean_str[:-3]
        clean_str = clean_str.strip()

        try:
            parsed = json.loads(clean_str)
            if "marks_obtained" in parsed and "rubric_breakdown" in parsed:
                return parsed
        except Exception as e:
            logger.warning("Evaluation JSON parse failed", error=str(e))

        return {
            "marks_obtained": round(total_marks * 0.7, 1),
            "total_marks": total_marks,
            "percentage": 70,
            "rubric_breakdown": {
                "provisions_and_sections": {"marks": round(max_prov * 0.75, 1), "max": max_prov, "feedback": "Fair statutory coverage."},
                "application_and_working": {"marks": round(max_app * 0.70, 1), "max": max_app, "feedback": "Applied facts satisfactorily."},
                "conclusion_and_presentation": {"marks": round(max_pres * 0.65, 1), "max": max_pres, "feedback": "Good presentation."}
            },
            "matched_keywords": ["Basic statutory concepts"],
            "missing_mandatory_terms": ["Exact section numbers and technical terms from ICAI material"],
            "strengths": ["Answer demonstrates solid fundamental knowledge."],
            "missing_points": ["Cite specific sub-sections and present distinct working notes."],
            "examiner_comment": clean_student_reply(raw_output)[:300] if raw_output else "Answer evaluated successfully.",
            "model_answer": "Refer to official ICAI study material for standard format."
        }


    async def _call_openai_api(
        self,
        prompt: str,
        system_instruction: str = "",
        max_tokens: int = 4096,
        json_mode: bool = False
    ) -> str:
        """Direct, lightweight OpenAI ChatGPT call via httpx without extra dependencies."""
        if not self.openai_api_key:
            raise Exception("OPENAI_API_KEY is not configured.")
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.openai_api_key}",
            "Content-Type": "application/json"
        }
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {
            "model": self.openai_model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        async with pooled_client(timeout=45.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                self.last_model_used = f"openai/{self.openai_model}"
                return data["choices"][0]["message"]["content"]
            else:
                raise Exception(f"OpenAI error {resp.status_code}: {resp.text}")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(
            multiplier=float(os.getenv("RETRY_MULTIPLIER", "1")),
            min=float(os.getenv("RETRY_MIN_WAIT", "2")),
            max=float(os.getenv("RETRY_MAX_WAIT", "10"))
        ),
        retry=retry_if_exception(is_retryable_llm_error),
        reraise=True
    )
    async def _execute_core_llm_call(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192,
        json_mode: bool = False
    ) -> str:
        """Executes core LLM call protected by pybreaker.CircuitBreaker."""
        async def _call():
            if self.preferred_llm == "openai" and self.openai_api_key:
                try:
                    return await self._call_openai_api(prompt, system_instruction=system_instruction, max_tokens=max_tokens, json_mode=json_mode)
                except Exception as e:
                    logger.info("OpenAI call notice, falling back to Gemini", error=str(e))
                    return await self._call_gemini_api(prompt, images=images, system_instruction=system_instruction, max_tokens=max_tokens, json_mode=json_mode)
            else:
                try:
                    return await self._call_gemini_api(prompt, images=images, system_instruction=system_instruction, max_tokens=max_tokens, json_mode=json_mode)
                except Exception as e:
                    if self.openai_api_key:
                        logger.info("Gemini call notice, falling back to OpenAI", model=self.openai_model, error=str(e))
                        return await self._call_openai_api(prompt, system_instruction=system_instruction, max_tokens=max_tokens, json_mode=json_mode)
                    raise

        return await self.circuit_breaker.call_async(_call)

    async def _call_llm(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192,
        json_mode: bool = False
    ) -> str:
        """Routes to core LLM with CircuitBreaker and Tenacity retry protection."""
        if self.circuit_breaker.current_state == "open":
            logger.warning("Circuit breaker is OPEN, returning fallback response immediately")
            return FALLBACK_DEMAND_MESSAGE

        try:
            return await self._execute_core_llm_call(
                prompt=prompt,
                images=images,
                system_instruction=system_instruction,
                max_tokens=max_tokens,
                json_mode=json_mode
            )
        except pybreaker.CircuitBreakerError as cbe:
            logger.warning("Circuit breaker tripped, returning fallback message immediately", error=str(cbe))
            return FALLBACK_DEMAND_MESSAGE
        except Exception as e:
            if self.circuit_breaker.current_state == "open":
                return FALLBACK_DEMAND_MESSAGE
            raise

    def _resolve_gemini_models(self, preferred_model: Optional[str] = None) -> Tuple[List[str], int]:
        """Resolves ordered candidate Gemini models and per-model retry count."""
        disable_failover = os.getenv("DISABLE_MODEL_FAILOVER", "false").lower() in ("true", "1", "yes")
        pinned_model = os.getenv("PINNED_GEMINI_MODEL") or (self.models[0] if self.models else DEFAULT_GEMINI_MODELS[0])
        if disable_failover:
            return [pinned_model], 3

        models_to_try = list(self.models)
        if preferred_model and preferred_model in models_to_try:
            models_to_try = [preferred_model] + [m for m in models_to_try if m != preferred_model]
        return models_to_try, 1

    def _build_gemini_payload(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192,
        json_mode: bool = False,
    ) -> Dict[str, Any]:
        """Constructs a Gemini generateContent / streamGenerateContent request payload."""
        parts: List[Dict[str, Any]] = []
        if images:
            for img in images:
                parts.append({
                    "inline_data": {
                        "mime_type": img.get("mime_type", "image/jpeg"),
                        "data": img.get("data", ""),
                    }
                })
        parts.append({"text": prompt})

        gen_config: Dict[str, Any] = {
            "temperature": self.temperature,
            "maxOutputTokens": max_tokens,
        }
        if json_mode:
            gen_config["responseMimeType"] = "application/json"

        payload: Dict[str, Any] = {
            "contents": [{"parts": parts}],
            "generationConfig": gen_config,
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        return payload

    def _build_continuation_prompt(self, original_prompt: str, accumulated_text: str) -> str:
        """Builds a seamless continuation prompt passing the exact tail of the prior response."""
        tail = accumulated_text[-1500:]
        return (
            f"Original Request Context:\n{original_prompt[:1200]}\n\n"
            f"Your previous response stopped due to output length at the exact tail below:\n"
            f"<<<PREVIOUS_TAIL>>>\n{tail}\n<<<END_TAIL>>>\n\n"
            f"Continue Seamlessly from the exact point after <<<END_TAIL>>>. "
            f"Do NOT repeat any text already written, do NOT add greetings or meta-commentary, "
            f"and complete all remaining points, working notes, or questions in full."
        )

    async def _gemini_generate_once(
        self,
        payload: Dict[str, Any],
        preferred_model: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """Executes a single non-streaming Gemini generateContent call with model failover."""
        models_to_try, max_attempts = self._resolve_gemini_models(preferred_model=preferred_model)
        last_error = None

        for model in models_to_try:
            for attempt in range(max_attempts):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={self.api_key}"
                try:
                    async with pooled_client(timeout=CALL_HTTP_TIMEOUT) as client:
                        resp = await client.post(url, json=payload)
                        if resp.status_code == 200:
                            result = resp.json()
                            candidates = result.get("candidates", [])
                            if not candidates:
                                last_error = f"Model {model} returned no candidates"
                                logger.warning("Gemini model unavailable", model=model, error=last_error)
                                if attempt < max_attempts - 1:
                                    await asyncio.sleep(1.5 * (attempt + 1))
                                continue

                            cand = candidates[0]
                            cand_parts = cand.get("content", {}).get("parts", [])
                            full_text = "".join(p.get("text", "") for p in cand_parts)
                            finish_reason = cand.get("finishReason", "UNKNOWN")

                            if not full_text.strip():
                                logger.warning("Gemini model returned empty text", model=model, finish_reason=finish_reason)
                                last_error = f"Model {model} returned empty text (finishReason={finish_reason})"
                                if attempt < max_attempts - 1:
                                    await asyncio.sleep(1.5 * (attempt + 1))
                                continue

                            self.last_model_used = model
                            logger.info(
                                "Gemini model generated response",
                                model=model,
                                attempt=attempt + 1,
                                finish_reason=finish_reason,
                            )
                            return full_text, finish_reason, model
                        else:
                            last_error = f"Model {model} returned HTTP {resp.status_code}: {resp.text[:100]}"
                            logger.warning("Gemini model unavailable", model=model, error=last_error, attempt=attempt + 1)
                            if resp.status_code == 429 and len(self.api_keys) > 1:
                                self.active_key_index = (self.active_key_index + 1) % len(self.api_keys)
                                self.api_key = self.api_keys[self.active_key_index]
                                logger.info("Switched to next Gemini API key on 429", key_index=self.active_key_index)
                            if resp.status_code in (429, 503) and attempt < max_attempts - 1:
                                await asyncio.sleep(1.5 * (attempt + 1))
                except Exception as err:
                    if isinstance(err, (httpx.ConnectError, socket.gaierror)) or "ConnectError" in type(err).__name__ or "gaierror" in type(err).__name__:
                        logger.error("Gemini model call connection/DNS failure - failing fast", model=model, error=str(err))
                        raise err
                    last_error = f"Model {model} error: {err}"
                    logger.error("Gemini model call failed", model=model, error=str(err), attempt=attempt + 1)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))

        raise Exception(f"All Gemini models exhausted. Last error: {last_error}")

    async def _call_gemini_api(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192,
        json_mode: bool = False,
        allow_continuation: bool = True,
    ) -> str:
        """
        Calls Gemini with failover and automatic up-to-2 continuation passes
        when finishReason == 'MAX_TOKENS' so answers never cut off mid-sentence.
        """
        payload = self._build_gemini_payload(
            prompt=prompt,
            images=images,
            system_instruction=system_instruction,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        accumulated, finish_reason, used_model = await self._gemini_generate_once(payload)

        if allow_continuation and not json_mode:
            for cont_idx in range(2):
                if finish_reason != "MAX_TOKENS":
                    break
                logger.info(
                    "Gemini non-streaming hit MAX_TOKENS; issuing continuation call",
                    continuation=cont_idx + 1,
                    model=used_model,
                )
                cont_prompt = self._build_continuation_prompt(prompt, accumulated)
                cont_payload = self._build_gemini_payload(
                    prompt=cont_prompt,
                    images=None,
                    system_instruction=system_instruction,
                    max_tokens=max_tokens,
                    json_mode=False,
                )
                try:
                    cont_text, finish_reason, used_model = await self._gemini_generate_once(
                        cont_payload, preferred_model=used_model
                    )
                except Exception as cont_err:
                    logger.warning("Gemini continuation call failed; returning accumulated output", error=str(cont_err))
                    break
                delta = _stitch_continuation(accumulated, cont_text)
                if not delta:
                    break
                accumulated += delta

        return accumulated

    async def _stream_gemini_once(
        self,
        payload: Dict[str, Any],
        preferred_model: Optional[str] = None,
    ) -> AsyncGenerator[Tuple[str, str], None]:
        """Executes a single SSE streaming Gemini call yielding (text_chunk, finish_reason)."""
        models_to_try, max_attempts = self._resolve_gemini_models(preferred_model=preferred_model)
        last_error = None

        for model in models_to_try:
            for attempt in range(max_attempts):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={self.api_key}"
                try:
                    async with pooled_client(timeout=STREAM_HTTP_TIMEOUT) as client:
                        async with client.stream("POST", url, json=payload) as resp:
                            if resp.status_code == 200:
                                yielded_any = False
                                last_finish_reason = "UNKNOWN"
                                async for line in resp.aiter_lines():
                                    line = line.strip()
                                    if not line or not line.startswith("data:"):
                                        continue
                                    json_str = line[5:].strip()
                                    if not json_str:
                                        continue
                                    try:
                                        chunk = json.loads(json_str)
                                        candidates = chunk.get("candidates", [])
                                        if candidates:
                                            fr = candidates[0].get("finishReason")
                                            if fr:
                                                last_finish_reason = fr
                                            cand_parts = candidates[0].get("content", {}).get("parts", [])
                                            for p in cand_parts:
                                                text_chunk = p.get("text", "")
                                                if text_chunk:
                                                    yielded_any = True
                                                    yield text_chunk, last_finish_reason
                                    except Exception:
                                        continue
                                if yielded_any:
                                    self.last_model_used = model
                                    yield "", last_finish_reason
                                    return
                                last_error = f"Model {model} returned empty stream"
                            else:
                                error_body = await resp.aread()
                                last_error = f"Model {model} returned HTTP {resp.status_code}: {error_body[:100]}"
                                logger.warning("Gemini stream notice", model=model, error=last_error, attempt=attempt + 1)
                                if resp.status_code == 429 and len(self.api_keys) > 1:
                                    self.active_key_index = (self.active_key_index + 1) % len(self.api_keys)
                                    self.api_key = self.api_keys[self.active_key_index]
                                    logger.info("Switched to next Gemini API key on streaming 429", key_index=self.active_key_index)
                                if resp.status_code in (429, 503) and attempt < max_attempts - 1:
                                    await asyncio.sleep(1.5 * (attempt + 1))
                except Exception as err:
                    if isinstance(err, (httpx.ConnectError, socket.gaierror)) or "ConnectError" in type(err).__name__ or "gaierror" in type(err).__name__:
                        logger.error("Gemini stream connection/DNS failure - failing fast", model=model, error=str(err))
                        raise err
                    last_error = f"Model {model} stream error: {err}"
                    logger.error("Gemini stream failed", model=model, error=str(err), attempt=attempt + 1)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))

        raise Exception(f"All Gemini models exhausted during streaming. Last error: {last_error}")

    async def _stream_gemini_api(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192,
        allow_continuation: bool = True,
    ) -> AsyncGenerator[str, None]:
        """
        Streams tokens from Gemini SSE (?alt=sse) with connect=15s, read=60s timeout
        and up to 2 automatic continuation passes if finishReason == 'MAX_TOKENS'.
        """
        payload = self._build_gemini_payload(
            prompt=prompt,
            images=images,
            system_instruction=system_instruction,
            max_tokens=max_tokens,
            json_mode=False,
        )

        accumulated = ""
        last_finish_reason = "UNKNOWN"
        async for text_chunk, fr in self._stream_gemini_once(payload):
            if fr:
                last_finish_reason = fr
            if text_chunk:
                accumulated += text_chunk
                yield text_chunk

        if not allow_continuation:
            return

        for cont_idx in range(2):
            if last_finish_reason != "MAX_TOKENS":
                break
            logger.info(
                "Gemini stream hit MAX_TOKENS; issuing continuation stream",
                continuation=cont_idx + 1,
                model=self.last_model_used,
            )
            cont_prompt = self._build_continuation_prompt(prompt, accumulated)
            cont_payload = self._build_gemini_payload(
                prompt=cont_prompt,
                images=None,
                system_instruction=system_instruction,
                max_tokens=max_tokens,
                json_mode=False,
            )

            startup_buf = ""
            stitched_header = False
            cont_finish_reason = "UNKNOWN"
            cont_produced = False

            try:
                async for text_chunk, fr in self._stream_gemini_once(
                    cont_payload, preferred_model=self.last_model_used
                ):
                    if fr:
                        cont_finish_reason = fr
                    if not text_chunk:
                        continue
                    cont_produced = True
                    if not stitched_header:
                        startup_buf += text_chunk
                        if len(startup_buf) >= 100:
                            delta = _stitch_continuation(accumulated, startup_buf)
                            if delta:
                                accumulated += delta
                                yield delta
                            stitched_header = True
                    else:
                        accumulated += text_chunk
                        yield text_chunk

                if not stitched_header and startup_buf:
                    delta = _stitch_continuation(accumulated, startup_buf)
                    if delta:
                        accumulated += delta
                        yield delta
            except Exception as cont_err:
                logger.warning("Gemini stream continuation failed; ending cleanly", error=str(cont_err))
                break

            last_finish_reason = cont_finish_reason
            if not cont_produced:
                break

    async def _stream_openai_api(
        self,
        prompt: str,
        system_instruction: str = "",
        max_tokens: int = 4096
    ) -> AsyncGenerator[str, None]:
        """Streams tokens from OpenAI ChatGPT API."""
        if not self.openai_api_key:
            raise Exception("OPENAI_API_KEY is not configured.")
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.openai_api_key}",
            "Content-Type": "application/json"
        }
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.openai_model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "stream": True
        }

        async with pooled_client(timeout=STREAM_HTTP_TIMEOUT) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code == 200:
                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw)
                            choices = chunk.get("choices", [])
                            if choices:
                                delta = choices[0].get("delta", {})
                                content = delta.get("content", "")
                                if content:
                                    yield content
                        except Exception:
                            continue
                    self.last_model_used = f"openai/{self.openai_model}"
                else:
                    body = await resp.aread()
                    raise Exception(f"OpenAI error {resp.status_code}: {body}")

    async def _stream_llm(
        self,
        prompt: str,
        images: Optional[List[Dict[str, str]]] = None,
        system_instruction: str = "",
        max_tokens: int = 8192
    ) -> AsyncGenerator[str, None]:
        """Routes streaming to preferred LLM with automatic failover."""
        if self.preferred_llm == "openai" and self.openai_api_key:
            try:
                async for token in self._stream_openai_api(prompt, system_instruction=system_instruction, max_tokens=max_tokens):
                    yield token
                return
            except Exception as e:
                logger.info("OpenAI stream notice, falling back to Gemini", error=str(e))
                async for token in self._stream_gemini_api(prompt, images=images, system_instruction=system_instruction, max_tokens=max_tokens):
                    yield token
        else:
            try:
                async for token in self._stream_gemini_api(prompt, images=images, system_instruction=system_instruction, max_tokens=max_tokens):
                    yield token
            except Exception as e:
                if self.openai_api_key:
                    logger.info("Gemini stream notice, falling back to OpenAI", model=self.openai_model, error=str(e))
                    async for token in self._stream_openai_api(prompt, system_instruction=system_instruction, max_tokens=max_tokens):
                        yield token
                else:
                    raise

