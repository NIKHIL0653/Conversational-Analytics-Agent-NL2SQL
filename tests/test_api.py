"""
Integration tests for the FastAPI endpoints.
LangGraph agent calls are mocked so the test suite runs fully offline
(no Gemini API key required in CI).
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Fixtures: use a temp DuckDB file and patch settings + LLM
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True, scope="module")
def patch_settings():
    """Override settings to use a temp DuckDB file."""
    from finquery.config import WarehouseBackend

    tmp_db = Path(tempfile.mkdtemp()) / "test_api.duckdb"
    with (
        patch("finquery.config.settings.warehouse_backend", WarehouseBackend.DUCKDB),
        patch("finquery.config.settings.duckdb_path", tmp_db),
        patch("finquery.config.settings.gemini_api_key", "test-key"),
        patch("finquery.config.settings.gemini_model", "gemini-3.1-flash-lite"),
        patch("finquery.config.settings.semantic_cache_enabled", False),
    ):
        # Clear the warehouse factory cache
        from finquery.warehouse.factory import get_warehouse
        get_warehouse.cache_clear()
        yield
    get_warehouse.cache_clear()


@pytest.fixture(scope="module")
def client():
    from finquery.api.main import app
    return TestClient(app)


# ---------------------------------------------------------------------------
# Health & Schema endpoints (no LLM)
# ---------------------------------------------------------------------------

class TestHealthEndpoint:
    def test_health_ok(self, client):
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        body = resp.json()
        assert "status" in body
        assert "warehouse_connected" in body

    def test_health_shows_backend(self, client):
        resp = client.get("/api/v1/health")
        assert resp.json()["warehouse_backend"] == "duckdb"


class TestSchemaEndpoint:
    def test_schema_returns_tables(self, client):
        resp = client.get("/api/v1/schema")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["tables"]) == 5
        names = {t["name"] for t in body["tables"]}
        assert "loans" in names

    def test_schema_returns_metrics(self, client):
        resp = client.get("/api/v1/schema")
        assert len(resp.json()["metrics"]) >= 4


# ---------------------------------------------------------------------------
# Chat endpoint — mock the LangGraph graph.invoke
# ---------------------------------------------------------------------------

def _make_completed_state(session_id: str, message: str) -> dict:
    """Mock final LangGraph state for a 'completed' response."""
    return {
        "intent": "clear",
        "clarifying_questions": [],
        "suggested_options": [],
        "sql": "SELECT region, COUNT(*) AS loan_count FROM branches b JOIN loans l ON b.branch_id = (SELECT branch_id FROM customers c WHERE c.customer_id = l.customer_id LIMIT 1) GROUP BY region LIMIT 10",
        "guardrail_error": "",
        "execution_error": "",
        "retry_count": 0,
        "query_result": {
            "columns": ["region", "loan_count"],
            "rows": [{"region": "East", "loan_count": 55}, {"region": "West", "loan_count": 48}],
            "row_count": 2,
            "execution_time_ms": 12.5,
            "sql": "SELECT region, loan_count FROM ...",
        },
        "report": {
            "headline": "East region leads with 55 loans",
            "summary": "The East region has the highest number of active loans.",
            "key_metrics": [{"label": "East Loans", "value": "55", "delta": ""}],
            "chart_spec": {"chart_type": "bar", "x_col": "region", "y_col": "loan_count", "title": "Loans by Region"},
            "follow_up_questions": ["What is the delinquency rate by region?"],
            "sql_explanation": "Counts loans per region.",
            "out_of_scope_message": "",
        },
        "messages": [],
    }


def _make_ambiguous_state() -> dict:
    return {
        "intent": "ambiguous",
        "clarifying_questions": ["Which loan type are you interested in?", "What time period?"],
        "suggested_options": ["All loan types", "2025 YTD"],
        "sql": "", "guardrail_error": "", "execution_error": "",
        "retry_count": 0, "query_result": {}, "report": {}, "messages": [],
    }


class TestChatEndpoint:
    def test_chat_returns_completed(self, client):
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_completed_state("sid1", "loan count by region")
            resp = client.post(
                "/api/v1/chat",
                json={"session_id": str(uuid.uuid4()), "message": "loan count by region"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["headline"] != ""
        assert body["row_count"] == 2

    def test_chat_returns_clarification(self, client):
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_ambiguous_state()
            resp = client.post(
                "/api/v1/chat",
                json={"session_id": str(uuid.uuid4()), "message": "how are our loans doing"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "clarification_needed"
        assert len(body["clarifying_questions"]) == 2

    def test_chat_missing_message_fails(self, client):
        resp = client.post("/api/v1/chat", json={"session_id": "abc"})
        assert resp.status_code == 422

    def test_audit_logs_populated(self, client):
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_completed_state("sid2", "top branches")
            client.post(
                "/api/v1/chat",
                json={"session_id": str(uuid.uuid4()), "message": "top branches"},
            )
        resp = client.get("/api/v1/audit")
        assert resp.status_code == 200
        assert len(resp.json()["logs"]) > 0

    def test_session_history(self, client):
        sid = str(uuid.uuid4())
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_completed_state(sid, "net transaction volume")
            client.post("/api/v1/chat", json={"session_id": sid, "message": "net transaction volume"})
        resp = client.get(f"/api/v1/sessions/{sid}")
        assert resp.status_code == 200
        msgs = resp.json()["messages"]
        assert len(msgs) >= 1
        assert msgs[0]["role"] == "user"

    def test_frontend_served(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "FinQuery" in resp.text
        assert "Chat History" not in resp.text

    def test_chat_greeting_bypasses_llm(self, client):
        with patch("finquery.api.main.graph") as mock_graph:
            for greeting in ("hi", "Hello!", "thanks"):
                resp = client.post(
                    "/api/v1/chat",
                    json={"session_id": str(uuid.uuid4()), "message": greeting},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["status"] == "completed"
                assert body["headline"] != ""
                assert len(body["follow_up_questions"]) > 0
            mock_graph.invoke.assert_not_called()

    def test_sessions_list_and_delete(self, client):
        sid = str(uuid.uuid4())
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_completed_state(sid, "branch performance")
            client.post("/api/v1/chat", json={"session_id": sid, "message": "branch performance"})
        list_resp = client.get("/api/v1/sessions")
        assert list_resp.status_code == 200
        ids = {s["session_id"] for s in list_resp.json()["sessions"]}
        assert sid in ids

        del_resp = client.delete(f"/api/v1/sessions/{sid}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True


class TestConversationalFastPath:
    @pytest.mark.parametrize("msg", ["hi", "Hello!", "what can you do?", "thanks", "bye"])
    def test_conversational_bypasses_llm(self, client, msg):
        sid = str(uuid.uuid4())
        with patch("finquery.api.main.graph") as mock_graph:
            resp = client.post("/api/v1/chat", json={"session_id": sid, "message": msg})
            mock_graph.invoke.assert_not_called()
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["headline"]
        assert body["summary"]
        assert len(body["follow_up_questions"]) == 3
        assert body["sql"] == ""

    def test_greeting_with_analytics_question_not_bypassed(self, client):
        sid = str(uuid.uuid4())
        with patch("finquery.api.main.graph") as mock_graph:
            mock_graph.invoke.return_value = _make_completed_state(sid, "hi, what is total loan exposure?")
            resp = client.post(
                "/api/v1/chat",
                json={"session_id": sid, "message": "hi, what is total loan exposure?"},
            )
            mock_graph.invoke.assert_called_once()
        assert resp.status_code == 200
