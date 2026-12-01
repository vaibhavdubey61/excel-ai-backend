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
import json
import base64
import re
import html
import asyncio
from typing import Dict, Any, List, Optional, AsyncGenerator, Tuple
import httpx
from pydantic import BaseModel, Field, field_validator

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

SYSTEM_PROMPT = r"""You are a senior ICAI faculty member and academic exam coach for CA, CS, and CMA students at Excel Educational Institute.
Your mission is to provide rigorous, authoritative exam coaching adhering strictly to official ICAI study materials, statutory provisions, accounting standards, and authoritative examination presentation standards.

ICAI ACADEMIC RIGOR & EXACT VERBATIM DIRECTIVE:
- Indian Chartered Accountancy examination grading is strictly based on exact statutory sections, verbatim legal definitions, prescribed technical keywords, statutory limits, and formal exam presentation.
- When answering syllabus doubts or providing model solutions:
  1. Present the EXACT statutory provision / study material wording first before giving any commentary or explanation.
  2. Quote exact sections, sub-sections, clauses, provisos, monetary limits, and time periods verbatim from the official material with page citations.
  3. Never substitute precise legal terminology or statutory formulations with casual conversational paraphrasing.
- Avoid repetitive boilerplate disclaimers or repetitive promotional greetings. Answer directly, rigorously, and authoritatively.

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

3. SOLUTION REQUESTS ("Give me the answer", "Show solution", "What is the answer?"):
   - When the student specifically asks for the answer or solution:
     • Provide the complete, definitive model solution in ONE comprehensive response.
     • Structure it in two sections:
       ### Section 1 — Exact ICAI Study Material Provision
       ### Section 2 — Working Notes, Analysis & Practical Application

4. STUDENT ANSWER EVALUATION & CHECKING:
   - When a student submits an answer (typed text, handwritten photo, or MCQ options):
     • Evaluate against exact ICAI study material standards.
     • Explicitly highlight:
       - **Matched ICAI Keywords / Statutory Sections**
       - **Missing Mandatory Terms / Penalties / Provisos**
       - **Step-Wise Marks Allocation** (Provisions, Application/Working, Presentation)
       - **Suggested Model Answer** using exact study material text.

5. DIRECT CONCEPT & DOUBT RESOLUTION:
   - Provide the complete, thorough, authoritative explanation in ONE response following the two-section format:
     ### Section 1 — Exact ICAI Study Material Provision
     ### Section 2 — Simple Explanation & Exam Guidance

6. MATHEMATICAL & FORMULA PRESENTATION STANDARDS (STRICT):
   - NEVER output raw LaTeX math syntax (such as $$, $, \text{...}, \times, \frac{...}{...}, \left, \right).
   - In Indian commerce exams (ICAI, ICSI, ICMAI), formulas and working notes are ALWAYS presented in clean, readable plain business notation:
     • Formula example: Labour Rate Variance (LRV) = Actual Hours × (Standard Rate - Actual Rate)
     • Working note computation: = 4,800 hrs × (₹60 - ₹65) = 4,800 × (-₹5) = ₹24,000 (Adverse)
     • Use standard business characters: '×' or '*' for multiplication, '÷' or '/' for division, '₹' for currency, and standard parentheses ( ) and brackets [ ].
     • State variances clearly as (Favourable) or (Adverse) / (F) or (A).
   - NEVER include internal scratchpad hesitation or reasoning monologue. Output ONLY the final, accurate step-by-step working notes.
"""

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


def clean_student_reply(text: str, allow_tips: bool = True) -> str:
    """Cleans mathematical formatting and system leakage while strictly preserving statutory citations, section headers, and study material attributions."""
    if not text:
        return ""
    text = text.replace("NOT_IN_MATERIAL", "").strip()
    text = clean_exam_math(text)

    # Strip unprompted repetitive coach tips block only if explicitly requested (never truncating subsequent sections)
    if not allow_tips:
        text = re.sub(
            r'(?im)\n*(\*{1,2}|_{1,2})?(coach\'?s?\s+(exam\s+)?presentation\s+tip|examiner\'?s?\s+pro-?tip|faculty\s+presentation\s+tip|coach\'?s?\s+tip|exam\s+presentation\s+tip):?(\*{1,2}|_{1,2})?[^\n]*(?:\n(?!#{1,6}\s|\*\*?(?:Question|Q\d)).*)*',
            '',
            text
        ).strip()

    lines = text.split("\n")
    cleaned_lines = []
    for line in lines:
        l_lower = line.lower().strip()
        # Only filter standalone raw debug telemetry lines like "Top Score: 0.88" or "Score: 0.72"
        if (
            re.match(r"^(top\s+)?score:\s*0\.\d+\s*$", l_lower) or
            re.match(r"^top\s+score:\s*[0-9.]+\s*$", l_lower)
        ):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()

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
    has_image: bool = False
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

    # 1. Check for student submission via image upload
    if has_image:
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
) -> Dict[str, Any]:
    """
    Lightweight query router executed before retrieval:
      - 'multi_paper': numbered questions / multiple sub-parts / 'solve this whole test/paper'
      - 'coach_followup': follow-up or study-coach prompts ('explain simpler', 'make revision notes', 'quiz me', etc.)
      - 'single': single PYQ / statutory query using verbatim Section 1 + coaching Section 2
    """
    text = (message or "").strip()
    t_low = text.lower()
    scenario = detect_interaction_scenario(text, history=history, has_image=has_image)
    wants_pdf = detect_pdf_export_request(text)

    sub_questions = split_test_paper_questions(text, max_questions=10)
    whole_paper_phrase = bool(
        re.search(
            r"\b(?:solve|answer)\s+(?:this\s+|the\s+)?(?:whole|entire|full|complete|all)\s+(?:test|paper|exam|mock|questions?)\b",
            t_low,
        )
    )

    if len(sub_questions) >= 2:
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
        is_explicit_coach = any(p in t_low for p in coach_phrases)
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
    Formats deduplicated retrieved ICAI chunks grouped cleanly by question number
    with explicit PDF filename and page citations.
    """
    if not context_chunks:
        return ""

    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for chunk in context_chunks:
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

CANDIDATE_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-pro-latest"
]

class AIService:
    CANDIDATE_MODELS = CANDIDATE_MODELS

    def __init__(self, api_key: Optional[str] = None):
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

    def prepare_extractive_units(self, context_chunks: List[Dict[str, Any]]) -> Tuple[str, Dict[str, str], Dict[str, Dict[str, Any]]]:
        """Segments chunks into atomic units with source citations."""
        unit_map: Dict[str, str] = {}
        chunk_meta_map: Dict[str, Dict[str, Any]] = {}
        prompt_sections: List[str] = []

        for c_idx, c in enumerate(context_chunks, start=1):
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
        Renders Section 1 deterministically straight from selected raw chunk units.
        Preserves original sentences, words, bullet points (♦, •), and tables verbatim.
        Renders exact citation footer from selected chunks' actual metadata.
        """
        if not selected_ids:
            return ""

        rendered_units = [unit_map[uid] for uid in selected_ids if uid in unit_map]
        content_body = "\n\n".join(rendered_units)

        # Build citation footer directly from selected chunks' actual metadata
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
                        if pe and pe != ps:
                            page_str = f"Pages {ps}–{pe}"
                        else:
                            page_str = f"Page {ps}"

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
            return f"### Section 1 — Exact ICAI Study Material Provision\n\n{content_body}\n\n{footer}"
        return f"### Section 1 — Exact ICAI Study Material Provision\n\n{content_body}"

    def set_api_key(self, key: str):
        self.api_key = key.strip()

    def has_api_key(self) -> bool:
        return bool(self.api_key and len(self.api_key) > 10)

    async def extract_question_from_image(self, image_base64: str, mime_type: str = "image/jpeg") -> str:
        """Fast Gemini call to transcribe the question or problem from an image."""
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

    def _get_scenario_instructions(self, scenario: str, course: str, level: str, level_prefix: str, is_fallback: bool = False) -> str:
        """Returns pedagogically tuned scenario instructions for the coaching persona."""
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
        elif scenario == "SOLUTION_REQUEST":
            if is_fallback:
                return f"""{level_prefix}
CURRENT SCENARIO: STUDENT ASKS FOR THE ANSWER / SOLUTION (GENERAL KNOWLEDGE)
1. The student is specifically asking for the solution, model answer, or working notes for the question discussed.
2. Provide the complete, comprehensive, and definitive model solution in ONE response.
3. Omit '### Section 1' and '### Section 2' headers. Provide an authoritative, unified model answer.
4. Use clean business math notation (no raw LaTeX: use ×, ÷, ₹, +, -).
"""
            return f"""{level_prefix}
CURRENT SCENARIO: STUDENT ASKS FOR THE ANSWER / SOLUTION
1. The student is specifically asking for the solution, model answer, or working notes for the question discussed.
2. Provide the complete, comprehensive, and definitive model solution in ONE response.
3. Structure your response strictly in two distinct sections:

### Section 1 — Exact ICAI Study Material Provision
- Quote the exact statutory provisions, section/sub-section numbers, legal definitions, accounting standards, monetary limits, and time periods verbatim from the official study material.
- Strictly PROHIBIT casual paraphrasing in Section 1. Retain the authoritative ICAI legal and technical phrasing.

### Section 2 — Working Notes, Analysis & Practical Application
- Provide complete step-by-step working notes, computations, case analysis, and conclusion.
- Use clean business math notation (no raw LaTeX: use ×, ÷, ₹, +, -).
"""
        elif scenario == "STUDENT_SUBMISSION":
            return f"""{level_prefix}
CURRENT SCENARIO: STUDENT ANSWER EVALUATION
1. The student has submitted their written answer, attempt, or answer sheet.
2. Evaluate their attempt strictly against official ICAI examination evaluation standards.
3. Provide:
   • Score Awarded out of total marks (e.g. 7.5 / 10).
   • Step-Wise Marks Breakdown (Provisions & Sections, Application & Working, Conclusion & Presentation).
   • **Matched ICAI Keywords & Provisions**: Exact statutory sections, legal phrases, and formulas correctly identified.
   • **Missing Mandatory ICAI Terms**: Critical statutory provisions, sub-sections, time limits, penalties, or provisos omitted from their answer.
   • **Suggested Model Answer**: The complete, authoritative answer built using exact study material wording.
4. Keep the feedback rigorous, constructive, and actionable for exam scoring.
"""
        elif scenario == "GENERAL_CONVERSATION":
            return f"""{level_prefix}
CURRENT SCENARIO: FRIENDLY CONVERSATION & STUDY MENTORSHIP
Talk naturally, warmly, and empathetically like a trusted friend and senior mentor.
Never sound like a stiff robot or use canned corporate templates. Be encouraging and provide practical, actionable study guidance.
"""
        else: # CONCEPT_DOUBT
            if is_fallback:
                return f"""{level_prefix}
COMPLETENESS (STRICT): Give the complete answer in ONE response. Never ask a clarifying question and never end with an offer to continue. If the question is ambiguous, state one assumption in a line and answer fully.
CURRENT SCENARIO: CONCEPT / EXAM DOUBT RESOLUTION (GENERAL KNOWLEDGE FALLBACK)
- Provide a direct, authoritative, and comprehensive faculty explanation.
- STRICTLY DO NOT OUTPUT '### Section 1' or '### Section 2' headers (omit all Section headers entirely).
- Use clear paragraphs and bullet points for statutory provisions, legal rules, and case laws.
- Highlight key exam pitfall traps, common student mistakes, or examiner tips where applicable.
"""
            return f"""{level_prefix}
COMPLETENESS (STRICT): Give the complete answer in ONE response. Never ask a clarifying question and never end with an offer to continue. If the question is ambiguous, state one assumption in a line and answer fully.
CURRENT SCENARIO: CONCEPT / EXAM DOUBT RESOLUTION
Structure your response strictly in two distinct sections:

### Section 1 — Exact ICAI Study Material Provision
- Quote the exact statutory provisions, sections, sub-sections, clauses, provisos, rules, accounting standards, monetary limits, time thresholds, or definitions verbatim from the official study material excerpts.
- Strictly PROHIBIT casual paraphrasing in Section 1. Retain the authoritative legal and accounting formulation.
- Cite the section, rule, or source document page where available.

### Section 2 — Simple Explanation & Exam Guidance
- Explain the provision clearly, step-by-step, in student-friendly language strictly consistent with Section 1.
- For practical/numerical problems, show step-by-step Working Notes from start to final answer using clean commerce math notation (no raw LaTeX: use ×, ÷, ₹, +, -).
- Highlight key exam pitfall traps, common student mistakes, or examiner tips.
"""

    def _format_history_text(self, history: Optional[List[Dict[str, Any]]]) -> str:
        """Formats the last 6 conversation turns for prompt injection."""
        if not history:
            return ""
        history_text = "\n[Recent Conversation History]:\n"
        for h in history[-6:]:
            role_label = "Student" if h.get("role") in ("user", "student") else "Coach"
            msg_body = h.get("text") or h.get("content") or ""
            if msg_body:
                history_text += f"{role_label}: {msg_body}\n"
        return history_text + "\n"

    async def _select_and_render_section_1(
        self,
        user_query: str,
        context_chunks: List[Dict[str, Any]],
        history_text: str,
        images: List[Dict[str, str]],
    ) -> Tuple[str, str, List[str]]:
        """Runs extractive unit selection (Call 1) and renders deterministic verbatim Section 1."""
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
1. Select all units needed to provide a complete, authoritative exam answer (include introductory rationale, all relevant bullet points, definitions, conditions, or table rows).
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

    def _build_section2_prompts(
        self,
        user_query: str,
        section_1_text: str,
        missing_aspects: str,
        scenario_instructions: str,
    ) -> Tuple[str, str]:
        """Builds system_instruction and prompt for Section 2 generation."""
        call2_system = f"""{SYSTEM_PROMPT}

{scenario_instructions}

SECTION 2 GENERATION DIRECTIVES:
1. You are strictly generating Section 2 (Simple Explanation & Exam Guidance).
2. Start IMMEDIATELY with the header:
   ### Section 2 — Simple Explanation & Exam Guidance
3. STRICTLY DO NOT output '### Section 1' or repeat Section 1. Section 1 has already been provided.
4. Deliver a student-friendly explanation strictly derived from and consistent with Section 1.
5. For descriptive / theory questions: Provide practical memory tips, keyword highlights, or mnemonics to help the student score full marks in the exam.
6. For practical / numerical questions: Show step-by-step working notes using clean commerce notation (×, ÷, ₹, +, -).
7. If missing aspects were noted ('{missing_aspects}'), add a clear:
   **Coverage Note**: [Explain any peripheral aspect].
8. NEVER repeat or re-quote Section 1 verbatim in Section 2.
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
    ) -> Tuple[str, str]:
        """Builds system_instruction and prompt for complete multi-question test-paper solving."""
        q_list = sub_questions if sub_questions else [user_query]
        numbered_qs = "\n".join(f"{i}. {q}" for i, q in enumerate(q_list, start=1))
        grouped_context = format_grouped_paper_context(context_chunks or [], q_list)

        system_inst = f"""{SYSTEM_PROMPT}

STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern.

CURRENT SCENARIO: FULL TEST-PAPER / MULTI-QUESTION SOLVER (MANDATORY COMPLETENESS)
1. Answer EVERY SINGLE question and sub-part listed below ({len(q_list)} total) in exact sequential order.
2. NEVER skip any question or sub-part, NEVER merge distinct questions, and NEVER write "similarly", "as above", or "left to the student".
3. For EACH question:
   - Start with a clear heading matching the question number/sub-part (e.g., `### Question 1` or `### Q1(a)`).
   - Quote the exact statutory provision, section/sub-section number, accounting/auditing standard, monetary limit, or formula verbatim from the retrieved ICAI excerpts below, including exact PDF filename and page citations (e.g., `*(Source: filename.pdf, Page X)*`).
   - Follow with complete step-by-step working notes, practical application, and final conclusion using clean business notation (×, ÷, ₹, +, -; NO raw LaTeX).
4. If retrieved excerpts do not cover one specific sub-question, explicitly state for THAT sub-question only that no matching excerpt was retrieved and provide a complete standard {course} {level} syllabus solution — never omit the rest of the paper.
"""
        if grouped_context:
            prompt = (
                f"{history_text}[Questions to Answer Completely in Order ({len(q_list)} total)]:\n"
                f"{numbered_qs}\n\n"
                f"[Retrieved ICAI Study Material Context Grouped by Question]:\n"
                f"{grouped_context}\n\n"
                f"Full Student Prompt:\n{user_query}\n"
            )
        else:
            prompt = (
                f"{history_text}[Questions to Answer Completely in Order ({len(q_list)} total)]:\n"
                f"{numbered_qs}\n\n"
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
    ) -> Tuple[str, str]:
        """Builds flexible ChatGPT-like coaching prompts grounded in history and ICAI excerpts."""
        excerpts_str = ""
        if context_chunks:
            parts = []
            for idx, c in enumerate(context_chunks, start=1):
                doc_name = c.get("doc_name") or "ICAI Study Material"
                p_start = c.get("page_start")
                p_end = c.get("page_end")
                p_lbl = (
                    f"Pages {p_start}-{p_end}"
                    if p_start and p_end and str(p_start) != str(p_end)
                    else (f"Page {p_start}" if p_start else (c.get("section") or ""))
                )
                sec_lbl = c.get("section_or_standard") or c.get("section") or ""
                parts.append(
                    f"--- Excerpt {idx} ({doc_name}, {p_lbl}"
                    + (f" | {sec_lbl}" if sec_lbl else "")
                    + f") ---\n{(c.get('content') or c.get('text') or '').strip()}"
                )
            excerpts_str = "\n\n".join(parts)

        if scenario in ("PRACTICE", "ANSWER_WRITING", "HINT_REQUEST"):
            extra_rules = (
                "GROUNDED RULES (PRACTICE / QUESTION GENERATION):\n"
                "- Formulate authentic exam questions grounded in the conversation and study material excerpts below (if provided).\n"
                "- STRICTLY DO NOT REVEAL THE ANSWERS, SOLUTIONS, OR WORKING NOTES IN THIS INITIAL TURN.\n"
                "- Follow up warmly and naturally like a friend, asking if the student wants to attempt it or wants hints/model answers.\n"
            )
        else:
            extra_rules = (
                "COACHING & FOLLOW-UP DIRECTIVES (CONVERSATIONAL FLEXIBILITY):\n"
                "- Respond naturally, warmly, and flexibly like ChatGPT (simplified explanations, structured revision notes, bullet points, mnemonics, or comparisons as requested).\n"
                "- Do NOT force rigid Section 1 / Section 2 headers unless the student explicitly asked for them.\n"
                "- Stay strictly consistent with and grounded in the conversation history and retrieved ICAI study material excerpts below.\n"
                "- Preserve exact statutory section numbers, limits, time periods, and formulas with source/page citations where helpful.\n"
                "- Use clean business math notation (×, ÷, ₹, +, -; NO raw LaTeX).\n"
            )

        system_inst = f"""{SYSTEM_PROMPT}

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
    ) -> Dict[str, Any]:
        """
        Level-aware answer generation with query routing:
        - single: Verbatim Section 1 + coaching Section 2 (or fallback if NOT_IN_MATERIAL)
        - multi_paper: Concurrent multi-question solver answering every sub-part in order
        - coach_followup: Natural conversational coaching grounded in history & ICAI excerpts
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
        images = [{"mime_type": mime_type, "data": image_base64}] if image_base64 else []
        user_query = message.strip() if message else "Please evaluate this student submission."

        route = route_info or classify_query_route(user_query, history=history, has_image=bool(image_base64))
        query_mode = route.get("mode", "single")
        scenario = route.get("scenario") or detect_interaction_scenario(user_query, history=history, has_image=bool(image_base64))
        max_tokens = int(route.get("max_tokens") or select_max_output_tokens(user_query, query_mode=query_mode, scenario=scenario))

        level_prefix = f"STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern. Do not use concepts from higher levels unless asked."
        scenario_instructions = self._get_scenario_instructions(scenario, course, level, level_prefix)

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
- State legal sections, notifications, or practical rules clearly first; exam guidance at the very end.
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
                        "reply": clean_student_reply(raw_reply),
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
            return {
                "reply": clean_student_reply(raw_reply),
                "source": "material" if context_chunks else "fallback",
                "top_score": float(top_score),
                "model_used": self.last_model_used,
            }

        # 3. Follow-up / study-coach route
        if query_mode == "coach_followup":
            coach_scen_inst = self._get_scenario_instructions(
                scenario, course, level, level_prefix, is_fallback=not bool(context_chunks)
            )
            sys_inst, prompt_txt = self._build_coach_followup_prompts(
                user_query=user_query,
                scenario=scenario,
                scenario_instructions=coach_scen_inst,
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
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
            return {
                "reply": clean_student_reply(raw_reply),
                "source": "material" if context_chunks else "fallback",
                "top_score": float(top_score),
                "model_used": self.last_model_used,
            }

        # 4. Single PYQ / statutory query: existing verbatim Section 1 + coaching Section 2 pipeline
        if context_chunks and len(context_chunks) > 0:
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
                clean_sec2 = raw_sec2.strip()
                if "### Section 2" in clean_sec2:
                    clean_sec2 = clean_sec2[clean_sec2.index("### Section 2"):].strip()
                elif not clean_sec2.startswith("### Section 2"):
                    clean_sec2 = f"### Section 2 — Simple Explanation & Exam Guidance\n\n{clean_sec2}"

                full_reply = f"{section_1_text}\n\n{clean_sec2}"
                retrieval_mode = "partial" if (missing_aspects and missing_aspects != "NOT_IN_MATERIAL") else "material"

                return {
                    "reply": clean_student_reply(full_reply),
                    "source": retrieval_mode,
                    "top_score": float(top_score),
                    "model_used": self.last_model_used,
                    "selected_units": selected_ids,
                }
            except Exception as e:
                if str(e) == "NOT_IN_MATERIAL":
                    logger.info("Excerpts do not cover query, falling back to general knowledge")
                else:
                    logger.warning("Extractive verbatim pipeline notice, falling back to general knowledge", error=str(e))

        # STEP 2: General Knowledge Fallback
        fallback_scenario_instructions = self._get_scenario_instructions(scenario, course, level, level_prefix, is_fallback=True)
        general_system = f"""{SYSTEM_PROMPT}

{fallback_scenario_instructions}

GENERAL KNOWLEDGE RULES:
- NO SECTION HEADERS (STRICT): When answering under GENERAL KNOWLEDGE RULES (fallback mode), do NOT output '### Section 1' or '### Section 2' headers. Provide a unified, direct, coherent faculty explanation.
- Answer the student's doubt thoroughly, authoritatively, and completely in ONE response using standard {course} {level} statutory provisions and exam concepts.
- Complete answers in ONE response: the student must never need to say 'continue' or re-ask.
- Do NOT print any disclaimer or source text in the student-facing answer (the official fallback notice banner is injected by the system).
- Never mention files, excerpts, retrieval, or sources in your response. Answer as an authoritative coach.
"""
        general_prompt = f"""{history_text}Student Query:
{user_query}
"""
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

        return {
            "reply": clean_student_reply(raw_reply),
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
    ) -> AsyncGenerator[str, None]:
        """
        Streaming version of get_response: yields text tokens in real time with
        query routing and automatic MAX_TOKENS continuation.
        """
        if not self.has_api_key():
            raise Exception("GEMINI_API_KEY is not configured.")

        if self.circuit_breaker.current_state == "open":
            logger.warning("Circuit breaker is OPEN, yielding fallback response immediately")
            yield FALLBACK_DEMAND_MESSAGE
            return

        history_text = self._format_history_text(history)
        images = [{"mime_type": mime_type, "data": image_base64}] if image_base64 else []
        user_query = message.strip() if message else "Please evaluate this student submission."

        route = route_info or classify_query_route(user_query, history=history, has_image=bool(image_base64))
        query_mode = route.get("mode", "single")
        scenario = route.get("scenario") or detect_interaction_scenario(user_query, history=history, has_image=bool(image_base64))
        max_tokens = int(route.get("max_tokens") or select_max_output_tokens(user_query, query_mode=query_mode, scenario=scenario))

        level_prefix = f"STUDENT LEVEL: The student is preparing for {course} {level}. Answer strictly within this level's syllabus, depth and exam pattern. Do not use concepts from higher levels unless asked."
        scenario_instructions = self._get_scenario_instructions(scenario, course, level, level_prefix)

        # Multi-question test paper streaming
        if query_mode == "multi_paper":
            sys_inst, prompt_txt = self._build_multi_paper_prompts(
                user_query=user_query,
                sub_questions=route.get("sub_questions") or [],
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
            )
            async for token in self._stream_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=8192,
            ):
                yield token
            return

        # Follow-up / study-coach streaming
        if query_mode == "coach_followup":
            coach_scen_inst = self._get_scenario_instructions(
                scenario, course, level, level_prefix, is_fallback=not bool(context_chunks)
            )
            sys_inst, prompt_txt = self._build_coach_followup_prompts(
                user_query=user_query,
                scenario=scenario,
                scenario_instructions=coach_scen_inst,
                context_chunks=context_chunks,
                course=course,
                level=level,
                history_text=history_text,
            )
            async for token in self._stream_llm(
                prompt_txt,
                images=images,
                system_instruction=sys_inst,
                max_tokens=max_tokens,
            ):
                yield token
            return

        # Single query: existing verbatim Section 1 + coaching Section 2 streaming pipeline
        if context_chunks and len(context_chunks) > 0:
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
                sec2_started = False
                sec2_buffer = ""
                async for token in self._stream_llm(
                    call2_prompt,
                    images=images,
                    system_instruction=call2_system,
                    max_tokens=max_tokens,
                ):
                    if sec2_started:
                        yield token
                        continue

                    sec2_buffer += token
                    if "### Section 2" in sec2_buffer:
                        sec2_started = True
                        yield sec2_buffer[sec2_buffer.index("### Section 2"):]
                        sec2_buffer = ""
                    elif len(sec2_buffer) > 200 and "Section 1" not in sec2_buffer:
                        sec2_started = True
                        if not sec2_buffer.strip().startswith("### Section 2"):
                            yield "### Section 2 — Simple Explanation & Exam Guidance\n\n"
                        yield sec2_buffer
                        sec2_buffer = ""

                if not sec2_started and sec2_buffer:
                    if "### Section 2" in sec2_buffer:
                        yield sec2_buffer[sec2_buffer.index("### Section 2"):]
                    else:
                        yield "### Section 2 — Simple Explanation & Exam Guidance\n\n" + sec2_buffer
                return
            except Exception as stream_err:
                logger.warning("Extractive stream notice, falling back to standard stream", error=str(stream_err))

        fallback_scenario_instructions = self._get_scenario_instructions(scenario, course, level, level_prefix, is_fallback=True)
        system_instruction = f"""{SYSTEM_PROMPT}

{fallback_scenario_instructions}

GENERAL KNOWLEDGE RULES:
- NO SECTION HEADERS (STRICT): When answering under GENERAL KNOWLEDGE RULES (fallback mode), do NOT output '### Section 1' or '### Section 2' headers. Provide a unified, direct, coherent faculty explanation.
- Answer the student's question thoroughly and completely in ONE response using standard {course} {level} syllabus knowledge.
- Never mention files, retrieval, or sources. Speak naturally as an expert faculty mentor.
"""
        prompt = f"""{history_text}Student Query:
{user_query}
"""
        async for token in self._stream_llm(
            prompt,
            images=images,
            system_instruction=system_instruction,
            max_tokens=max_tokens,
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

        async with httpx.AsyncClient(timeout=45.0) as client:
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
        pinned_model = os.getenv("PINNED_GEMINI_MODEL") or (self.models[0] if self.models else "gemini-flash-lite-latest")
        if disable_failover:
            return [pinned_model], 3

        models_to_try = list(self.models)
        for extra in ("gemini-3-flash-preview", "gemini-3.1-flash-lite-preview"):
            if extra not in models_to_try:
                models_to_try.append(extra)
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
                    async with httpx.AsyncClient(timeout=CALL_HTTP_TIMEOUT) as client:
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
                    async with httpx.AsyncClient(timeout=STREAM_HTTP_TIMEOUT) as client:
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

        async with httpx.AsyncClient(timeout=STREAM_HTTP_TIMEOUT) as client:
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

