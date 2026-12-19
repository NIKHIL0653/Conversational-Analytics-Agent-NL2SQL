"""
Audit & Session Store — SQLite backed
--------------------------------------
Two responsibilities:
  1. Session history: persistent conversation messages per session_id
     (supplements LangGraph's in-memory MemorySaver for the API layer).
  2. Audit log: every query attempt is recorded with its outcome, SQL,
     guardrail result, row count, and latency.

Using plain SQLite (via stdlib `sqlite3`) keeps the dependency footprint
minimal and makes the audit trail easy to demonstrate in interviews.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from finquery.config import settings

logger = logging.getLogger("finquery.observability")


def _get_db_path() -> Path:
    return settings.data_dir / "finquery_audit.db"

CREATE_SESSIONS = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,  -- 'user' or 'assistant'
    content     TEXT NOT NULL,
    payload     TEXT,           -- Optional JSON ChatResponse for rich history
    created_at  TEXT NOT NULL
);"""

CREATE_AUDIT = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL,
    user_prompt         TEXT NOT NULL,
    status              TEXT NOT NULL,
    sql_generated       TEXT,
    guardrail_pass      INTEGER,
    row_count           INTEGER,
    latency_ms          REAL,
    model_used          TEXT,
    provider            TEXT,
    input_tokens        INTEGER DEFAULT 0,
    output_tokens       INTEGER DEFAULT 0,
    total_tokens        INTEGER DEFAULT 0,
    llm_calls           INTEGER DEFAULT 0,
    llm_errors          INTEGER DEFAULT 0,
    estimated_cost_usd  REAL DEFAULT 0.0,
    created_at          TEXT NOT NULL
);"""

_AUDIT_MIGRATIONS = {
    "model_used": "TEXT",
    "provider": "TEXT",
    "input_tokens": "INTEGER DEFAULT 0",
    "output_tokens": "INTEGER DEFAULT 0",
    "total_tokens": "INTEGER DEFAULT 0",
    "llm_calls": "INTEGER DEFAULT 0",
    "llm_errors": "INTEGER DEFAULT 0",
    "estimated_cost_usd": "REAL DEFAULT 0.0",
}


@contextmanager
def _db():
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    try:
        con.execute(CREATE_SESSIONS)
        con.execute(CREATE_AUDIT)
        # Safe migration for existing DBs
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)").fetchall()}
        if "payload" not in cols:
            con.execute("ALTER TABLE sessions ADD COLUMN payload TEXT")
        audit_cols = {r[1] for r in con.execute("PRAGMA table_info(audit_logs)").fetchall()}
        for col_name, col_def in _AUDIT_MIGRATIONS.items():
            if col_name not in audit_cols:
                con.execute(f"ALTER TABLE audit_logs ADD COLUMN {col_name} {col_def}")
        con.commit()
        yield con
        con.commit()
    finally:
        con.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ── Session history ──────────────────────────────────────────────────────────

def append_message(
    session_id: str,
    role: str,
    content: str,
    payload: dict[str, Any] | None = None,
) -> None:
    payload_json = json.dumps(payload, default=str) if payload is not None else None
    with _db() as con:
        con.execute(
            "INSERT INTO sessions (session_id, role, content, payload, created_at) VALUES (?,?,?,?,?)",
            (session_id, role, content, payload_json, _now()),
        )


def get_history(session_id: str) -> list[dict[str, Any]]:
    with _db() as con:
        rows = con.execute(
            "SELECT role, content, payload, created_at FROM sessions WHERE session_id=? ORDER BY rowid",
            (session_id,),
        ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if item.get("payload"):
            try:
                item["payload"] = json.loads(item["payload"])
            except Exception:
                item["payload"] = None
        result.append(item)
    return result


def list_sessions(limit: int = 30) -> list[dict[str, Any]]:
    """Return recent chat sessions with their first user message as title."""
    with _db() as con:
        rows = con.execute(
            """
            SELECT
                s.session_id,
                COALESCE(
                    (SELECT content FROM sessions s2
                     WHERE s2.session_id = s.session_id AND s2.role = 'user'
                     ORDER BY s2.rowid ASC LIMIT 1),
                    'New Chat'
                ) AS title,
                MAX(s.created_at) AS updated_at,
                COUNT(*) AS message_count
            FROM sessions s
            GROUP BY s.session_id
            ORDER BY MAX(s.rowid) DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_session(session_id: str) -> None:
    with _db() as con:
        con.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))


# ── Audit log ────────────────────────────────────────────────────────────────

def log_query(
    session_id: str,
    user_prompt: str,
    status: str,
    sql_generated: str | None = None,
    guardrail_pass: bool | None = None,
    row_count: int | None = None,
    latency_ms: float | None = None,
    model_used: str | None = None,
    provider: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int = 0,
    llm_calls: int = 0,
    llm_errors: int = 0,
    estimated_cost_usd: float = 0.0,
) -> None:
    gp = None if guardrail_pass is None else int(guardrail_pass)
    with _db() as con:
        con.execute(
            """INSERT INTO audit_logs
               (session_id, user_prompt, status, sql_generated, guardrail_pass,
                row_count, latency_ms, model_used, provider, input_tokens,
                output_tokens, total_tokens, llm_calls, llm_errors,
                estimated_cost_usd, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                session_id, user_prompt, status, sql_generated, gp,
                row_count, latency_ms, model_used, provider, input_tokens,
                output_tokens, total_tokens, llm_calls, llm_errors,
                estimated_cost_usd, _now(),
            ),
        )


def get_audit_logs(limit: int = 50) -> list[dict[str, Any]]:
    with _db() as con:
        rows = con.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_metrics_summary() -> dict[str, Any]:
    """Aggregate operational & LLM KPIs from audit_logs for /api/v1/metrics."""
    with _db() as con:
        rows = con.execute(
            """SELECT status, guardrail_pass, latency_ms, model_used, provider,
                      input_tokens, output_tokens, total_tokens, llm_calls,
                      llm_errors, estimated_cost_usd
               FROM audit_logs"""
        ).fetchall()

    total = len(rows)
    empty_llm = {
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_tokens": 0,
        "avg_tokens_per_query": 0.0,
        "total_llm_calls": 0,
        "total_llm_errors": 0,
        "total_estimated_cost_usd": 0.0,
        "by_model": {},
        "by_provider": {},
    }
    if total == 0:
        return {
            "total_queries": 0,
            "by_status": {},
            "cache_hit_rate": 0.0,
            "guardrail_block_rate": 0.0,
            "error_rate": 0.0,
            "avg_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
            "llm": empty_llm,
        }

    by_status: dict[str, int] = {}
    latencies: list[float] = []
    blocked = 0
    cache_hits = 0
    errors = 0

    tot_in = 0
    tot_out = 0
    tot_tok = 0
    tot_calls = 0
    tot_llm_err = 0
    tot_cost = 0.0
    by_model: dict[str, dict[str, Any]] = {}
    by_provider: dict[str, dict[str, Any]] = {}

    for r in rows:
        st = r["status"]
        by_status[st] = by_status.get(st, 0) + 1
        if st == "cache_hit":
            cache_hits += 1
        if st == "blocked" or r["guardrail_pass"] == 0:
            blocked += 1
        if st == "error":
            errors += 1
        if r["latency_ms"] is not None:
            latencies.append(float(r["latency_ms"]))

        in_t = int(r["input_tokens"] or 0)
        out_t = int(r["output_tokens"] or 0)
        t_t = int(r["total_tokens"] or 0)
        calls = int(r["llm_calls"] or 0)
        l_err = int(r["llm_errors"] or 0)
        cost = float(r["estimated_cost_usd"] or 0.0)

        tot_in += in_t
        tot_out += out_t
        tot_tok += t_t
        tot_calls += calls
        tot_llm_err += l_err
        tot_cost += cost

        model = r["model_used"]
        if model:
            m_entry = by_model.setdefault(model, {"calls": 0, "tokens": 0, "cost_usd": 0.0})
            m_entry["calls"] += calls or 1
            m_entry["tokens"] += t_t
            m_entry["cost_usd"] = round(m_entry["cost_usd"] + cost, 6)

        prov = r["provider"]
        if prov:
            p_entry = by_provider.setdefault(prov, {"calls": 0, "tokens": 0, "cost_usd": 0.0})
            p_entry["calls"] += calls or 1
            p_entry["tokens"] += t_t
            p_entry["cost_usd"] = round(p_entry["cost_usd"] + cost, 6)

    latencies.sort()
    avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    p95_idx = min(len(latencies) - 1, int(0.95 * len(latencies))) if latencies else 0
    p95_lat = round(latencies[p95_idx], 2) if latencies else 0.0

    return {
        "total_queries": total,
        "by_status": by_status,
        "cache_hit_rate": round(cache_hits / total, 4),
        "guardrail_block_rate": round(blocked / total, 4),
        "error_rate": round(errors / total, 4),
        "avg_latency_ms": avg_lat,
        "p95_latency_ms": p95_lat,
        "llm": {
            "total_input_tokens": tot_in,
            "total_output_tokens": tot_out,
            "total_tokens": tot_tok,
            "avg_tokens_per_query": round(tot_tok / total, 1),
            "total_llm_calls": tot_calls,
            "total_llm_errors": tot_llm_err,
            "total_estimated_cost_usd": round(tot_cost, 6),
            "by_model": by_model,
            "by_provider": by_provider,
        },
    }


def emit_turn_log(
    *,
    trace_id: str,
    session_id: str,
    status: str,
    latency_ms: float,
    cache_hit: bool = False,
    guardrail_pass: bool | None = None,
    row_count: int | None = None,
    project_id: str | None = None,
    model_used: str | None = None,
    provider: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int = 0,
    llm_calls: int = 0,
    estimated_cost_usd: float = 0.0,
) -> dict[str, Any]:
    """
    Emit a structured JSON log line to stdout.
    Google Cloud Run ingests stdout JSON directly into Cloud Logging with
    trace correlation when `logging.googleapis.com/trace` is present.
    """
    severity = "ERROR" if status == "error" else ("WARNING" if status == "blocked" else "INFO")
    record: dict[str, Any] = {
        "severity": severity,
        "event": "finquery_turn",
        "trace_id": trace_id,
        "session_id": session_id,
        "status": status,
        "cache_hit": cache_hit,
        "guardrail_pass": guardrail_pass,
        "row_count": row_count,
        "latency_ms": round(latency_ms, 2),
        "model_used": model_used,
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "llm_calls": llm_calls,
        "estimated_cost_usd": estimated_cost_usd,
        "timestamp": _now(),
    }
    if project_id:
        record["logging.googleapis.com/trace"] = f"projects/{project_id}/traces/{trace_id}"

    print(json.dumps(record), flush=True)
    return record
