"""
db.py

Persistence for study-material metadata and chat logs.

Two backends behind one interface:
  * Postgres (Supabase): used when DATABASE_URL starts with postgres:// or postgresql://.
    Survives Render deploys/restarts. Chat-log writes run on a background thread so a slow
    or paused database never delays a student's answer.
  * SQLite (local file): used otherwise (local development) and always under the test
    runner, so tests never write into the production database.

SQL is written once with "?" placeholders and translated for Postgres.
"""
import env_loader  # noqa: F401  (loads .env without overriding real env vars)

import atexit
import json
import logging
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger("db")

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///data/app.db")

_CHAT_LOG_COLUMNS = [
    "timestamp", "course", "level", "question", "answer_preview", "source", "top_score",
    "retrieval_ok", "model_used", "response_time_ms", "retrieved_chunks", "reranked", "retrieval_mode",
]
_MATERIAL_COLUMNS = ["id", "doc_name", "subject", "pages", "chunks", "uploaded_at", "course", "level", "needs_ocr"]


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------
def _running_under_tests() -> bool:
    argv0 = (sys.argv[0] if sys.argv else "").replace("\\", "/").lower()
    return argv0.endswith("unittest") or "unittest/__main__.py" in argv0 or "pytest" in sys.modules


def backend() -> str:
    """Returns 'postgres' or 'sqlite' for the current configuration."""
    if os.getenv("DB_FORCE_SQLITE", "").lower() in ("1", "true", "yes") or _running_under_tests():
        return "sqlite"
    url = os.getenv("DATABASE_URL", DATABASE_URL).strip()
    if url.startswith(("postgres://", "postgresql://")):
        return "postgres"
    return "sqlite"


def get_db_path() -> str:
    db_path = os.getenv("DB_PATH", "").strip()
    if db_path:
        return db_path
    cur_url = os.getenv("DATABASE_URL", DATABASE_URL)
    if cur_url.startswith("sqlite:///"):
        return cur_url.replace("sqlite:///", "")
    return "data/app.db"


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
def get_connection() -> sqlite3.Connection:
    """SQLite connection (local/dev/tests). Rows behave like dicts."""
    db_path = get_db_path()
    abs_dir = os.path.dirname(os.path.abspath(db_path))
    if abs_dir:
        os.makedirs(abs_dir, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------
_pg_pool = None
_pg_lock = threading.Lock()
_writer: Optional[ThreadPoolExecutor] = None


def _pg_get_pool():
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool
    with _pg_lock:
        if _pg_pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            url = os.getenv("DATABASE_URL", DATABASE_URL).strip()
            _pg_pool = ConnectionPool(
                conninfo=url,
                min_size=0,
                max_size=int(os.getenv("DB_POOL_MAX", "4")),
                timeout=float(os.getenv("DB_POOL_TIMEOUT", "8")),
                max_idle=300,
                kwargs={
                    "row_factory": dict_row,
                    "connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT", "6")),
                    # Supabase's transaction pooler cannot keep server-side prepared statements.
                    "prepare_threshold": None,
                    "autocommit": True,
                },
                open=True,
            )
    return _pg_pool


_pg_down_until = 0.0
_pg_last_error = ""


def _classify_pg_error(msg: str) -> str:
    m = (msg or "").lower()
    if "password authentication failed" in m:
        return "password_rejected"
    if "tenant or user not found" in m or "role" in m and "does not exist" in m:
        return "wrong_user_or_project"
    if "could not translate host name" in m or "name or service not known" in m or "nodename" in m:
        return "unknown_host"
    if "timeout" in m or "timed out" in m:
        return "connect_timeout"
    if "ssl" in m:
        return "ssl_error"
    if "too many" in m or "max client" in m:
        return "too_many_connections"
    return "connect_failed"


def _diagnose_pg_failure() -> str:
    """One direct connection attempt to learn WHY the pool cannot connect (never logs the URL)."""
    try:
        import psycopg

        url = os.getenv("DATABASE_URL", DATABASE_URL).strip()
        with psycopg.connect(url, connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "6"))):
            return "recovered"
    except Exception as e:  # noqa: BLE001
        return _classify_pg_error(str(e))


@contextmanager
def _pg_conn() -> Iterator[Any]:
    """Pooled connection with a back-off: after a failed connect, wait before trying again so a
    misconfigured password cannot hammer the server (Supabase bans IPs after repeated failures)."""
    global _pg_down_until, _pg_last_error
    import time as _time

    if _time.monotonic() < _pg_down_until:
        raise RuntimeError(f"database unavailable ({_pg_last_error or 'backing off'})")
    try:
        conn_cm = _pg_get_pool().connection()
        conn = conn_cm.__enter__()
    except Exception as e:
        reason = _diagnose_pg_failure() if type(e).__name__ == "PoolTimeout" else _classify_pg_error(str(e))
        _pg_last_error = reason
        _pg_down_until = _time.monotonic() + float(os.getenv("DB_RETRY_BACKOFF", "60"))
        logger.error("Postgres connection failed: %s", reason)
        raise RuntimeError(f"database unavailable ({reason})") from e
    _pg_last_error = ""
    try:
        yield conn
    except BaseException as e:
        if not conn_cm.__exit__(type(e), e, e.__traceback__):
            raise
    else:
        conn_cm.__exit__(None, None, None)


def _pg_sql(sql: str) -> str:
    return sql.replace("?", "%s")


def _get_writer() -> ThreadPoolExecutor:
    global _writer
    if _writer is None:
        with _pg_lock:
            if _writer is None:
                _writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-writer")
    return _writer


def close() -> None:
    """Flushes pending background writes and closes the Postgres pool (called at shutdown)."""
    global _writer, _pg_pool
    if _writer is not None:
        _writer.shutdown(wait=True)
        _writer = None
    if _pg_pool is not None:
        try:
            _pg_pool.close()
        except Exception:
            pass
        _pg_pool = None


atexit.register(close)


# ---------------------------------------------------------------------------
# Generic helpers (backend-agnostic)
# ---------------------------------------------------------------------------
def _fetch_all(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    if backend() == "postgres":
        with _pg_conn() as conn:
            return [dict(r) for r in conn.execute(_pg_sql(sql), params).fetchall()]
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _fetch_value(sql: str, params: tuple = ()) -> Any:
    if backend() == "postgres":
        with _pg_conn() as conn:
            row = conn.execute(_pg_sql(sql), params).fetchone()
            return None if row is None else next(iter(row.values()))
    with get_connection() as conn:
        row = conn.execute(sql, params).fetchone()
        return None if row is None else row[0]


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
_PG_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS materials (
        id TEXT PRIMARY KEY,
        doc_name TEXT NOT NULL,
        subject TEXT NOT NULL,
        pages INTEGER DEFAULT 0,
        chunks INTEGER DEFAULT 0,
        uploaded_at TEXT NOT NULL,
        course TEXT DEFAULT '',
        level TEXT DEFAULT '',
        needs_ocr INTEGER DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_log (
        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        timestamp TEXT NOT NULL,
        course TEXT DEFAULT '',
        level TEXT DEFAULT '',
        question TEXT NOT NULL,
        answer_preview TEXT DEFAULT '',
        source TEXT NOT NULL,
        top_score DOUBLE PRECISION DEFAULT 0.0,
        retrieval_ok INTEGER DEFAULT 1,
        model_used TEXT DEFAULT '',
        response_time_ms INTEGER DEFAULT 0,
        retrieved_chunks TEXT DEFAULT '',
        reranked INTEGER DEFAULT 0,
        retrieval_mode TEXT DEFAULT 'material'
    )
    """,
    "CREATE INDEX IF NOT EXISTS chat_log_course_level_idx ON chat_log (course, level)",
    "CREATE INDEX IF NOT EXISTS chat_log_source_idx ON chat_log (source)",
    # Tables are only reached through the backend's own connection string; block the public
    # Supabase REST API (anon/authenticated roles) from reading student questions.
    "ALTER TABLE materials ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE chat_log ENABLE ROW LEVEL SECURITY",
]


def _init_sqlite_schema() -> None:
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS materials (
                id TEXT PRIMARY KEY,
                doc_name TEXT NOT NULL,
                subject TEXT NOT NULL,
                pages INTEGER DEFAULT 0,
                chunks INTEGER DEFAULT 0,
                uploaded_at TEXT NOT NULL,
                course TEXT DEFAULT '',
                level TEXT DEFAULT '',
                needs_ocr INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                course TEXT DEFAULT '',
                level TEXT DEFAULT '',
                question TEXT NOT NULL,
                answer_preview TEXT DEFAULT '',
                source TEXT NOT NULL,
                top_score REAL DEFAULT 0.0,
                retrieval_ok INTEGER DEFAULT 1,
                model_used TEXT DEFAULT '',
                response_time_ms INTEGER DEFAULT 0
            )
        """)
        # Migration: additive columns for databases created by older versions.
        cols = [c[1] for c in conn.execute("PRAGMA table_info(chat_log)").fetchall()]
        additive = {
            "answer_preview": "TEXT DEFAULT ''",
            "response_time_ms": "INTEGER DEFAULT 0",
            "retrieved_chunks": "TEXT DEFAULT ''",
            "reranked": "INTEGER DEFAULT 0",
            "retrieval_mode": "TEXT DEFAULT 'material'",
        }
        for col, ddl in additive.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE chat_log ADD COLUMN {col} {ddl}")
        conn.commit()


def _init_pg_schema() -> None:
    with _pg_conn() as conn:
        for stmt in _PG_SCHEMA:
            conn.execute(stmt)


def _migrate_catalog_json() -> None:
    """One-time import of the legacy cloud_catalog.json when the materials table is empty."""
    catalog_json = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud_catalog.json")
    if not os.path.exists(catalog_json):
        return
    try:
        with open(catalog_json, "r", encoding="utf-8") as f:
            items = json.load(f)
        if items and (_fetch_value("SELECT COUNT(*) FROM materials") or 0) == 0:
            for it in items:
                insert_material(it, replace=False)
    except Exception as e:
        logger.warning("Could not migrate old cloud_catalog.json: %s", e)


def init_db() -> bool:
    """Creates tables if missing. Returns False (and logs) instead of crashing when Postgres is unreachable."""
    try:
        if backend() == "postgres":
            _init_pg_schema()
        else:
            _init_sqlite_schema()
    except Exception as e:
        logger.error("Database init failed (%s backend): %s", backend(), e)
        return False
    _migrate_catalog_json()
    return True


def ping() -> Dict[str, Any]:
    """Cheap connectivity check used by /api/health (also keeps a free Supabase project active)."""
    try:
        _fetch_value("SELECT 1")
        return {"backend": backend(), "ok": True}
    except Exception as e:
        return {"backend": backend(), "ok": False, "error": _pg_last_error or type(e).__name__}


# ---------------------------------------------------------------------------
# Materials
# ---------------------------------------------------------------------------
def get_materials() -> List[Dict[str, Any]]:
    """Retrieves all indexed materials ordered by upload date descending."""
    return _fetch_all("SELECT * FROM materials ORDER BY uploaded_at DESC")


def insert_material(material: Dict[str, Any], replace: bool = True):
    """Inserts or updates a study material record."""
    vals = (
        material.get("id"),
        material.get("doc_name", ""),
        material.get("subject", "General"),
        material.get("pages", 0),
        material.get("chunks", 0),
        material.get("uploaded_at", ""),
        material.get("course", ""),
        material.get("level", ""),
        1 if material.get("needs_ocr") else 0,
    )
    cols = ", ".join(_MATERIAL_COLUMNS)
    placeholders = ", ".join(["?"] * len(_MATERIAL_COLUMNS))
    if backend() == "postgres":
        if replace:
            updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in _MATERIAL_COLUMNS if c != "id")
            conflict = f"ON CONFLICT (id) DO UPDATE SET {updates}"
        else:
            conflict = "ON CONFLICT (id) DO NOTHING"
        with _pg_conn() as conn:
            conn.execute(_pg_sql(f"INSERT INTO materials ({cols}) VALUES ({placeholders}) {conflict}"), vals)
        return
    verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
    with get_connection() as conn:
        conn.execute(f"{verb} INTO materials ({cols}) VALUES ({placeholders})", vals)
        conn.commit()


# ---------------------------------------------------------------------------
# Chat log
# ---------------------------------------------------------------------------
def _write_chat_row(row: Dict[str, Any]) -> None:
    cols = ", ".join(row.keys())
    placeholders = ", ".join(["?"] * len(row))
    sql = f"INSERT INTO chat_log ({cols}) VALUES ({placeholders})"
    if backend() == "postgres":
        with _pg_conn() as conn:
            conn.execute(_pg_sql(sql), tuple(row.values()))
        return
    with get_connection() as conn:
        conn.execute(sql, tuple(row.values()))
        conn.commit()


def _write_chat_row_safely(row: Dict[str, Any]) -> None:
    try:
        _write_chat_row(row)
    except Exception as e:
        # A paused/unreachable database must never affect answering; drop the log row.
        logger.warning("Chat log write skipped: %s", e)


def log_chat_interaction(
    timestamp: str,
    course: str,
    level: str,
    question: str,
    answer_preview: str,
    source: str,
    top_score: Optional[float],
    retrieval_ok: bool,
    model_used: str,
    response_time_ms: int,
    retrieved_chunks: Optional[str] = "",
    reranked: int = 0,
    retrieval_mode: Optional[str] = "material"
):
    """Logs question, answer preview, and retrieval metadata for admin insights.

    Postgres: queued to a background writer thread (never blocks the request).
    SQLite: written synchronously (local file, fast; keeps tests deterministic).
    """
    row = {
        "timestamp": timestamp,
        "course": course,
        "level": level,
        "question": (question or "")[:500],
        "answer_preview": (answer_preview or "")[:200],
        "source": source,
        "top_score": float(top_score) if top_score is not None else 0.0,
        "retrieval_ok": 1 if retrieval_ok else 0,
        "model_used": model_used,
        "response_time_ms": int(response_time_ms),
        "retrieved_chunks": str(retrieved_chunks or ""),
        "reranked": int(reranked or 0),
        "retrieval_mode": str(retrieval_mode or source or "material"),
    }
    if backend() == "postgres":
        _get_writer().submit(_write_chat_row_safely, row)
        return
    _write_chat_row(row)


def get_chat_insights(limit: int = 100) -> Dict[str, Any]:
    """Computes administrative stats and returns recent chat logs."""
    min_score_threshold = float(os.getenv("MIN_SCORE", "0.62"))
    total_chats = _fetch_value("SELECT COUNT(*) FROM chat_log") or 0
    material_count = _fetch_value("SELECT COUNT(*) FROM chat_log WHERE source = 'material'") or 0
    general_count = _fetch_value("SELECT COUNT(*) FROM chat_log WHERE source = 'general'") or 0
    avg_resp_ms = _fetch_value("SELECT AVG(response_time_ms) FROM chat_log WHERE response_time_ms > 0") or 0.0
    retrieval_ok_count = _fetch_value("SELECT COUNT(*) FROM chat_log WHERE retrieval_ok = 1") or 0

    by_course_level: Dict[str, Dict[str, int]] = {}
    for r in _fetch_all("SELECT course, level, COUNT(*) AS cnt FROM chat_log GROUP BY course, level"):
        c_key = r["course"] or "Unknown"
        l_key = r["level"] or "Unknown"
        by_course_level.setdefault(c_key, {})[l_key] = int(r["cnt"])

    recent_rows = []
    for row_dict in _fetch_all(
        """
        SELECT id, timestamp, course, level, question, answer_preview, source, top_score, retrieval_ok, model_used, response_time_ms
        FROM chat_log
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ):
        row_dict["is_low_score"] = bool((row_dict.get("top_score") or 0.0) < min_score_threshold)
        recent_rows.append(row_dict)

    def pct(n: int) -> float:
        return round((n / total_chats * 100), 1) if total_chats > 0 else 0.0

    return {
        "total_chats": total_chats,
        "material_count": material_count,
        "general_count": general_count,
        "material_pct": pct(material_count),
        "general_pct": pct(general_count),
        "avg_response_time_ms": round(float(avg_resp_ms), 1),
        "retrieval_success_rate": pct(retrieval_ok_count),
        "by_course_level": by_course_level,
        "recent_chats": recent_rows,
        "min_score_threshold": min_score_threshold,
    }


def get_all_chat_logs() -> List[Dict[str, Any]]:
    """Retrieves all chat logs for CSV export."""
    return _fetch_all(
        """
        SELECT id, timestamp, course, level, question, answer_preview, source, top_score, retrieval_ok, model_used, response_time_ms
        FROM chat_log
        ORDER BY id DESC
        """
    )
