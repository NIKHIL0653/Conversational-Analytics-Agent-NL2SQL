"""
FastAPI Application — FinQuery API
------------------------------------
Minimal, well-documented REST API that:
  - Receives chat messages from the Streamlit frontend
  - Runs the LangGraph agent graph per session
  - Returns structured responses (clarification or executive report)
  - Exposes audit logs and schema metadata for the UI sidebars

All endpoints return JSON.  OpenAPI docs are auto-generated at /docs.
"""
from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

from finquery.agent.graph import graph, match_conversational_intent
from finquery.agent.llm_router import get_routing_summary
from finquery.cache.semantic_cache import get_semantic_cache
from finquery.config import settings
from finquery.observability.llm_observer import LLMObserver
from finquery.observability.store import (
    append_message,
    delete_session,
    emit_turn_log,
    get_audit_logs,
    get_history,
    get_metrics_summary,
    list_sessions,
    log_query,
)
from finquery.semantic_layer.loader import load_catalog
from finquery.warehouse.factory import get_warehouse

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Warm up semantic catalog, cache, and warehouse on container startup."""
    try:
        load_catalog()
        get_semantic_cache()
        get_warehouse().health_check()
    except Exception:
        pass
    yield


app = FastAPI(
    title="FinQuery API",
    description="Enterprise conversational analytics agent for financial banking.",
    version="1.0.0",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if (FRONTEND_DIR / "static").exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")


@app.get("/", include_in_schema=False)
def serve_frontend() -> FileResponse:
    """Serve the single-page FinQuery web UI."""
    return FileResponse(str(FRONTEND_DIR / "index.html"))


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    session_id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        description="Stable session ID for multi-turn conversations.",
    )
    message: str = Field(..., description="User's plain-English question.")


class KeyMetricOut(BaseModel):
    label: str
    value: str
    delta: str = ""


class ChartSpecOut(BaseModel):
    chart_type: str
    x_col: str = ""
    y_col: str = ""
    title: str = ""


class ChatResponse(BaseModel):
    session_id: str
    status: str           # "completed" | "clarification_needed" | "blocked" | "error" | "out_of_scope"
    # Populated when status == "clarification_needed"
    clarifying_questions: list[str] = []
    suggested_options: list[str] = []
    # Populated when status == "completed"
    headline: str = ""
    summary: str = ""
    key_metrics: list[KeyMetricOut] = []
    chart_spec: ChartSpecOut | None = None
    follow_up_questions: list[str] = []
    sql: str = ""
    sql_explanation: str = ""
    columns: list[str] = []
    rows: list[dict] = []
    row_count: int = 0
    execution_time_ms: float = 0.0
    # Populated on error/blocked
    error_message: str = ""
    latency_ms: float = 0.0
    cache_hit: bool = False


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _is_llm_configured() -> bool:
    return bool(get_routing_summary()["active_providers"])


@app.get("/api/v1/health", tags=["System"])
def health() -> dict[str, Any]:
    """Health check: confirms the API is up and the warehouse is reachable."""
    db_ok = False
    error_detail = None
    try:
        warehouse = get_warehouse()
        db_ok = warehouse.health_check()
    except Exception as e:
        error_detail = str(e)

    resp: dict[str, Any] = {
        "status": "ok" if db_ok else "degraded",
        "warehouse_backend": settings.warehouse_backend.value,
        "warehouse_connected": db_ok,
        "gemini_model": settings.gemini_model,
        "llm_configured": _is_llm_configured(),
        "llm_routing": get_routing_summary(),
        "semantic_cache_enabled": settings.semantic_cache_enabled,
    }
    if error_detail:
        resp["error"] = error_detail
    return resp


@app.get("/api/v1/schema", tags=["Metadata"])
def schema() -> dict[str, Any]:
    """Returns the semantic catalog: tables, columns, KPI definitions."""
    catalog = load_catalog()
    return {
        "tables": [t.model_dump() for t in catalog.tables],
        "metrics": [m.model_dump() for m in catalog.metrics],
    }


@app.get("/api/v1/sessions", tags=["Sessions"])
def sessions_list(limit: int = 30) -> dict[str, Any]:
    """Returns recent chat sessions for the sidebar history."""
    return {"sessions": list_sessions(limit=limit)}


@app.get("/api/v1/sessions/{session_id}", tags=["Sessions"])
def session_history(session_id: str) -> dict[str, Any]:
    """Returns the full conversation history for a session."""
    history = get_history(session_id)
    return {"session_id": session_id, "messages": history}


@app.delete("/api/v1/sessions/{session_id}", tags=["Sessions"])
def session_delete(session_id: str) -> dict[str, Any]:
    """Deletes a chat session from history."""
    delete_session(session_id)
    return {"deleted": True, "session_id": session_id}


@app.get("/api/v1/audit", tags=["Observability"])
def audit_logs(limit: int = 50) -> dict[str, Any]:
    """Returns recent query audit logs (most recent first)."""
    logs = get_audit_logs(limit=limit)
    return {"logs": logs}


@app.get("/api/v1/cache/stats", tags=["Observability"])
def cache_stats() -> dict[str, Any]:
    """Returns semantic cache entry count and total hit count."""
    return {"enabled": settings.semantic_cache_enabled, **get_semantic_cache().stats()}


@app.get("/api/v1/metrics", tags=["Observability"])
def metrics() -> dict[str, Any]:
    """Returns aggregated operational & latency metrics for monitoring."""
    return {
        **get_metrics_summary(),
        "cache": {"enabled": settings.semantic_cache_enabled, **get_semantic_cache().stats()},
    }


def _extract_trace_id(request: Request | None) -> str:
    if request is not None:
        header = request.headers.get("X-Cloud-Trace-Context", "")
        if header:
            return header.split("/")[0]
    return uuid.uuid4().hex


@app.delete("/api/v1/cache", tags=["Observability"])
def cache_clear() -> dict[str, bool]:
    """Clears the semantic query cache."""
    get_semantic_cache().clear()
    return {"cleared": True}


@app.post("/api/v1/chat", response_model=ChatResponse, tags=["Agent"])
def chat(req: ChatRequest, request: Request, background_tasks: BackgroundTasks) -> ChatResponse:
    """
    Main conversational endpoint.
    
    Runs the LangGraph agent and returns either:
      - Clarifying questions (status=clarification_needed)
      - An executive report + data (status=completed)
      - A blocked/error response
    """
    t0 = time.perf_counter()
    session_id = req.session_id
    trace_id = _extract_trace_id(request)

    observer = LLMObserver(trace_id=trace_id, session_id=session_id)
    backend_name = getattr(settings.warehouse_backend, "value", str(settings.warehouse_backend))

    def _record(
        status: str,
        *,
        sql: str | None = None,
        guardrail_pass: bool | None = None,
        row_count: int | None = None,
        cache_hit: bool = False,
        latency_ms: float,
    ) -> None:
        llm_stats = observer.summary()
        log_query(
            session_id,
            req.message,
            status,
            sql_generated=sql,
            guardrail_pass=guardrail_pass,
            row_count=row_count,
            latency_ms=latency_ms,
            **llm_stats,
        )
        emit_turn_log(
            trace_id=trace_id,
            session_id=session_id,
            status=status,
            latency_ms=latency_ms,
            cache_hit=cache_hit,
            guardrail_pass=guardrail_pass,
            row_count=row_count,
            project_id=settings.bq_project_id,
            model_used=llm_stats["model_used"],
            provider=llm_stats["provider"],
            input_tokens=llm_stats["input_tokens"],
            output_tokens=llm_stats["output_tokens"],
            total_tokens=llm_stats["total_tokens"],
            llm_calls=llm_stats["llm_calls"],
            estimated_cost_usd=llm_stats["estimated_cost_usd"],
        )
        background_tasks.add_task(
            observer.finalize,
            user_prompt=req.message,
            status=status,
            guardrail_pass=guardrail_pass,
            cache_hit=cache_hit,
            tags=["finquery", backend_name],
        )

    # Persist user message to audit store
    append_message(session_id, "user", req.message)

    # ── Zero-LLM conversational fast-path (greetings, help, courtesies) ────
    fast_reply = match_conversational_intent(req.message)
    if fast_reply:
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        resp = ChatResponse(
            session_id=session_id,
            status="completed",
            headline=fast_reply["headline"],
            summary=fast_reply["summary"],
            follow_up_questions=fast_reply["follow_up_questions"],
            latency_ms=latency_ms,
        )
        append_message(session_id, "assistant", resp.headline, payload=resp.model_dump())
        _record("conversational", latency_ms=latency_ms)
        return resp

    # ── Semantic Cache lookup (zero LLM cost on repeat executive queries) ─
    if settings.semantic_cache_enabled:
        cached = get_semantic_cache().lookup(req.message, backend=backend_name)
        if cached:
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            cached["session_id"] = session_id
            cached["cache_hit"] = True
            cached["latency_ms"] = latency_ms
            resp = ChatResponse(**cached)
            append_message(session_id, "assistant", resp.headline, payload=resp.model_dump())
            _record(
                "cache_hit",
                sql=resp.sql,
                guardrail_pass=True,
                row_count=resp.row_count,
                cache_hit=True,
                latency_ms=latency_ms,
            )
            return resp

    # Build initial state payload + LLMObserver callback
    config: dict[str, Any] = {
        "configurable": {"thread_id": session_id},
        "callbacks": [observer],
    }
    state_input = {
        "messages": [HumanMessage(content=req.message)],
        "session_id": session_id,
        "intent": "",
        "clarifying_questions": [],
        "suggested_options": [],
        "sql": "",
        "tables_used": [],
        "guardrail_error": "",
        "execution_error": "",
        "retry_count": 0,
        "query_result": {},
        "report": {},
    }

    if not _is_llm_configured():
        latency_ms = (time.perf_counter() - t0) * 1000
        msg = (
            "GEMINI_API_KEY is not configured. Open `.env`, replace `your-gemini-api-key-here` "
            "with your key from https://aistudio.google.com/app/apikey, and restart the FastAPI server."
        )
        _record("error", latency_ms=round(latency_ms, 2))
        return ChatResponse(
            session_id=session_id,
            status="error",
            error_message=msg,
            latency_ms=round(latency_ms, 2),
        )

    try:
        final_state = graph.invoke(state_input, config=config)
    except Exception as e:
        latency_ms = (time.perf_counter() - t0) * 1000
        err_text = str(e)
        if "API_KEY_INVALID" in err_text or "API key not valid" in err_text:
            err_text = (
                "Invalid GEMINI_API_KEY. Please check your key in `.env` "
                "(https://aistudio.google.com/app/apikey) and restart the FastAPI server."
            )
        _record("error", latency_ms=round(latency_ms, 2))
        return ChatResponse(
            session_id=session_id,
            status="error",
            error_message=err_text,
            latency_ms=round(latency_ms, 2),
        )

    latency_ms = (time.perf_counter() - t0) * 1000
    intent = final_state.get("intent", "")
    report = final_state.get("report", {})
    qr = final_state.get("query_result", {})

    # ── Conversational fast-path (if invoked via graph directly) ───────────
    if intent == "conversational":
        resp = ChatResponse(
            session_id=session_id,
            status="completed",
            headline=report.get("headline", ""),
            summary=report.get("summary", ""),
            follow_up_questions=report.get("follow_up_questions", []),
            latency_ms=round(latency_ms, 2),
        )
        append_message(session_id, "assistant", resp.headline, payload=resp.model_dump())
        _record("conversational", latency_ms=round(latency_ms, 2))
        return resp

    # ── Clarification needed ──────────────────────────────────────────────
    if intent == "ambiguous":
        questions = final_state.get("clarifying_questions", [])
        options = final_state.get("suggested_options", [])
        resp = ChatResponse(
            session_id=session_id,
            status="clarification_needed",
            clarifying_questions=questions,
            suggested_options=options,
            latency_ms=round(latency_ms, 2),
        )
        append_message(
            session_id,
            "assistant",
            "Clarifying questions: " + "; ".join(questions),
            payload=resp.model_dump(),
        )
        _record("clarification_needed", latency_ms=round(latency_ms, 2))
        return resp

    # ── Out of scope ──────────────────────────────────────────────────────
    if intent == "out_of_scope":
        resp = ChatResponse(
            session_id=session_id,
            status="out_of_scope",
            error_message=report.get("out_of_scope_message", ""),
            latency_ms=round(latency_ms, 2),
        )
        append_message(session_id, "assistant", resp.error_message, payload=resp.model_dump())
        _record("out_of_scope", latency_ms=round(latency_ms, 2))
        return resp

    # ── Blocked / max retries exhausted ──────────────────────────────────
    guardrail_error = final_state.get("guardrail_error", "")
    exec_error = final_state.get("execution_error", "")
    if guardrail_error or exec_error:
        err = guardrail_error or exec_error
        sql = final_state.get("sql", "")
        resp = ChatResponse(
            session_id=session_id,
            status="blocked",
            sql=sql,
            error_message=err,
            latency_ms=round(latency_ms, 2),
        )
        append_message(session_id, "assistant", err, payload=resp.model_dump())
        _record("blocked", sql=sql, guardrail_pass=False, latency_ms=round(latency_ms, 2))
        return resp

    # ── Completed: executive report ───────────────────────────────────────
    sql = qr.get("sql", final_state.get("sql", ""))
    key_metrics = [KeyMetricOut(**m) for m in report.get("key_metrics", [])]
    cs_raw = report.get("chart_spec", {})
    chart_spec = ChartSpecOut(**cs_raw) if cs_raw else None

    resp = ChatResponse(
        session_id=session_id,
        status="completed",
        headline=report.get("headline", ""),
        summary=report.get("summary", ""),
        key_metrics=key_metrics,
        chart_spec=chart_spec,
        follow_up_questions=report.get("follow_up_questions", []),
        sql=sql,
        sql_explanation=report.get("sql_explanation", ""),
        columns=qr.get("columns", []),
        rows=qr.get("rows", []),
        row_count=qr.get("row_count", 0),
        execution_time_ms=qr.get("execution_time_ms", 0.0),
        latency_ms=round(latency_ms, 2),
    )
    if settings.semantic_cache_enabled:
        get_semantic_cache().store(req.message, backend=backend_name, payload=resp.model_dump())

    append_message(session_id, "assistant", report.get("headline", ""), payload=resp.model_dump())
    _record(
        "completed",
        sql=sql,
        guardrail_pass=True,
        row_count=qr.get("row_count", 0),
        latency_ms=round(latency_ms, 2),
    )
    return resp
