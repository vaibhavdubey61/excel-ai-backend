import env_loader  # noqa: F401  (loads .env defaults before any config is read)
from contextlib import asynccontextmanager
import os
import re
import json
import base64
import asyncio
import time
import traceback
from collections import defaultdict
from datetime import datetime
import uuid
import hmac
import csv
import io
from typing import Optional, List, Dict, Any, Tuple
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
import pypdf
import psutil

from rag_engine import RAGEngine, STUDY_MATERIALS_DIR
from ai_service import (
    AIService,
    clean_student_reply,
    _sanitize_fallback_reply,
    FALLBACK_DEMAND_MESSAGE,
    classify_query_route,
    is_pure_pdf_export_followup,
    is_bare_command,
    extract_user_intent_flags,
    sanitize_and_merge_chunks,
    should_refuse_ungrounded,
    STRICT_NOT_IN_MATERIAL_MESSAGE,
)
from cloud_vector_store import CloudVectorStore, PINECONE_INDEX_HOST
from ingest_materials import detect_subject
from reranker import get_reranker, CrossEncoderReranker
from rate_limiter import rate_limiter, get_rate_limiter, InMemoryFallbackLimiter
import db
import syllabus
import video_service
import hybrid_search
import calc_checker
import http_pool
import pdf_parser
import pdf_exporter
from pdf_parser import extract_chunks_from_pdf_stream
import structlog
import logging

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from guardrails import check_input_guardrails, SAFE_CANNED_RESPONSE

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger("excel_ai.app")

# Global in-memory registry for background ingestion jobs
JOBS: Dict[str, Dict[str, Any]] = {}

# Load keys and config from environment or .env
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
PINECONE_KEY = os.getenv("PINECONE_API_KEY", "")
PINECONE_HOST = os.getenv("PINECONE_INDEX_HOST", PINECONE_INDEX_HOST)
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
_IS_PRODUCTION = bool(os.getenv("RENDER")) or os.getenv("ENVIRONMENT", "").strip().lower() in ("production", "prod")
# The default "admin123" is published in .env.example; never accept it on a deployed server.
ADMIN_DISABLED = _IS_PRODUCTION and (not os.getenv("ADMIN_PASSWORD") or ADMIN_PASSWORD == "admin123" or len(ADMIN_PASSWORD) < 12)
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///data/app.db")
MIN_SCORE = float(os.getenv("MIN_SCORE", "0.48"))
MIN_RERANK_SCORE = float(os.getenv("MIN_RERANK_SCORE", "0.01"))
PARTIAL_CUTOFF = float(os.getenv("PARTIAL_CUTOFF", "0.35"))
PINECONE_TOP_K = int(os.getenv("PINECONE_TOP_K", "18"))
RERANK_TOP_K = int(os.getenv("RERANK_TOP_K", "6"))
FALLBACK_BANNER = "> **Note:** Not found in your uploaded ICAI study material — this answer uses general knowledge. Please verify against the official module before using it in an exam.\n\n"

GREETING_PATTERNS = {
    "hello": re.compile(r'^(?:hi|hello|hey|namaste|good\s+(?:morning|afternoon|evening)|greetings)[\s!.,?]*$', re.IGNORECASE),
    "thanks": re.compile(r'^(?:thanks|thank\s+you|thank\s+you\s+so\s+much|thanks\s+a\s+lot|thx)[\s!.,?]*$', re.IGNORECASE),
    "bye": re.compile(r'^(?:bye|goodbye|see\s+you|cya|take\s+care)[\s!.,?]*$', re.IGNORECASE),
    "ok": re.compile(r'^(?:ok|okay|got\s+it|understood|noted|alright)[\s!.,?]*$', re.IGNORECASE)
}

STATUTORY_SYLLABUS_TERMS = {
    "section", "sec", "act", "law", "tax", "gst", "cgst", "sgst", "igst",
    "income", "debenture", "share", "audit", "cost", "standard", "ind as",
    "as ", "sa ", "rule", "provision", "buy-back", "buy back", "consideration",
    "contract", "company", "companies", "balance sheet", "p&l", "ratio",
    "depreciation", "goodwill", "amalgamation", "dividend", "director", "board",
    "meeting", "resolution", "capital", "reserve", "penalty", "appeal", "tribunal"
}

def is_pure_greeting(text: str) -> Tuple[bool, str]:
    cleaned = (text or "").strip()
    words = cleaned.split()
    if not words or len(words) > 4:
        return False, ""
    text_lower = cleaned.lower()
    for term in STATUTORY_SYLLABUS_TERMS:
        if term in text_lower:
            return False, ""
    if GREETING_PATTERNS["hello"].search(cleaned):
        return True, "Hello! How can I help you with your CA, CS, or CMA exam preparation today?"
    if GREETING_PATTERNS["thanks"].search(cleaned):
        return True, "You're very welcome! Feel free to ask if you have any questions from your ICAI study material."
    if GREETING_PATTERNS["bye"].search(cleaned):
        return True, "Goodbye and best of luck with your studies! Come back whenever you need help."
    if GREETING_PATTERNS["ok"].search(cleaned):
        return True, "Glad to help! Let me know whenever you'd like to practice or have another query."
    return False, ""

# Phrases that only make sense relative to the previous question ("what about 44ADA?", "is there any exception?").
RELATIVE_FOLLOWUP_PATTERNS = [
    re.compile(r'^(?:what\s+about|how\s+about|and\s+what\s+about|what\s+if)\b', re.IGNORECASE),
    re.compile(r'^(?:why\s+so|tell\s+me\s+more|break\s+it\s+down)\b', re.IGNORECASE),
    re.compile(r'^(?:is\s+there\s+any\s+(?:exception|limit|proviso|condition))\b', re.IGNORECASE),
    re.compile(r'^(?:in\s+simple\s+words|in\s+layman\s+terms|more\s+details|continue)\b', re.IGNORECASE),
]
# Command verbs that are follow-ups ONLY when they carry no topic of their own
# ("explain again", "give an example") - "Explain AS 22" is a fresh question.
COMMAND_FOLLOWUP_PATTERNS = [
    re.compile(r'^(?:explain|elaborate|simplify|summari[sz]e|clarify|rephrase|repeat|can\s+you\s+explain)\b', re.IGNORECASE),
    re.compile(r'^(?:give|show|provide|make|create|prepare)\s+(?:an?\s+)?(?:example|illustration|case|practical|(?:quick\s+|short\s+)?revision\s+notes|(?:summary\s+)?notes|flashcards)\b', re.IGNORECASE),
    re.compile(r'^(?:quiz\s+me|test\s+me)\b', re.IGNORECASE),
]
REFERENTIAL_FOLLOWUP_PATTERNS = RELATIVE_FOLLOWUP_PATTERNS + COMMAND_FOLLOWUP_PATTERNS

_ANAPHORA_WORDS = {"this", "that", "it", "these", "those", "above", "same", "previous", "last", "earlier"}
_FOLLOWUP_FILLER_WORDS = _ANAPHORA_WORDS | {
    "again", "more", "its", "further", "simpler", "simple", "simply", "please", "pls", "in", "words", "word",
    "detail", "details", "detailed", "the", "once", "a", "an", "me", "with", "example", "examples",
    "illustration", "illustrations", "for", "one", "bit", "little", "briefly", "brief", "short", "shorter",
    "step", "by", "steps", "about", "what", "how", "if", "so", "why", "there", "any", "can", "could", "you",
    "would", "will", "give", "show", "provide", "make", "create", "prepare", "notes", "note", "summary",
    "revision", "quick", "flashcards", "quiz", "test", "tell", "break", "down", "explain", "elaborate",
    "simplify", "summarize", "summarise", "clarify", "rephrase", "repeat", "continue", "layman", "terms",
    "case", "practical", "answer", "point", "points", "your", "my", "and", "or", "of", "to", "on", "is",
    "are", "do", "it's", "thing", "part", "properly", "clearly", "easy", "easier", "language", "hindi",
    "english", "hinglish", "now", "ok", "okay", "yes", "no", "thanks", "thank",
}


def has_substantive_content(text: str) -> bool:
    """True when the message names its own topic (a content word or a section/standard number)."""
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return any(t not in _FOLLOWUP_FILLER_WORDS and (len(t) >= 3 or any(ch.isdigit() for ch in t)) for t in tokens)


def is_referential_followup(text: str) -> bool:
    cleaned = (text or "").strip()
    words = cleaned.split()
    if not words or len(words) > 8:
        return False
    if any(p.search(cleaned) for p in RELATIVE_FOLLOWUP_PATTERNS):
        return True
    if any(p.search(cleaned) for p in COMMAND_FOLLOWUP_PATTERNS):
        tokens = set(re.findall(r"[a-z0-9]+", cleaned.lower()))
        if tokens & _ANAPHORA_WORDS:
            return True
        return not has_substantive_content(cleaned)
    return False

# Initialize database (Postgres when DATABASE_URL is a postgres URL, otherwise local SQLite).
# A failed init is logged, never fatal: answering questions does not depend on the database.
_DB_READY = db.init_db()
logger.info("Database initialised", backend=db.backend(), ok=_DB_READY)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager: initializes distributed Redis rate limiter (fail-open) and handles graceful shutdown."""
    try:
        await rate_limiter.init()
    except Exception as e:
        logger.error("Rate limiter initialization failed", error=str(e))
    # Build/refresh the keyword (FTS5) index from the committed bundles in data/fts/.
    # Render disks are ephemeral, so without this production would run dense-only retrieval.
    try:
        bundle_results = await asyncio.to_thread(hybrid_search.ensure_fts_bundles_loaded)
        logger.info("FTS bundles ready", bundles=bundle_results, fts_rows=hybrid_search.fts_row_counts())
    except Exception as e:
        logger.error("FTS bundle load failed; keyword search may be empty", error=repr(e))
    yield
    try:
        await rate_limiter.close()
    except Exception as e:
        logger.info("Rate limiter close notice", error=str(e))
    try:
        await http_pool.close_shared_clients()
    except Exception:
        pass
    try:
        await asyncio.to_thread(db.close)  # flush queued chat-log writes
    except Exception:
        pass

app = FastAPI(title="Excel AI Coach", version="2.0.0", lifespan=lifespan)

@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    req_id = request.headers.get("x-request-id") or request.headers.get("x-correlation-id") or str(uuid.uuid4())
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=req_id)
    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Anti-caching middleware: ensures users always receive latest frontend UI and scripts without stale browser caching
@app.middleware("http")
async def add_cache_control_headers(request, call_next):
    response = await call_next(request)
    if request.url.path in ["/", "/admin"] or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Backward-compatible references for rate limiting
InMemoryRateLimiter = InMemoryFallbackLimiter
chat_limiter = rate_limiter.fallback_limiter

def _admin_key_matches(key: Optional[str]) -> bool:
    return bool(key) and hmac.compare_digest(str(key).encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))


def verify_admin(request: Request):
    """Enforces simple admin authentication via X-Admin-Key header."""
    if ADMIN_DISABLED:
        raise HTTPException(
            status_code=503,
            detail="Admin is disabled: set a strong ADMIN_PASSWORD (12+ characters, not the default) in the server environment.",
        )
    key = request.headers.get("X-Admin-Key")
    if not _admin_key_matches(key):
        raise HTTPException(status_code=401, detail="Unauthorized: Invalid Admin Key")

# Initialize Cloud Vector Store, Local Fallback, Reranker, and AI Engine
cloud_store = CloudVectorStore(gemini_api_key=GEMINI_KEY, pinecone_api_key=PINECONE_KEY, index_host=PINECONE_HOST)
local_rag = RAGEngine(storage_dir=STUDY_MATERIALS_DIR)
reranker = get_reranker()
ai = AIService(api_key=GEMINI_KEY, cloud_store=cloud_store)

# Bounded per-session attachment memory so follow-ups ('solve', 'explain part b', 'only Q2') retain extracted_text
SESSION_ATTACHMENTS: Dict[str, List[Dict[str, Any]]] = {}
_MAX_ATTACHMENT_SESSIONS = 500


def _record_session_attachment(
    session_key: Optional[str],
    filename: str,
    doc_type: str,
    extracted_text: str,
    questions: Optional[List[str]] = None,
) -> None:
    if not session_key or not extracted_text:
        return
    if session_key not in SESSION_ATTACHMENTS and len(SESSION_ATTACHMENTS) >= _MAX_ATTACHMENT_SESSIONS:
        oldest_key = next(iter(SESSION_ATTACHMENTS))
        SESSION_ATTACHMENTS.pop(oldest_key, None)
    records = SESSION_ATTACHMENTS.setdefault(session_key, [])
    records.append({
        "filename": filename,
        "doc_type": doc_type,
        "extracted_text": extracted_text,
        "questions": list(questions or []),
    })
    if len(records) > 5:
        del records[:-5]


def _get_latest_session_attachment(
    session_key: Optional[str],
    parsed_history: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    # 1. Check explicit extracted_text embedded in client history turns (newest first)
    for item in reversed(parsed_history):
        ext = (item.get("extracted_text") or item.get("attachment_text") or "").strip()
        if ext:
            return {
                "filename": item.get("filename") or item.get("attachment_name") or "",
                "doc_type": item.get("doc_type") or "",
                "extracted_text": ext,
                "questions": item.get("questions") or [],
            }
    # 2. Fall back to server-side session attachment store when session_id was supplied
    if session_key and session_key in SESSION_ATTACHMENTS and SESSION_ATTACHMENTS[session_key]:
        return SESSION_ATTACHMENTS[session_key][-1]
    return None


def _select_targeted_question_text(
    questions: List[str],
    extracted_text: str,
    target_ref: str,
) -> str:
    if not target_ref or not questions:
        return extracted_text
    t_norm = re.sub(r"[^a-z0-9]", "", target_ref.lower())
    num_m = re.match(r"(\d+)", t_norm)
    q_num = num_m.group(1) if num_m else ""
    for q in questions:
        q_low = q.lower()
        if q_num and re.search(rf"\b(?:q(?:uestion)?\.?\s*{q_num}|{q_num}[.)])\b", q_low):
            return q
        if len(t_norm) == 1 and re.search(rf"\({t_norm}\)|^{t_norm}[.)]", q_low):
            return q
    return extracted_text


def _resolve_substantive_history_anchor(
    parsed_history: List[Dict[str, Any]],
    latest_attachment: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Finds the latest substantive question or uploaded attachment in conversation history.
    Returns (anchor_text, anchor_doc_type).
    """
    if latest_attachment and latest_attachment.get("extracted_text"):
        return latest_attachment["extracted_text"].strip(), (latest_attachment.get("doc_type") or "")

    user_turns = [
        item
        for item in parsed_history
        if item.get("role") in ("user", "student")
    ]
    for item in reversed(user_turns[-6:]):
        past_text = (item.get("text") or item.get("content") or "").strip()
        if not past_text:
            continue
        if is_bare_command(past_text) or is_referential_followup(past_text) or is_pure_pdf_export_followup(past_text):
            continue
        is_g, _ = is_pure_greeting(past_text)
        if not is_g and len(past_text.split()) >= 3:
            return past_text, (item.get("doc_type") or "")

    # Also check if Coach posted a practice/case question on the previous turn
    for item in reversed(parsed_history[-4:]):
        if item.get("role") in ("assistant", "coach", "bot"):
            body = (item.get("text") or item.get("content") or "").strip()
            if body and len(body.split()) >= 8:
                return body[:1500], ""

    return "", ""

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def serve_index():
    """Serves the clean student ChatGPT-style chat app."""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return {"message": "Excel AI is online."}


@app.get("/admin")
async def serve_admin(request: Request):
    """Serves the clean drag-and-drop Study Material Manager for teachers/institute."""
    admin_key = request.headers.get("X-Admin-Key")
    if admin_key and not _admin_key_matches(admin_key):
        raise HTTPException(status_code=401, detail="Unauthorized: Invalid Admin Key")
    admin_path = os.path.join(STATIC_DIR, "admin.html")
    if os.path.exists(admin_path):
        return FileResponse(admin_path)
    return {"message": "Admin portal is loading."}


@app.get("/ops")
def serve_ops():
    ops_path = os.path.join(STATIC_DIR, "ops.html")
    if os.path.exists(ops_path):
        return FileResponse(ops_path)
    return {"message": "Ops dashboard is loading."}


def _reranker_fallback_chunks(
    candidates: List[Dict[str, Any]],
    limit: int,
    fallback_slice: int = 0,
) -> List[Dict[str, Any]]:
    """
    Converts raw retrieval candidates into passthrough-ranked chunks when reranker.rerank() fails,
    preserving dense/FTS score as rerank_score so _resolve_source_mode never reads 0.0.
    """
    sorted_cands = sorted(
        candidates,
        key=lambda c: float(c.get("score", c.get("relevance_score", 0.0)) or 0.0),
        reverse=True,
    )
    selected = [
        c for c in sorted_cands
        if float(c.get("score", c.get("relevance_score", 0.0)) or 0.0) >= MIN_SCORE
    ][:limit]
    if not selected and fallback_slice > 0:
        selected = sorted_cands[:fallback_slice]

    out: List[Dict[str, Any]] = []
    for c in selected:
        c_copy = dict(c)
        base_score = float(c_copy.get("score", c_copy.get("relevance_score", 0.0)) or 0.0)
        if c_copy.get("rerank_score") is None:
            c_copy["rerank_score"] = base_score
        c_copy["reranked"] = False
        out.append(c_copy)
    return out


async def _retrieve_and_rerank_context(
    search_query: str,
    route_info: Dict[str, Any],
    ns: str,
    l_norm: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool, bool, Dict[str, Any]]:
    """
    Executes single-query or concurrent multi-question hybrid retrieval + reranking.
    Returns (candidate_chunks, final_chunks, retrieval_ok, retrieval_errored, retrieval_meta).
    """
    candidate_chunks: List[Dict[str, Any]] = []
    final_chunks: List[Dict[str, Any]] = []
    retrieval_ok = True
    retrieval_errored = False
    retrieval_meta: Dict[str, Any] = {}

    if not search_query:
        return candidate_chunks, final_chunks, retrieval_ok, retrieval_errored, retrieval_meta

    query_mode = route_info.get("mode", "single")
    sub_questions = route_info.get("sub_questions") or []

    if query_mode == "multi_paper" and sub_questions:
        sub_qs = sub_questions[:10]
        sub_metas: List[Dict[str, Any]] = [{} for _ in sub_qs]
        tasks = [
            hybrid_search.hybrid_retrieve(
                query=sq,
                cloud_store=cloud_store,
                namespace=ns,
                level=l_norm,
                top_k=5,
                db_path=hybrid_search.get_fts_db_path(),
                meta=sub_metas[idx],
            )
            for idx, sq in enumerate(sub_qs)
        ]
        try:
            sub_results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=35.0,
            )
        except Exception as e:
            logger.warning(
                "Multi-paper concurrent retrieval timeout/error",
                namespace=ns,
                error=repr(e),
            )
            return [], [], False, True, {"dense_ok": False, "fts_ok": False, "fts_count": 0, "retrieval_degraded": False}

        merged_by_key: Dict[str, Dict[str, Any]] = {}
        merged_order: List[str] = []
        any_error = False

        for q_idx, (sq, sub_res) in enumerate(zip(sub_qs, sub_results), start=1):
            if isinstance(sub_res, Exception):
                any_error = True
                logger.warning("Sub-question retrieval error", q_idx=q_idx, error=repr(sub_res))
                continue
            sub_cands = list(sub_res or [])
            candidate_chunks.extend(sub_cands)
            if not sub_cands:
                continue
            try:
                sub_ranked = await reranker.rerank(
                    query=sq,
                    chunks=sub_cands,
                    top_k=4,
                    min_rerank_score=MIN_RERANK_SCORE,
                )
            except Exception as sub_r_err:
                logger.warning("Sub-question reranker warning, using dense fallback", q_idx=q_idx, error=str(sub_r_err))
                sub_ranked = _reranker_fallback_chunks(sub_cands, limit=4, fallback_slice=3)

            for c in sub_ranked:
                key = str(
                    c.get("id")
                    or f"{c.get('doc_name', '')}:{c.get('page_start', '')}:{(c.get('content') or '')[:80]}"
                )
                if key in merged_by_key:
                    existing = merged_by_key[key]
                    if q_idx not in existing["matched_questions"]:
                        existing["matched_questions"].append(q_idx)
                    if float(c.get("rerank_score", c.get("score", 0.0))) > float(existing.get("rerank_score", existing.get("score", 0.0))):
                        existing["rerank_score"] = c.get("rerank_score", existing.get("rerank_score"))
                else:
                    copy_c = dict(c)
                    copy_c["question_index"] = q_idx
                    copy_c["question_label"] = f"Q{q_idx}"
                    copy_c["sub_question"] = sq
                    copy_c["matched_questions"] = [q_idx]
                    merged_by_key[key] = copy_c
                    merged_order.append(key)

        final_chunks = [merged_by_key[k] for k in merged_order]
        dense_ok = any(m.get("dense_ok", True) for m in sub_metas) if not any_error else False
        fts_ok = any(m.get("fts_ok", True) for m in sub_metas) if not any_error else False
        fts_count = sum(int(m.get("fts_count", 0) or 0) for m in sub_metas)
        any_sub_error = any_error or any((not m.get("dense_ok", True)) or (not m.get("fts_ok", True)) for m in sub_metas)
        retrieval_meta = {
            "dense_ok": dense_ok,
            "fts_ok": fts_ok,
            "fts_count": fts_count,
            "retrieval_degraded": any(m.get("retrieval_degraded", False) for m in sub_metas),
            "sub_questions_count": len(sub_qs),
        }
        if (not dense_ok and fts_count == 0) or (any_sub_error and not candidate_chunks):
            retrieval_ok = False
            retrieval_errored = True
        return candidate_chunks, final_chunks, retrieval_ok, retrieval_errored, retrieval_meta

    # Single query or follow-up route
    try:
        raw_chunks = await asyncio.wait_for(
            hybrid_search.hybrid_retrieve(
                query=search_query,
                cloud_store=cloud_store,
                namespace=ns,
                level=l_norm,
                top_k=PINECONE_TOP_K,
                db_path=hybrid_search.get_fts_db_path(),
                meta=retrieval_meta,
            ),
            timeout=25.0,
        )
        candidate_chunks = list(raw_chunks)
    except Exception as e:
        logger.warning(
            "Hybrid search notice, checking local knowledge fallback",
            namespace=ns,
            error_type=type(e).__name__,
            error=repr(e),
            traceback=traceback.format_exc(),
        )
        retrieval_ok = False
        retrieval_errored = True

    dense_ok = retrieval_meta.get("dense_ok", True)
    fts_ok = retrieval_meta.get("fts_ok", True)
    fts_count = int(retrieval_meta.get("fts_count", 0) or 0)
    any_error = (not dense_ok) or (not fts_ok) or retrieval_errored
    if (not dense_ok and fts_count == 0) or (any_error and not candidate_chunks):
        retrieval_errored = True
        retrieval_ok = False

    local_rag_fallback_enabled = os.getenv("LOCAL_RAG_FALLBACK", "false").lower() in ("true", "1", "yes")
    if not candidate_chunks and local_rag_fallback_enabled:
        try:
            local_results = local_rag.search(search_query, top_k=PINECONE_TOP_K)
            for lr in local_results:
                if lr.get("relevance_score", 0.0) >= 0.12:
                    candidate_chunks.append({
                        "doc_name": lr.get("doc_name", ""),
                        "section": lr.get("section", ""),
                        "content": lr.get("content", ""),
                        "score": lr.get("relevance_score", 0.0),
                        "subject": lr.get("subject", ""),
                    })
            if candidate_chunks:
                logger.info("Local RAG fallback found candidate excerpts", count=len(candidate_chunks))
        except Exception as l_err:
            logger.warning("Local RAG notice", error=str(l_err))

    if candidate_chunks:
        try:
            final_chunks = await reranker.rerank(
                query=search_query,
                chunks=candidate_chunks,
                top_k=RERANK_TOP_K,
                min_rerank_score=MIN_RERANK_SCORE,
            )
        except Exception as r_err:
            logger.warning("Reranker warning, falling back to dense candidate scores", error=str(r_err))
            final_chunks = _reranker_fallback_chunks(candidate_chunks, limit=RERANK_TOP_K)

    if final_chunks:
        final_chunks = sanitize_and_merge_chunks(final_chunks)

    return candidate_chunks, final_chunks, retrieval_ok, retrieval_errored, retrieval_meta


def _resolve_source_mode(
    chunks: List[Dict[str, Any]],
    candidate_chunks: List[Dict[str, Any]],
    retrieval_errored: bool,
    circuit_state: str,
) -> Tuple[str, str, float]:
    """Computes source_mode, retrieval_mode, and top_score consistently."""
    top_rerank_score = max(
        [
            float(c["rerank_score"])
            if c.get("rerank_score") is not None
            else float(c.get("score", 0.0) or 0.0)
            for c in chunks
        ],
        default=0.0,
    )
    if not chunks:
        if not candidate_chunks and retrieval_errored:
            source_mode = "retrieval_error"
            retrieval_mode = "retrieval_error"
        else:
            source_mode = "fallback"
            retrieval_mode = "fallback"
    elif top_rerank_score < MIN_RERANK_SCORE:
        source_mode = "fallback"
        retrieval_mode = "fallback"
    elif top_rerank_score < PARTIAL_CUTOFF:
        source_mode = "partial"
        retrieval_mode = "partial"
    else:
        source_mode = "material"
        retrieval_mode = "material"

    if circuit_state == "open":
        source_mode = "circuit_breaker"
        retrieval_mode = "circuit_breaker"

    return source_mode, retrieval_mode, top_rerank_score


def _build_debug_payload(
    source_mode: str,
    retrieval_mode: str,
    retrieval_degraded: bool,
    top_rerank_score: float,
    model_used: str,
    candidate_chunks: List[Dict[str, Any]],
    chunks: List[Dict[str, Any]],
    query_mode: str = "single",
    namespace: Optional[str] = None,
    pyq_namespace: Optional[str] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "source_mode": source_mode,
        "retrieval_mode": retrieval_mode,
        "retrieval_degraded": retrieval_degraded,
        "query_mode": query_mode,
        "source": "material" if chunks else "general",
        "top_score": float(top_rerank_score),
        "top_rerank_score": float(top_rerank_score),
        "model_used": model_used,
        "candidate_count": len(candidate_chunks),
        "reranked": bool(reranker.is_available() and len(candidate_chunks) > 0),
        "chunks_count": len(chunks),
        "chunks": [
            {
                "id": c.get("id"),
                "doc_name": c.get("doc_name"),
                "section": c.get("section"),
                "subject": c.get("subject"),
                "dense_score": float(c.get("score", 0.0)),
                "rerank_score": float(c.get("rerank_score", c.get("score", 0.0))),
                "snippet": (c.get("content") or c.get("text") or "")[:300],
                "content": (c.get("content") or c.get("text") or ""),
            }
            for c in chunks
        ],
    }
    if namespace is not None:
        payload["namespace"] = namespace
    if pyq_namespace is not None:
        payload["pyq_namespace"] = pyq_namespace
    return payload


def _log_chat_result(
    c_norm: str,
    l_norm: str,
    question_txt: str,
    answer_txt: str,
    source_mode: str,
    top_score: float,
    retrieval_ok: bool,
    model_used: str,
    start_t: float,
    chunks: List[Dict[str, Any]],
    retrieval_mode: str,
) -> None:
    try:
        resp_time_ms = int(round(time.time() - start_t, 3) * 1000)
        retrieved_chunks_json = json.dumps([
            {
                "id": c.get("id"),
                "doc_name": c.get("doc_name"),
                "section": c.get("section"),
                "dense_score": float(c.get("score", 0.0)),
                "rerank_score": float(c.get("rerank_score", c.get("score", 0.0))),
            }
            for c in chunks
        ]) if chunks else ""
        db.log_chat_interaction(
            timestamp=datetime.now().isoformat(),
            course=c_norm,
            level=l_norm,
            question=question_txt,
            answer_preview=answer_txt[:200],
            source=source_mode if source_mode in ("greeting", "retrieval_error", "circuit_breaker") else ("material" if chunks else "general"),
            top_score=top_score,
            retrieval_ok=retrieval_ok,
            model_used=model_used,
            response_time_ms=resp_time_ms,
            retrieved_chunks=retrieved_chunks_json,
            reranked=1 if any(c.get("reranked") for c in chunks) else 0,
            retrieval_mode=retrieval_mode,
        )
    except Exception as log_err:
        logger.warning("Chat log warning", error=str(log_err))

_CALC_CHECK_SKIP_SOURCES = {"not_in_material", "circuit_breaker", "greeting", "clarification"}


async def _check_calculations(
    reply: str, source_mode: str, allow_tips: bool, allow_score_card: bool
) -> Dict[str, Any]:
    """Re-computes every arithmetic step in the answer; repairs wrong steps (one model call) or flags them."""
    if source_mode in _CALC_CHECK_SKIP_SOURCES or not reply or reply == FALLBACK_DEMAND_MESSAGE:
        return {"reply": reply, "errors_found": 0, "errors_remaining": 0, "corrected": False}

    async def _llm_fix(system_instruction: str, prompt: str) -> str:
        raw = await ai._call_llm(prompt, system_instruction=system_instruction, max_tokens=8192)
        if raw == FALLBACK_DEMAND_MESSAGE:
            return ""
        fixed = clean_student_reply(raw, allow_tips=allow_tips, allow_score_card=allow_score_card)
        return _sanitize_fallback_reply(fixed) if source_mode == "fallback" else fixed

    try:
        result = await calc_checker.verify_and_correct(reply, _llm_fix)
    except Exception as e:
        logger.warning("Calculation check failed; returning unchecked answer", error=str(e))
        return {"reply": reply, "errors_found": 0, "errors_remaining": 0, "corrected": False}
    if result["errors_found"]:
        logger.info(
            "Calculation check",
            errors_found=result["errors_found"],
            errors_remaining=result["errors_remaining"],
            corrected=result["corrected"],
        )
    return result


def _direct_shortcircuit_response(
    reply_text: str,
    source_mode: str,
    is_streaming: bool,
    extracted_text: str = "",
    doc_type: str = "",
):
    """Returns a fast JSON or SSE response without RAG search or fallback banners."""
    if is_streaming:
        async def _stream():
            yield f"data: {json.dumps({'event': 'status', 'message': 'Ready'})}\n\n"
            yield f"data: {json.dumps({'token': reply_text})}\n\n"
            done_payload: Dict[str, Any] = {
                "event": "done",
                "reply": reply_text,
                "source_mode": source_mode,
                "retrieval_degraded": False,
                "pdf_export": False,
                "pdf_target": "current",
            }
            meta_payload: Dict[str, Any] = {
                "event": "meta",
                "source_mode": source_mode,
                "retrieval_mode": source_mode,
                "top_score": 1.0,
                "retrieval_degraded": False,
            }
            if extracted_text:
                done_payload["extracted_text"] = extracted_text
                meta_payload["extracted_text"] = extracted_text
            if doc_type:
                done_payload["doc_type"] = doc_type
                meta_payload["doc_type"] = doc_type
            yield f"data: {json.dumps(done_payload)}\n\n"
            yield f"data: {json.dumps(meta_payload)}\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    out: Dict[str, Any] = {
        "reply": reply_text,
        "source_mode": source_mode,
        "retrieval_degraded": False,
    }
    if extracted_text:
        out["extracted_text"] = extracted_text
    if doc_type:
        out["doc_type"] = doc_type
    return out


@app.post("/api/chat")
async def chat_endpoint(
    request: Request,
    message: Optional[str] = Form(""),
    file: Optional[UploadFile] = File(None),
    course: Optional[str] = Form("CA"),
    level: Optional[str] = Form("Inter"),
    history: Optional[str] = Form("[]"),
    session_id: Optional[str] = Form(None),
    stream: Optional[str] = Form(None),
    debug: Optional[str] = Form(None)
):
    """Unified endpoint: Read-Before-RAG attachment pipeline, holistic query router, hybrid search + reranking, SSE streaming & JSON."""
    # Distributed Redis Rate Limiting (30 requests/minute per client IP or API key, fail-open)
    await rate_limiter.check(request, limit=30, window_seconds=60)

    # Support optional application/json payload in addition to multipart/form-data
    content_type_hdr = request.headers.get("content-type", "").lower()
    json_body: Dict[str, Any] = {}
    if "application/json" in content_type_hdr:
        try:
            raw_j = await request.json()
            if isinstance(raw_j, dict):
                json_body = raw_j
        except Exception:
            json_body = {}

    if json_body:
        if "message" in json_body and json_body["message"] is not None:
            message = str(json_body["message"])
        if "course" in json_body and json_body["course"] is not None:
            course = str(json_body["course"])
        if "level" in json_body and json_body["level"] is not None:
            level = str(json_body["level"])
        if "session_id" in json_body and json_body["session_id"] is not None:
            session_id = str(json_body["session_id"])
        if "stream" in json_body and json_body["stream"] is not None:
            s_val = json_body["stream"]
            stream = "true" if s_val is True else ("false" if s_val is False else str(s_val))
        if "debug" in json_body and json_body["debug"] is not None:
            d_val = json_body["debug"]
            debug = "true" if d_val is True else ("false" if d_val is False else str(d_val))
        if "history" in json_body and json_body["history"] is not None:
            h_val = json_body["history"]
            history = json.dumps(h_val) if isinstance(h_val, list) else str(h_val)

    # Validate course and level against syllabus
    c_norm = syllabus.normalize_course(course or "CA")
    l_norm = syllabus.normalize_level(c_norm, level or "Inter")
    if not syllabus.is_valid_course_level(c_norm, l_norm):
        raise HTTPException(status_code=400, detail=f"Invalid course/level: {course} {level}")

    # Check debug flag from Form/JSON or Query params
    is_debug = (
        (debug or "").strip().lower() in ("true", "1", "yes")
        or request.query_params.get("debug", "").strip().lower() in ("true", "1", "yes")
    )

    # Parse conversation history (last 6 turns)
    parsed_history: List[Dict[str, Any]] = []
    if history:
        try:
            parsed_history = json.loads(history)
            if not isinstance(parsed_history, list):
                parsed_history = []
        except Exception:
            parsed_history = []
    parsed_history = parsed_history[-6:]

    user_text = (message or "").strip()

    # Fast input guardrails check against prompt injection (<10ms)
    is_safe, matched_pattern = check_input_guardrails(user_text)
    if not is_safe:
        logger.warning(
            "Prompt injection attempt blocked by guardrails",
            matched_pattern=matched_pattern,
            user_text=user_text[:120],
        )
        return {"reply": SAFE_CANNED_RESPONSE}

    # Safely read optional uploaded file (multipart UploadFile or JSON base64 attachment)
    attachment_bytes = b""
    attachment_filename = ""
    attachment_mime = ""
    if file is not None and getattr(file, "filename", None):
        try:
            attachment_bytes = await file.read()
            attachment_filename = file.filename or "upload"
            attachment_mime = file.content_type or ""
        except Exception as e:
            logger.error("File reading error", error=str(e))
    elif json_body and (json_body.get("file_base64") or json_body.get("image_base64")):
        try:
            b64_raw = str(json_body.get("file_base64") or json_body.get("image_base64") or "")
            if "," in b64_raw and b64_raw.startswith("data:"):
                hdr, b64_raw = b64_raw.split(",", 1)
                if ";" in hdr:
                    attachment_mime = hdr[5:].split(";", 1)[0]
            attachment_bytes = base64.b64decode(b64_raw)
            attachment_filename = str(json_body.get("filename") or "upload.png")
            attachment_mime = str(json_body.get("mime_type") or attachment_mime or "image/png")
        except Exception as e:
            logger.error("JSON base64 attachment decoding error", error=str(e))

    has_attachment = bool(attachment_bytes)

    if not user_text and not has_attachment:
        raise HTTPException(status_code=400, detail="Please provide a message or upload an image/document.")

    # Determine whether client requested SSE streaming early
    user_agent = request.headers.get("user-agent", "").lower()
    accept_hdr = request.headers.get("accept", "").lower()
    is_curl = "curl" in user_agent
    accepts_sse = "text/event-stream" in accept_hdr
    explicit_stream = (stream or "").strip().lower() in ("true", "1", "yes") if stream is not None else None
    explicit_no_stream = (stream or "").strip().lower() in ("false", "0", "no") if stream is not None else False
    is_test_client = user_agent == "testclient"

    is_streaming = (
        (explicit_stream is True)
        or accepts_sse
        or is_curl
        or (explicit_stream is None and not explicit_no_stream and not is_test_client and "application/json" not in accept_hdr)
    )

    # 0. Fast greetings & conversational short-circuit (bypasses Pinecone/FTS/FlashRank)
    is_greeting, greeting_reply = is_pure_greeting(user_text)
    if is_greeting and not has_attachment:
        if not is_streaming:
            try:
                db.log_chat_interaction(
                    timestamp=datetime.now().isoformat(),
                    course=c_norm,
                    level=l_norm,
                    question=user_text,
                    answer_preview=greeting_reply[:200],
                    source="greeting",
                    top_score=1.0,
                    retrieval_ok=True,
                    model_used="canned_greeting",
                    response_time_ms=5,
                    retrieved_chunks="",
                    reranked=0,
                    retrieval_mode="greeting"
                )
            except Exception as log_err:
                logger.warning("Chat log warning", error=str(log_err))
        return _direct_shortcircuit_response(greeting_reply, "greeting", is_streaming)

    # Check for YouTube / Teaching Lecture Video link
    client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
    explicit_session_key = session_id.strip() if (session_id and session_id.strip()) else None
    effective_session = explicit_session_key or client_ip
    youtube_id = video_service.extract_youtube_video_id(user_text)

    is_summary_request = any(p in user_text.lower() for p in ["summarize this", "summarize the video", "video summary", "lecture summary", "explain this video", "summarize"])
    if not youtube_id and is_summary_request:
        for msg in reversed(parsed_history):
            h_yt = video_service.extract_youtube_video_id(msg.get("text", "") or msg.get("content", ""))
            if h_yt:
                youtube_id = h_yt
                break

    if youtube_id:
        meta = video_service.fetch_youtube_metadata(youtube_id)
        v_title = meta.get("title") or "CA Exam Prep Teaching Lecture"
        v_author = meta.get("author_name") or "Excel Educational Institute"

        transcript, err = video_service.fetch_youtube_transcript_text(youtube_id)
        if transcript:
            summary_prompt = video_service.format_video_summary_prompt(
                transcript, course=c_norm, level=l_norm, student_note=user_text, video_title=v_title
            )
            context_notes = transcript
        else:
            summary_prompt = video_service.format_video_metadata_summary_prompt(
                youtube_id, title=v_title, author=v_author, course=c_norm, level=l_norm, student_note=user_text
            )
            context_notes = f"Lecture: {v_title} by {v_author}"

        try:
            res = await ai.get_response(
                message=summary_prompt,
                course=c_norm,
                level=l_norm,
                history=[]
            )
            summary_reply = video_service.clean_video_summary(clean_student_reply(res.get("reply", "")))
            if effective_session:
                video_service.store_video_session(
                    effective_session, youtube_id, context_notes, summary_reply, title=v_title, author=v_author
                )
            return {"reply": summary_reply}
        except Exception as e:
            logger.error("Video summary error", error=str(e))
            raise HTTPException(status_code=503, detail="The AI is busy summarizing the video. Please try again in a moment.")

    # If this session has an active shared video, attach teaching context for doubt solving
    active_video = video_service.get_video_session(effective_session)
    if not active_video:
        for msg in reversed(parsed_history):
            h_yt = video_service.extract_youtube_video_id(msg.get("text", "") or msg.get("content", ""))
            if h_yt:
                h_meta = video_service.fetch_youtube_metadata(h_yt)
                h_title = h_meta.get("title") or "CA Exam Prep Teaching Lecture"
                active_video = {
                    "video_id": h_yt,
                    "title": h_title,
                    "author": h_meta.get("author_name") or "Excel Educational Institute",
                    "transcript": f"Lecture: {h_title}",
                    "summary": ""
                }
                break

    if active_video and "transcript" in active_video:
        v_label = active_video.get('title') or active_video.get('video_id', '')
        lecture_ctx = (
            f"[CONTEXT FROM SHARED TEACHING VIDEO '{v_label}' ({active_video.get('video_id', '')})]:\n"
            f"The student previously shared this lecture in chat and is now asking doubts or concepts from it.\n"
            f"Faculty Spoken Notes / Lecture Content:\n{active_video.get('transcript', '')[:4000]}\n"
            f"Answer the student's doubt directly using what the faculty taught in this video, aligning strictly with ICAI standards.\n\n"
        )
        user_text = f"{lecture_ctx}Student's Doubt: {user_text}"

    # 1. Pure PDF export follow-up ("give me this in PDF" / "export as PDF")
    has_prior_assistant = any(
        (m.get("role") in ("assistant", "coach", "bot")) and (m.get("text") or m.get("content"))
        for m in parsed_history
    )
    if has_prior_assistant and is_pure_pdf_export_followup(user_text):
        export_reply = "Your PDF is being prepared for download! You can also click **Download PDF** on the response card anytime."
        if is_streaming:
            async def pdf_export_stream():
                yield f"data: {json.dumps({'event': 'status', 'message': 'Preparing PDF download...'})}\n\n"
                yield f"data: {json.dumps({'token': export_reply})}\n\n"
                yield f"data: {json.dumps({'event': 'done', 'reply': export_reply, 'source_mode': 'material', 'retrieval_degraded': False, 'pdf_export': True, 'pdf_target': 'previous'})}\n\n"
                yield f"data: {json.dumps({'event': 'meta', 'source_mode': 'material', 'retrieval_mode': 'material', 'top_score': 1.0, 'retrieval_degraded': False, 'pdf_export': True, 'pdf_target': 'previous'})}\n\n"
            return StreamingResponse(
                pdf_export_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
            )
        return {
            "reply": export_reply,
            "source_mode": "material",
            "retrieval_degraded": False,
            "pdf_export": True,
            "pdf_target": "previous",
        }

    # 2. Universal Read-Before-RAG Attachment Extraction & Holistic Query Builder
    attachment_result: Optional[Dict[str, Any]] = None
    attachment_images: List[Dict[str, str]] = []
    extracted_text = ""
    doc_type = ""
    extracted_questions: List[str] = []

    if has_attachment:
        attachment_result = await ai.extract_and_classify_attachment(
            file_bytes=attachment_bytes,
            filename=attachment_filename,
            mime_type=attachment_mime,
        )
        doc_type = attachment_result.get("doc_type", "unreadable")
        extracted_text = (attachment_result.get("extracted_text") or "").strip()
        extracted_questions = list(attachment_result.get("questions") or [])
        attachment_images = list(attachment_result.get("images") or [])

        if doc_type == "unreadable" or not extracted_text:
            polite_unreadable = (
                "I couldn't read the text clearly from your uploaded file. "
                "Please upload a sharper, well-lit image or a readable PDF, DOCX, or TXT file so I can solve or evaluate it for you."
            )
            return _direct_shortcircuit_response(polite_unreadable, "unreadable_attachment", is_streaming)

        # Persist extracted_text for follow-up turns ('solve', 'explain part b', 'make a table', 'only Q2')
        _record_session_attachment(
            explicit_session_key,
            filename=attachment_filename,
            doc_type=doc_type,
            extracted_text=extracted_text,
            questions=extracted_questions,
        )

    intent_preview = extract_user_intent_flags(user_text, doc_type=doc_type)

    if has_attachment:
        # Step 1 of Query Resolution: Attachment present -> ALWAYS query using extracted_text
        if intent_preview["target_question_ref"] and extracted_questions:
            search_query = _select_targeted_question_text(
                extracted_questions, extracted_text, intent_preview["target_question_ref"]
            )
        elif user_text and not is_bare_command(user_text):
            search_query = f"{extracted_text[:2500]}\n{user_text}".strip()
        else:
            search_query = extracted_text

        effective_text = f"[Uploaded {doc_type} ({attachment_filename or 'attachment'})]:\n{extracted_text}"
        if user_text:
            effective_text += f"\n\nStudent Instruction: {user_text}"
        else:
            effective_text += "\n\nStudent Instruction: Solve or evaluate completely."
    else:
        latest_att = _get_latest_session_attachment(explicit_session_key, parsed_history)
        anchor_text, anchor_doc_type = _resolve_substantive_history_anchor(parsed_history, latest_att)
        needs_anchor = (
            is_bare_command(user_text)
            or is_referential_followup(user_text)
            or bool(intent_preview["target_question_ref"] and len(user_text.split()) <= 8)
            or (len(user_text.split()) <= 4 and user_text.lower().startswith(("make a ", "in a ", "part ", "only ")))
        )

        if needs_anchor:
            if anchor_text:
                # Step 2 of Query Resolution: short command/follow-up -> resolve against latest substantive question or attachment
                if latest_att and latest_att.get("extracted_text"):
                    doc_type = anchor_doc_type
                    att_qs = list(latest_att.get("questions") or [])
                    if intent_preview["target_question_ref"] and att_qs:
                        focused = _select_targeted_question_text(att_qs, anchor_text, intent_preview["target_question_ref"])
                        search_query = f"{focused} {user_text}".strip()
                    elif is_bare_command(user_text):
                        search_query = anchor_text
                    else:
                        search_query = f"{anchor_text[:2000]} {user_text}".strip()
                    effective_text = f"[Previously uploaded {doc_type or 'document'}]:\n{anchor_text}\n\nStudent Instruction: {user_text}"
                    logger.info("Follow-up resolved against uploaded attachment", doc_type=doc_type, followup=user_text)
                else:
                    search_query = anchor_text if is_bare_command(user_text) else f"{anchor_text} {user_text}".strip()
                    effective_text = user_text
                    logger.info("Follow-up anchored to substantive query", anchor=anchor_text[:50], followup=user_text)
            elif has_substantive_content(user_text) and not is_bare_command(user_text):
                # No earlier question to anchor to, but the message names its own topic
                # ("what about section 44ADA?") -> answer it as a standalone question.
                search_query = user_text
                effective_text = user_text
            else:
                # Step 3 of Query Resolution: No attachment + empty history -> ask concisely, ZERO RAG search, ZERO fallback banner
                ask_msg = (
                    "Please type, paste, or upload your question (screenshot, photo, PDF, DOCX, or TXT), "
                    "and I will solve or evaluate it for you."
                )
                return _direct_shortcircuit_response(ask_msg, "clarification", is_streaming)
        else:
            search_query = user_text
            effective_text = user_text

    # Guardrail: NEVER send bare command words or empty strings to Pinecone/FTS
    if not search_query.strip() or is_bare_command(search_query):
        ask_msg = (
            "Please type, paste, or upload your question (screenshot, photo, PDF, DOCX, or TXT), "
            "and I will solve or evaluate it for you."
        )
        return _direct_shortcircuit_response(ask_msg, "clarification", is_streaming)

    route_input_text = extracted_text if (has_attachment and not intent_preview["target_question_ref"] and is_bare_command(user_text)) else effective_text
    route_info = classify_query_route(
        route_input_text,
        history=parsed_history,
        has_image=bool(attachment_images),
        doc_type=doc_type or None,
        user_instruction=user_text,
        extracted_questions=extracted_questions if (has_attachment and not intent_preview["target_question_ref"]) else None,
    )
    wants_pdf = bool(route_info.get("wants_pdf", False))
    pdf_target = "current"
    allow_tips = bool(route_info.get("allow_tips", False))
    allow_score_card = bool(route_info.get("allow_score_card", False))

    image_b64 = attachment_images[0]["data"] if attachment_images else ""
    mime_type = attachment_images[0]["mime_type"] if attachment_images else "image/jpeg"

    async def _run_dual_retrieval(query_str: str, ns_val: str):
        pyq_ns_val = syllabus.pyq_namespace(c_norm, l_norm)
        logger.info(
            "Starting RAG retrieval",
            course=c_norm,
            level=l_norm,
            namespace=ns_val,
            pyq_namespace=pyq_ns_val,
            query_mode=route_info.get("mode", "single"),
        )
        primary_task = _retrieve_and_rerank_context(query_str, route_info, ns_val, l_norm)
        pyq_task = ai._retrieve_pyq_exemplars(query_str, course=c_norm, level=l_norm, cloud_store=cloud_store)
        primary_res, pyq_res = await asyncio.gather(primary_task, pyq_task, return_exceptions=True)
        if isinstance(primary_res, Exception):
            raise primary_res
        pyq_list = pyq_res if isinstance(pyq_res, list) else []
        return primary_res, pyq_list

    if is_streaming:
        async def chat_sse_stream():
            start_t = time.time()
            yield f"data: {json.dumps({'event': 'status', 'message': 'Searching knowledge base...'})}\n\n"

            ns = syllabus.namespace(c_norm, l_norm)
            pyq_ns = syllabus.pyq_namespace(c_norm, l_norm)
            (candidate_chunks, stream_chunks, retrieval_ok, retrieval_errored, retrieval_meta), pyq_exemplars = (
                await _run_dual_retrieval(search_query, ns)
            )
            retrieval_degraded = bool(retrieval_meta.get("retrieval_degraded", False))
            source_mode, retrieval_mode, top_score = _resolve_source_mode(
                stream_chunks, candidate_chunks, retrieval_errored, ai.circuit_breaker.current_state
            )

            strict_refusal = source_mode == "fallback" and should_refuse_ungrounded(
                effective_text,
                l_norm,
                route_info.get("scenario") or "CONCEPT_DOUBT",
                route_info.get("mode", "single"),
                bool(attachment_images or image_b64),
            )
            if strict_refusal:
                source_mode = retrieval_mode = "not_in_material"
                yield f"data: {json.dumps({'token': STRICT_NOT_IN_MATERIAL_MESSAGE})}\n\n"
                done_ev_refusal = {
                    "event": "done",
                    "reply": STRICT_NOT_IN_MATERIAL_MESSAGE,
                    "source_mode": source_mode,
                    "retrieval_degraded": retrieval_degraded,
                    "pdf_export": False,
                    "pdf_target": pdf_target,
                }
                yield f"data: {json.dumps(done_ev_refusal)}\n\n"
                yield f"data: {json.dumps({'event': 'meta', 'source_mode': source_mode, 'retrieval_mode': retrieval_mode, 'top_score': round(top_score, 4), 'retrieval_degraded': retrieval_degraded})}\n\n"
                _log_chat_result(
                    c_norm, l_norm, user_text or search_query, STRICT_NOT_IN_MATERIAL_MESSAGE, source_mode,
                    top_score, retrieval_ok, "none", start_t, stream_chunks, retrieval_mode,
                )
                return

            banner_sent = False
            if stream_chunks:
                yield f"data: {json.dumps({'event': 'status', 'message': f'Found {len(stream_chunks)} relevant excerpts. Formulating answer...'})}\n\n"
            elif source_mode == "fallback":
                banner_sent = True
                yield f"data: {json.dumps({'token': FALLBACK_BANNER})}\n\n"

            stream_outcome: Dict[str, Any] = {}
            collected_tokens = []
            try:
                async for token in ai.stream_response(
                    message=effective_text,
                    image_base64=image_b64 if image_b64 else None,
                    mime_type=mime_type,
                    context_chunks=stream_chunks,
                    course=c_norm,
                    level=l_norm,
                    history=parsed_history,
                    route_info=route_info,
                    images_list=attachment_images,
                    pyq_exemplars=pyq_exemplars,
                    outcome=stream_outcome,
                ):
                    outcome_src = stream_outcome.get("source")
                    if outcome_src == "not_in_material" and source_mode != "not_in_material":
                        source_mode = retrieval_mode = "not_in_material"
                    elif outcome_src == "fallback" and source_mode in ("material", "partial"):
                        # Excerpts were retrieved but judged unrelated (NOT_IN_MATERIAL): the answer is
                        # general knowledge and must carry the banner like any other fallback.
                        source_mode = retrieval_mode = "fallback"
                    if source_mode == "fallback" and not banner_sent:
                        banner_sent = True
                        yield f"data: {json.dumps({'token': FALLBACK_BANNER})}\n\n"
                    collected_tokens.append(token)
                    yield f"data: {json.dumps({'token': token})}\n\n"
            except Exception as stream_err:
                logger.error("Streaming AI error", error=str(stream_err))
                yield f"data: {json.dumps({'error': 'The AI is busy right now. Please try again in a moment.'})}\n\n"
                return

            full_reply = "".join(collected_tokens)
            cleaned = clean_student_reply(
                full_reply, allow_tips=allow_tips, allow_score_card=allow_score_card
            )
            if source_mode == "fallback":
                cleaned = _sanitize_fallback_reply(cleaned)
            if calc_checker.enabled() and source_mode not in _CALC_CHECK_SKIP_SOURCES and calc_checker.find_calculation_errors(cleaned):
                yield f"data: {json.dumps({'event': 'status', 'message': 'Re-checking calculations...'})}\n\n"
                calc_result = await _check_calculations(cleaned, source_mode, allow_tips, allow_score_card)
                cleaned = calc_result["reply"]
            if (
                source_mode == "fallback"
                and cleaned != FALLBACK_DEMAND_MESSAGE
                and not cleaned.startswith(FALLBACK_BANNER.strip()[:30])
                and ai.circuit_breaker.current_state != "open"
            ):
                cleaned = FALLBACK_BANNER + cleaned

            if is_debug:
                debug_info = _build_debug_payload(
                    source_mode, retrieval_mode, retrieval_degraded, top_score,
                    ai.last_model_used, candidate_chunks, stream_chunks,
                    query_mode=route_info.get("mode", "single"),
                    namespace=ns,
                    pyq_namespace=pyq_ns,
                )
                yield f"data: {json.dumps({'event': 'debug', 'debug': debug_info})}\n\n"

            done_ev: Dict[str, Any] = {
                "event": "done",
                "reply": cleaned,
                "source_mode": source_mode,
                "retrieval_degraded": retrieval_degraded,
                "pdf_export": wants_pdf,
                "pdf_target": pdf_target,
            }
            meta_ev: Dict[str, Any] = {
                "event": "meta",
                "source_mode": source_mode,
                "retrieval_mode": retrieval_mode,
                "top_score": round(top_score, 4),
                "retrieval_degraded": retrieval_degraded,
                "pdf_export": wants_pdf,
                "pdf_target": pdf_target,
            }
            if extracted_text:
                done_ev["extracted_text"] = extracted_text
                meta_ev["extracted_text"] = extracted_text
            if doc_type:
                done_ev["doc_type"] = doc_type
                meta_ev["doc_type"] = doc_type
            if route_info.get("response_mode"):
                meta_ev["response_mode"] = route_info["response_mode"]

            yield f"data: {json.dumps(done_ev)}\n\n"
            yield f"data: {json.dumps(meta_ev)}\n\n"

            _log_chat_result(
                c_norm, l_norm, user_text or search_query, cleaned, source_mode,
                top_score, retrieval_ok, ai.last_model_used, start_t, stream_chunks, retrieval_mode,
            )

        return StreamingResponse(
            chat_sse_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # Non-streaming path (for TestClient, evaluation scripts, and admin workflows)
    ns = syllabus.namespace(c_norm, l_norm)
    pyq_ns = syllabus.pyq_namespace(c_norm, l_norm)
    start_t = time.time()
    (candidate_chunks, chunks, retrieval_ok, retrieval_errored, retrieval_meta), pyq_exemplars = (
        await _run_dual_retrieval(search_query, ns)
    )
    retrieval_degraded = bool(retrieval_meta.get("retrieval_degraded", False))
    source_mode, retrieval_mode, top_score = _resolve_source_mode(
        chunks, candidate_chunks, retrieval_errored, ai.circuit_breaker.current_state
    )

    try:
        res = await ai.get_response(
            message=effective_text,
            image_base64=image_b64 if image_b64 else None,
            mime_type=mime_type,
            context_chunks=chunks,
            course=c_norm,
            level=l_norm,
            history=parsed_history,
            route_info=route_info,
            images_list=attachment_images,
            pyq_exemplars=pyq_exemplars,
        )
    except Exception as e:
        logger.error("AI chat error", error=str(e))
        raise HTTPException(
            status_code=503,
            detail="The AI is busy right now. Please try again in a moment.",
        )

    res_source = res.get("source")
    if res_source == "not_in_material":
        source_mode = retrieval_mode = "not_in_material"
    elif res_source == "fallback" and source_mode in ("material", "partial"):
        # Excerpts were retrieved but the model judged them unrelated (NOT_IN_MATERIAL) and answered
        # from general knowledge: label and banner it as fallback instead of presenting it as material.
        source_mode = retrieval_mode = "fallback"

    cleaned_reply = clean_student_reply(
        res["reply"], allow_tips=allow_tips, allow_score_card=allow_score_card
    )
    if source_mode == "fallback":
        cleaned_reply = _sanitize_fallback_reply(cleaned_reply)
    cleaned_reply = (await _check_calculations(cleaned_reply, source_mode, allow_tips, allow_score_card))["reply"]

    _log_chat_result(
        c_norm, l_norm, user_text or search_query, cleaned_reply, source_mode,
        res.get("top_score", top_score), retrieval_ok, res.get("model_used", ""),
        start_t, chunks, retrieval_mode,
    )

    if (
        source_mode == "fallback"
        and cleaned_reply != FALLBACK_DEMAND_MESSAGE
        and not cleaned_reply.startswith(FALLBACK_BANNER.strip()[:30])
        and ai.circuit_breaker.current_state != "open"
        and res.get("source") != "circuit_breaker"
    ):
        cleaned_reply = FALLBACK_BANNER + cleaned_reply

    response_payload: Dict[str, Any] = {
        "reply": cleaned_reply,
        "source_mode": source_mode,
        "retrieval_degraded": retrieval_degraded,
        "pdf_export": wants_pdf,
        "pdf_target": pdf_target,
    }
    if extracted_text:
        response_payload["extracted_text"] = extracted_text
    if doc_type:
        response_payload["doc_type"] = doc_type
    if route_info.get("response_mode"):
        response_payload["response_mode"] = route_info["response_mode"]

    if is_debug:
        response_payload["debug"] = _build_debug_payload(
            source_mode, retrieval_mode, retrieval_degraded, top_score,
            res.get("model_used", ""), candidate_chunks, chunks,
            query_mode=route_info.get("mode", "single"),
            namespace=ns,
            pyq_namespace=pyq_ns,
        )

    return response_payload


class ExportPdfRequest(BaseModel):
    title: Optional[str] = "ICAI Coach Study Notes"
    markdown: str
    level: Optional[str] = "Inter"
    subject: Optional[str] = ""


@app.post("/api/export/pdf")
async def export_pdf_endpoint(req: ExportPdfRequest):
    """Converts Coach Markdown into a styled A4 PDF attachment using PyMuPDF Story."""
    md = (req.markdown or "").strip()
    if not md:
        raise HTTPException(status_code=400, detail="Markdown content is required to generate PDF.")

    title = (req.title or "ICAI Coach Study Notes").strip()
    level = (req.level or "Inter").strip()
    subject = (req.subject or "").strip()

    pdf_bytes = await asyncio.to_thread(
        pdf_exporter.export_markdown_to_pdf,
        markdown=md,
        title=title,
        level=level,
        subject=subject,
    )
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", title).strip("_")[:50] or "icai_coach_notes"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_stem}.pdf"'},
    )


class MCQGenerateRequest(BaseModel):
    course: Optional[str] = "CA"
    level: Optional[str] = "Inter"
    subject: Optional[str] = None
    topic: Optional[str] = "Random"
    count: Optional[int] = 10



class VideoSummarizeRequest(BaseModel):
    video_url: str
    course: Optional[str] = "CA"
    level: Optional[str] = "Inter"
    session_id: Optional[str] = ""
    note: Optional[str] = ""


@app.post("/api/video/summarize")
async def summarize_video_endpoint(req: VideoSummarizeRequest):
    """Generates an academic summary of a shared teaching video without timestamps."""
    youtube_id = video_service.extract_youtube_video_id(req.video_url)
    if not youtube_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube video URL. Please provide a valid link.")

    transcript, err = video_service.fetch_youtube_transcript_text(youtube_id)
    if not transcript:
        raise HTTPException(status_code=422, detail=f"Could not retrieve captions from this video: {err}")

    summary_prompt = video_service.format_video_summary_prompt(
        transcript, course=req.course or "CA", level=req.level or "Inter", student_note=req.note
    )
    res = await ai.get_response(
        message=summary_prompt,
        course=req.course or "CA",
        level=req.level or "Inter",
        history=[]
    )
    clean_summary = video_service.clean_video_summary(clean_student_reply(res.get("reply", "")))
    if req.session_id:
        video_service.store_video_session(req.session_id, youtube_id, transcript, clean_summary)

    return {
        "success": True,
        "video_id": youtube_id,
        "summary": clean_summary
    }

@app.post("/api/mcq/generate")
async def generate_mcq_endpoint(req: MCQGenerateRequest):
    """
    Generates structured interactive MCQs with options, hidden answers, and brief reasoning.
    Validates course and level against SYLLABUS.
    Pulls top-k relevant chunks from Pinecone in student's namespace with optional subject filter.
    Falls back to level-aware general knowledge if no chunks found.
    """
    raw_course = (req.course or "CA").strip()
    raw_level = (req.level or "Inter").strip()

    # Handle legacy level values like "CA_Inter" or "CA-Foundation"
    if "_" in raw_level and (not req.course or req.course == "CA"):
        parts = raw_level.split("_", 1)
        raw_course, raw_level = parts[0], parts[1]
    elif "-" in raw_level and (not req.course or req.course == "CA"):
        parts = raw_level.split("-", 1)
        raw_course, raw_level = parts[0], parts[1]

    norm_course = syllabus.normalize_course(raw_course)
    norm_level = syllabus.normalize_level(norm_course, raw_level)

    if not syllabus.is_valid_course_level(norm_course, norm_level):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid course/level: '{raw_course} {raw_level}'. Valid options include CA (Foundation, Inter, Final), CS (Executive, Professional), CMA (Foundation, Inter, Final)."
        )

    ns = syllabus.namespace(norm_course, norm_level)
    count = max(1, min(int(req.count or 10), 20))
    subject = req.subject.strip() if req.subject and req.subject.strip().lower() not in ["", "all", "all subjects", "general"] else None
    topic = req.topic.strip() if req.topic and req.topic.strip().lower() not in ["", "random", "all", "mixed"] else "Random"

    chunks = []
    if cloud_store.is_ready():
        try:
            if topic != "Random" and subject:
                query_text = f"{subject}: {topic}"
            elif topic != "Random":
                query_text = topic
            elif subject:
                query_text = f"{subject} exam concepts provisions and problems"
            else:
                query_text = f"{norm_course} {norm_level} exam syllabus key concepts"

            raw_chunks = await asyncio.wait_for(
                cloud_store.query(
                    query_text=query_text,
                    namespace=ns,
                    top_k=8,
                    subject=subject
                ),
                timeout=8.0
            )
            chunks = [c for c in raw_chunks if c.get("score", 0.0) >= MIN_SCORE and c.get("content")]
            chunks = chunks[:5]
        except Exception as query_err:
            logger.warning("MCQ Pinecone query warning", error=str(query_err))
            chunks = []

    try:
        data = await ai.generate_interactive_mcqs(
            course=norm_course,
            level=norm_level,
            subject=subject,
            topic=topic,
            count=count,
            chunks=chunks
        )
        return data
    except Exception as e:
        logger.error("AI MCQ error", error=str(e))
        raise HTTPException(
            status_code=503,
            detail="The AI is busy right now. Please try again in a moment."
        )



@app.post("/api/evaluate")
async def evaluate_endpoint(
    request: Request,
    question: str = Form(...),
    student_answer: Optional[str] = Form(""),
    course: Optional[str] = Form("CA"),
    level: Optional[str] = Form("Inter"),
    subject: Optional[str] = Form(""),
    total_marks: Optional[int] = Form(10),
    file: Optional[UploadFile] = File(None)
):
    """
    Evaluates student subjective exam answer papers against authentic ICAI BoS rubrics.
    Supports multimodal inputs: photos of handwritten answers, PDF answer copies, or typed text.
    Grounded in level-segregated Pinecone study materials.
    """
    client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
    if not chat_limiter.is_allowed(client_ip):
        raise HTTPException(status_code=429, detail="Too many evaluation requests. Please pause a moment.")

    c_norm = syllabus.normalize_course(course or "CA")
    l_norm = syllabus.normalize_level(c_norm, level or "Inter")

    images = []
    if file is not None and getattr(file, "filename", None):
        try:
            file_bytes = await file.read()
            mime = file.content_type or "image/jpeg"
            b64_str = base64.b64encode(file_bytes).decode("utf-8")
            images.append({"data": b64_str, "mime_type": mime})
        except Exception as file_err:
            logger.error("Evaluation file read error", error=str(file_err))

    # Grounding: retrieve relevant study material from Pinecone
    ns = syllabus.namespace(c_norm, l_norm)
    chunks = []
    if cloud_store.is_ready():
        try:
            raw_chunks = await asyncio.wait_for(
                cloud_store.query(
                    query_text=f"{subject} {question}".strip(),
                    namespace=ns,
                    top_k=5,
                    subject=subject or None
                ),
                timeout=6.0
            )
            chunks = [c for c in raw_chunks if c.get("score", 0.0) >= MIN_SCORE]
        except Exception as query_err:
            logger.warning("Evaluation retrieval notice", error=str(query_err))

    try:
        result = await ai.evaluate_subjective_answer(
            question=question,
            student_answer=student_answer or "",
            course=c_norm,
            level=l_norm,
            subject=subject or "",
            total_marks=total_marks or 10,
            images=images if images else None,
            reference_chunks=chunks if chunks else None
        )
        return result
    except Exception as e:
        logger.error("Evaluation engine error", error=str(e))
        raise HTTPException(status_code=500, detail=f"Evaluation could not be completed: {str(e)}")


@app.get("/api/syllabus")
async def get_syllabus():
    """Returns the full syllabus hierarchy (course -> level -> subjects)."""
    return {"syllabus": syllabus.SYLLABUS}


async def process_ingestion_job(
    job_id: str,
    content_bytes: bytes,
    filename: str,
    course: str,
    level: str,
    subject: str
):
    """Background task worker: ingests PDFs into course/level Pinecone namespace without request timeouts."""
    job = JOBS.get(job_id)
    if not job:
        return

    ns = syllabus.namespace(course, level)
    now_ts = int(time.time())

    try:
        job["status"] = "processing"
        job["progress"] = 15
        job["message"] = f"Extracting syllabus text from {filename}..."

        filename_lower = filename.lower()
        if filename_lower.endswith(".zip"):
            import zipfile
            import io
            zip_stream = io.BytesIO(content_bytes)
            processed_docs = []
            total_chunks_added = 0
            has_ocr_needed = False

            with zipfile.ZipFile(zip_stream, 'r') as zf:
                pdf_names = [n for n in zf.namelist() if n.lower().endswith(".pdf") and not n.startswith("__MACOSX")]
                if not pdf_names:
                    job["status"] = "failed"
                    job["error"] = "No PDF files found inside the uploaded ZIP archive."
                    job["message"] = "No PDF files found inside the uploaded ZIP archive."
                    return

                total_pdfs = len(pdf_names)
                for idx, pdf_path in enumerate(pdf_names):
                    doc_name = os.path.basename(pdf_path)
                    pdf_subject = subject
                    if subject == "General" or not subject:
                        pdf_subject = detect_subject(pdf_path)

                    try:
                        p_bytes = zf.read(pdf_path)
                        stream = io.BytesIO(p_bytes)
                        total_pages, chunks, needs_ocr = extract_chunks_from_pdf_stream(
                            stream, doc_name, pdf_subject, course=course, level=level
                        )
                        if needs_ocr:
                            has_ocr_needed = True

                        if chunks:
                            await cloud_store.upsert_chunks(chunks, namespace=ns)
                            db.insert_material({
                                "id": f"mat_{now_ts}_{len(processed_docs)}",
                                "doc_name": doc_name,
                                "subject": pdf_subject,
                                "pages": total_pages,
                                "chunks": len(chunks),
                                "uploaded_at": datetime.now().isoformat(),
                                "course": course,
                                "level": level,
                                "needs_ocr": 1 if needs_ocr else 0
                            })
                            processed_docs.append(doc_name)
                            total_chunks_added += len(chunks)
                    except Exception as err:
                        logger.error("Error processing document from zip", doc_name=doc_name, error=str(err))

                    pct = int(15 + ((idx + 1) / total_pdfs) * 80)
                    job["progress"] = min(pct, 95)
                    job["message"] = f"Processed {idx + 1}/{total_pdfs} PDFs ({total_chunks_added} chunks into '{ns}')..."

            job["status"] = "completed"
            job["progress"] = 100
            job["chunks_count"] = total_chunks_added
            job["pages_count"] = len(processed_docs)
            job["needs_ocr"] = has_ocr_needed
            job["message"] = f"Successfully extracted and indexed {len(processed_docs)} PDFs ({total_chunks_added} chunks) into namespace '{ns}'!"

        else:
            # Single PDF
            import io
            doc_name = filename
            pdf_stream = io.BytesIO(content_bytes)
            total_pages, chunks, needs_ocr = extract_chunks_from_pdf_stream(
                pdf_stream, doc_name, subject, course=course, level=level
            )

            job["progress"] = 40
            job["message"] = f"Generated {len(chunks)} chunks across {total_pages} pages. Upserting to '{ns}'..."

            if not chunks:
                job["status"] = "failed"
                job["error"] = "Could not extract readable text from this PDF (scanned image PDF requires OCR)."
                job["message"] = "Could not extract readable text from this PDF (scanned image PDF requires OCR)."
                db.insert_material({
                    "id": f"mat_{now_ts}",
                    "doc_name": doc_name,
                    "subject": subject,
                    "pages": total_pages,
                    "chunks": 0,
                    "uploaded_at": datetime.now().isoformat(),
                    "course": course,
                    "level": level,
                    "needs_ocr": 1
                })
                return

            await cloud_store.upsert_chunks(chunks, namespace=ns)

            db.insert_material({
                "id": f"mat_{now_ts}",
                "doc_name": doc_name,
                "subject": subject,
                "pages": total_pages,
                "chunks": len(chunks),
                "uploaded_at": datetime.now().isoformat(),
                "course": course,
                "level": level,
                "needs_ocr": 1 if needs_ocr else 0
            })

            job["status"] = "completed"
            job["progress"] = 100
            job["chunks_count"] = len(chunks)
            job["pages_count"] = total_pages
            job["needs_ocr"] = needs_ocr
            job["message"] = f"Successfully indexed '{doc_name}' ({len(chunks)} chunks) into namespace '{ns}'!"

    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        job["message"] = f"Ingestion error: {e}"
        logger.error("Ingestion error", error=str(e))
    finally:
        job["updated_at"] = datetime.now().isoformat()


@app.post("/api/admin/upload-cloud-pdf")
async def upload_cloud_pdf(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    course: str = Form(...),
    level: str = Form(...),
    subject: str = Form("General")
):
    """Admin endpoint: schedules background ingestion into course/level Pinecone namespace."""
    verify_admin(request)

    # Validate course and level against syllabus
    if not syllabus.is_valid_course_level(course, level):
        raise HTTPException(status_code=400, detail=f"Invalid course/level: {course} {level}")

    filename_lower = file.filename.lower()
    if not (filename_lower.endswith(".pdf") or filename_lower.endswith(".zip")):
        raise HTTPException(status_code=400, detail="Only PDF and ZIP files are supported.")

    content_bytes = await file.read()
    job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    ns = syllabus.namespace(course, level)

    JOBS[job_id] = {
        "id": job_id,
        "status": "queued",
        "progress": 5,
        "message": f"Queued '{file.filename}' for ingestion into namespace '{ns}'...",
        "course": course,
        "level": level,
        "subject": subject,
        "filename": file.filename,
        "chunks_count": 0,
        "pages_count": 0,
        "needs_ocr": False,
        "error": None,
        "created_at": datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat()
    }

    background_tasks.add_task(
        process_ingestion_job,
        job_id=job_id,
        content_bytes=content_bytes,
        filename=file.filename,
        course=course,
        level=level,
        subject=subject
    )

    return {
        "success": True,
        "job_id": job_id,
        "status": "queued",
        "namespace": ns,
        "message": f"Upload received. Processing '{file.filename}' in background for namespace '{ns}'."
    }


@app.get("/api/admin/jobs/{job_id}")
async def get_job_status(request: Request, job_id: str):
    """Admin endpoint: inspects progress and status of a background ingestion job."""
    verify_admin(request)
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/api/admin/materials")
async def get_admin_materials(request: Request):
    """Lists all uploaded study materials in the cloud database."""
    verify_admin(request)
    materials = db.get_materials()
    return {"materials": materials}


@app.get("/api/admin/insights")
async def get_admin_insights(request: Request):
    """Admin endpoint: computes aggregate metrics and returns recent chat logs."""
    verify_admin(request)
    insights = db.get_chat_insights()
    insights["min_score_threshold"] = MIN_SCORE
    return insights


@app.get("/api/admin/chat-logs/export")
async def export_chat_logs(request: Request):
    """Admin endpoint: exports full chat logs as a downloadable CSV."""
    verify_admin(request)
    logs = db.get_all_chat_logs()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "timestamp", "course", "level", "question",
        "answer_preview", "source", "top_score",
        "model_used", "response_time_ms"
    ])
    for row in logs:
        writer.writerow([
            row.get("timestamp"),
            row.get("course"),
            row.get("level"),
            row.get("question"),
            row.get("answer_preview"),
            row.get("source"),
            row.get("top_score"),
            row.get("model_used"),
            row.get("response_time_ms")
        ])

    csv_data = output.getvalue()
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=excel_ai_chat_logs.csv"}
    )


@app.get("/api/health")
async def health_check():
    """Returns service health status and current process memory usage via psutil."""
    proc = psutil.Process(os.getpid())
    mem = proc.memory_info()
    fts_rows = hybrid_search.fts_row_counts()
    database = await asyncio.to_thread(db.ping)
    return {
        "status": "ok",
        "database": database,
        "cloud_vector_db": "Pinecone Serverless (AWS)",
        "ai_models": list(ai.models),
        "keyword_index_rows": fts_rows,
        "keyword_index_ok": sum(fts_rows.values()) > 0,
        "reranker": reranker.model_name,
        "memory": {
            "rss_mb": round(mem.rss / 1024 / 1024, 2),
            "vms_mb": round(mem.vms / 1024 / 1024, 2),
        },
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    logger.info("Starting Excel AI", port=port, url=f"http://localhost:{port}")
    uvicorn.run(app, host="0.0.0.0", port=port)
