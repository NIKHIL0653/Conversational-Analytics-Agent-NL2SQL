"""Tests for the Evals Suite and Observability Layer."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from finquery.config import WarehouseBackend
from finquery.evals.runner import run_offline_evals
from finquery.observability.store import emit_turn_log, get_metrics_summary, log_query


class TestOfflineEvals:
    def test_offline_evals_pass_100_percent(self):
        tmp_dir = Path(tempfile.mkdtemp())
        with (
            patch("finquery.evals.runner.settings.data_dir", tmp_dir),
            patch("finquery.evals.runner.settings.warehouse_backend", WarehouseBackend.DUCKDB),
            patch("finquery.evals.runner.settings.schema_top_k", 3),
        ):
            summary = run_offline_evals()
        assert summary["total"] == 14
        assert summary["failed"] == 0
        assert summary["pass_rate"] == 1.0
        assert summary["gate_passed"] is True
        assert summary["metrics"]["guardrail_block_rate"] == 1.0
        assert summary["metrics"]["schema_rag_recall"] == 1.0
        assert summary["metrics"]["avg_token_reduction_pct"] > 0
        assert (tmp_dir / "eval_reports" / "latest_eval.json").exists()


class TestObservability:
    def test_emit_turn_log_cloud_logging_format(self, capsys):
        record = emit_turn_log(
            trace_id="abc123trace",
            session_id="sess-1",
            status="completed",
            latency_ms=42.5,
            cache_hit=False,
            guardrail_pass=True,
            row_count=5,
            project_id="my-gcp-project",
        )
        captured = capsys.readouterr().out.strip()
        parsed = json.loads(captured)
        assert parsed["severity"] == "INFO"
        assert parsed["trace_id"] == "abc123trace"
        assert parsed["logging.googleapis.com/trace"] == "projects/my-gcp-project/traces/abc123trace"
        assert record["latency_ms"] == 42.5

    def test_metrics_summary_and_endpoint(self):
        tmp_dir = Path(tempfile.mkdtemp())
        with (
            patch("finquery.observability.store.settings.data_dir", tmp_dir),
            patch("finquery.config.settings.data_dir", tmp_dir),
            patch("finquery.config.settings.warehouse_backend", WarehouseBackend.DUCKDB),
            patch("finquery.config.settings.duckdb_path", tmp_dir / "test.duckdb"),
            patch("finquery.config.settings.gemini_api_key", "test-key"),
        ):
            log_query(
                "s1", "q1", "completed",
                guardrail_pass=True, row_count=3, latency_ms=100.0,
                model_used="gemini-3.1-flash-lite", provider="gemini",
                input_tokens=400, output_tokens=100, total_tokens=500,
                llm_calls=2, estimated_cost_usd=0.00006,
            )
            log_query("s1", "q2", "cache_hit", guardrail_pass=True, row_count=3, latency_ms=5.0)
            log_query("s1", "DROP TABLE loans", "blocked", guardrail_pass=False, latency_ms=12.0)

            summary = get_metrics_summary()
            assert summary["total_queries"] == 3
            assert summary["cache_hit_rate"] == round(1 / 3, 4)
            assert summary["guardrail_block_rate"] == round(1 / 3, 4)
            assert summary["error_rate"] == 0.0
            assert summary["llm"]["total_tokens"] == 500
            assert "gemini-3.1-flash-lite" in summary["llm"]["by_model"]
            assert "gemini" in summary["llm"]["by_provider"]

            from finquery.api.main import app
            client = TestClient(app)
            resp = client.get("/api/v1/metrics")
            assert resp.status_code == 200
            body = resp.json()
            assert body["total_queries"] == 3
            assert body["llm"]["total_tokens"] == 500
            assert "cache" in body

            ui_resp = client.get("/")
            assert "Enterprise LLM Observability" not in ui_resp.text
            assert 'id="tab-obs"' not in ui_resp.text

    def test_llm_usage_callback_and_langfuse_graceful_disable(self):
        import uuid

        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, LLMResult

        from finquery.observability.llm_observer import LLMObserver, get_langfuse_client

        cb = LLMObserver(trace_id=uuid.uuid4().hex, session_id="sess-test")
        run_id = uuid.uuid4()
        cb.on_llm_start(
            {"kwargs": {"model": "gemini-3.1-flash-lite"}},
            ["test"],
            run_id=run_id,
        )
        msg = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 1000, "output_tokens": 250, "total_tokens": 1250},
        )
        cb.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]), run_id=run_id)
        stats = cb.summary()
        assert stats["model_used"] == "gemini-3.1-flash-lite"
        assert stats["provider"] == "gemini"
        assert stats["total_tokens"] == 1250
        assert stats["llm_calls"] == 1
        assert stats["estimated_cost_usd"] > 0
        assert len(cb.generations) == 1

        get_langfuse_client.cache_clear()
        with (
            patch("finquery.observability.llm_observer.settings.langfuse_public_key", None),
            patch("finquery.observability.llm_observer.settings.langfuse_secret_key", None),
        ):
            assert get_langfuse_client() is None
            cb.finalize(user_prompt="test", status="completed", guardrail_pass=True)

        from finquery.config import Settings
        s = Settings(
            gemini_api_key="test",
            langfuse_host="https://cloud.langfuse.com",
            langfuse_base_url="https://us.cloud.langfuse.com",
        )
        assert s.effective_langfuse_url == "https://us.cloud.langfuse.com"
        get_langfuse_client.cache_clear()
