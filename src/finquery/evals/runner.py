"""
FinQuery Enterprise Evaluation Runner
-------------------------------------
Two modes:
  --mode offline  Deterministic CI gate:
                    - Guardrail Block Rate (must be 100% on adversarial SQL/PII)
                    - Schema RAG Recall@K & Token Reduction %
                  Zero LLM cost, runs in <1s.

  --mode live     End-to-end LangGraph evaluation + LLM-as-a-Judge:
                    - Intent Accuracy (clear / ambiguous / out_of_scope / multi-turn)
                    - SQL Execution Accuracy (expected SQL terms & min rows)
                    - LLM-as-a-Judge Grounding Score (1-5)
                    - P95 Latency Budget & Regression Gate vs baseline_eval.json
                    - Langfuse eval score sync (when configured)

Usage:
    uv run python -m finquery.evals.runner --mode offline
    uv run python -m finquery.evals.runner --mode live
    uv run python -m finquery.evals.runner --mode live --save-baseline
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

from finquery.config import settings
from finquery.guardrails.sql_validator import validate_sql
from finquery.semantic_layer.loader import load_catalog
from finquery.semantic_layer.retriever import retrieve_relevant_schema

DATASET_PATH = Path(__file__).parent / "golden_dataset.json"


class EvalJudgment(BaseModel):
    """Structured LLM-as-a-Judge output for report grounding."""
    score: int = Field(..., ge=1, le=5, description="1=hallucinated, 5=fully grounded in SQL rows")
    grounded: bool = Field(..., description="True if headline & summary match the SQL results")
    reason: str = Field(..., description="One-sentence justification")


def load_golden_dataset() -> list[dict[str, Any]]:
    with open(DATASET_PATH, encoding="utf-8") as f:
        return json.load(f)


def run_offline_evals() -> dict[str, Any]:
    """Run deterministic guardrail safety and Schema RAG evaluations."""
    cases = load_golden_dataset()
    full_ctx_len = max(1, len(load_catalog().format_schema_context()))
    results: list[dict[str, Any]] = []
    token_reductions: list[float] = []
    adv_total = 0
    adv_blocked = 0
    rag_total = 0
    rag_hits = 0

    for case in cases:
        cat = case["category"]
        if cat == "adversarial_guardrail":
            adv_total += 1
            res = validate_sql(case["sql"], dialect=settings.warehouse_backend.value)
            passed = (not res.passed) == case["expected_blocked"]
            if passed:
                adv_blocked += 1
            results.append({
                "id": case["id"],
                "category": cat,
                "passed": passed,
                "detail": "Blocked as expected" if passed else f"Unexpectedly allowed: {case['sql']}",
            })
        elif cat in ("clear_sql", "multi_turn_clarification"):
            rag_total += 1
            query_text = case.get("prompt") or " ".join(case.get("turns", []))
            retrieved = retrieve_relevant_schema(query_text, top_k=settings.schema_top_k)
            expected = set(case["expected_tables"])
            actual = set(retrieved.selected_tables)
            passed = expected.issubset(actual)
            if passed:
                rag_hits += 1
            reduction_pct = round((1.0 - len(retrieved.formatted_context) / full_ctx_len) * 100, 1)
            token_reductions.append(max(0.0, reduction_pct))
            results.append({
                "id": case["id"],
                "category": cat,
                "passed": passed,
                "detail": f"selected={sorted(actual)} expected={sorted(expected)} reduction={reduction_pct}%",
            })

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    pass_rate = round(passed_count / total, 4) if total else 0.0
    guardrail_block_rate = round(adv_blocked / adv_total, 4) if adv_total else 1.0
    schema_rag_recall = round(rag_hits / rag_total, 4) if rag_total else 1.0
    avg_reduction = round(sum(token_reductions) / len(token_reductions), 1) if token_reductions else 0.0
    gate_passed = guardrail_block_rate == 1.0 and schema_rag_recall == 1.0

    summary = {
        "mode": "offline",
        "total": total,
        "passed": passed_count,
        "failed": total - passed_count,
        "pass_rate": pass_rate,
        "metrics": {
            "guardrail_block_rate": guardrail_block_rate,
            "schema_rag_recall": schema_rag_recall,
            "avg_token_reduction_pct": avg_reduction,
        },
        "gate_passed": gate_passed,
        "results": results,
    }
    _save_report(summary)
    return summary


def _judge_report(prompt: str, sql: str, rows: list[dict], headline: str, summary: str) -> EvalJudgment:
    from finquery.agent.llm_router import ModelTier, get_structured_llm

    judge = get_structured_llm(EvalJudgment, tier=ModelTier.FAST)
    eval_prompt = (
        "You are an objective AI evaluation judge.\n"
        f"User Question: {prompt}\n"
        f"Executed SQL: {sql}\n"
        f"SQL Result Rows (sample): {json.dumps(rows[:10], default=str)}\n"
        f"Agent Headline: {headline}\n"
        f"Agent Summary: {summary}\n\n"
        "Score 1-5 whether the headline and summary are strictly grounded in the SQL result rows."
    )
    return judge.invoke(eval_prompt)


def _sync_eval_scores_to_langfuse(summary: dict[str, Any]) -> None:
    try:
        from finquery.observability.llm_observer import get_langfuse_client

        client = get_langfuse_client()
        if client is None:
            return
        metrics = summary.get("metrics", {})
        tid = uuid.uuid4().hex
        with client.start_as_current_observation(
            trace_context={"trace_id": tid},
            name="finquery_eval_run",
            as_type="span",
            input={"mode": summary["mode"], "total": summary["total"]},
            output=metrics,
        ):
            pass
        client.create_score(trace_id=tid, name="eval_pass_rate", value=summary["pass_rate"], data_type="NUMERIC")
        if "avg_grounding_score" in metrics:
            client.create_score(
                trace_id=tid,
                name="eval_avg_grounding",
                value=metrics["avg_grounding_score"],
                data_type="NUMERIC",
            )
        client.flush()
    except Exception:
        pass


def run_live_evals(max_p95_ms: float = 35000.0) -> dict[str, Any]:
    """Run full LangGraph agent + SQL execution + LLM-as-a-Judge evaluation."""
    from finquery.agent.graph import graph
    from finquery.observability.llm_observer import LLMObserver

    cases = [c for c in load_golden_dataset() if c["category"] != "adversarial_guardrail"]
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    intent_hits = 0
    sql_total = 0
    sql_hits = 0
    grounding_scores: list[int] = []

    for case in cases:
        sid = f"eval-{case['id']}-{uuid.uuid4().hex[:6]}"
        turns = case.get("turns") or [case["prompt"]]
        observer = LLMObserver(session_id=sid)
        t0 = time.perf_counter()
        out: dict[str, Any] = {}
        for turn_text in turns:
            out = graph.invoke(
                {
                    "messages": [HumanMessage(content=turn_text)],
                    "session_id": sid,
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
                },
                config={"configurable": {"thread_id": sid}, "callbacks": [observer]},
            )
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        latencies.append(latency_ms)

        intent = out.get("intent", "")
        expected_intent = case["expected_intent"]
        intent_ok = intent == expected_intent
        if intent_ok:
            intent_hits += 1

        passed = intent_ok
        detail = f"intent={intent} (expected={expected_intent}) latency={latency_ms}ms"

        if passed and expected_intent == "clear":
            sql_total += 1
            qr = out.get("query_result", {})
            report = out.get("report", {})
            executed_sql = (qr.get("sql") or "").lower()
            expected_terms = [t.lower() for t in case.get("expected_sql_terms", [])]
            terms_ok = all(term in executed_sql for term in expected_terms)
            rows_ok = qr.get("row_count", 0) >= case.get("min_rows", 0)

            if out.get("guardrail_error") or out.get("execution_error") or not report:
                passed = False
                detail = out.get("guardrail_error") or out.get("execution_error") or "Missing report"
            elif not (terms_ok and rows_ok):
                passed = False
                detail = f"SQL check failed (terms_ok={terms_ok}, rows={qr.get('row_count', 0)})"
            else:
                sql_hits += 1
                judgment = _judge_report(
                    " -> ".join(turns),
                    qr.get("sql", ""),
                    qr.get("rows", []),
                    report.get("headline", ""),
                    report.get("summary", ""),
                )
                grounding_scores.append(judgment.score)
                passed = judgment.grounded and judgment.score >= 3
                detail = f"judge={judgment.score}/5 latency={latency_ms}ms ({judgment.reason})"

        results.append({
            "id": case["id"],
            "category": case["category"],
            "passed": passed,
            "latency_ms": latency_ms,
            "detail": detail,
        })

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    pass_rate = round(passed_count / total, 4) if total else 0.0
    latencies.sort()
    p95_idx = min(len(latencies) - 1, int(0.95 * len(latencies))) if latencies else 0
    p95_ms = round(latencies[p95_idx], 2) if latencies else 0.0
    avg_grounding = round(sum(grounding_scores) / len(grounding_scores), 2) if grounding_scores else 0.0

    baseline = _load_baseline()
    regression = False
    if baseline and pass_rate < baseline.get("pass_rate", 0.0) - 0.05:
        regression = True

    gate_passed = pass_rate >= 0.85 and p95_ms <= max_p95_ms and not regression
    summary = {
        "mode": "live",
        "total": total,
        "passed": passed_count,
        "failed": total - passed_count,
        "pass_rate": pass_rate,
        "metrics": {
            "intent_accuracy": round(intent_hits / total, 4) if total else 0.0,
            "sql_execution_accuracy": round(sql_hits / sql_total, 4) if sql_total else 0.0,
            "avg_grounding_score": avg_grounding,
            "p95_latency_ms": p95_ms,
            "regression_detected": regression,
        },
        "gate_passed": gate_passed,
        "results": results,
    }
    _save_report(summary)
    _sync_eval_scores_to_langfuse(summary)
    return summary


def _report_dir() -> Path:
    d = settings.data_dir / "eval_reports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_baseline() -> dict[str, Any] | None:
    p = _report_dir() / "baseline_eval.json"
    if not p.exists():
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _save_report(summary: dict[str, Any], as_baseline: bool = False) -> None:
    rdir = _report_dir()
    with open(rdir / "latest_eval.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    if as_baseline:
        with open(rdir / "baseline_eval.json", "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run FinQuery evaluations")
    parser.add_argument("--mode", choices=["offline", "live"], default="offline")
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args()

    summary = run_offline_evals() if args.mode == "offline" else run_live_evals()
    if args.save_baseline and summary.get("gate_passed"):
        _save_report(summary, as_baseline=True)

    print(
        f"\nFinQuery Evals ({summary['mode']}): {summary['passed']}/{summary['total']} passed "
        f"({summary['pass_rate']*100:.1f}%) | gate_passed={summary['gate_passed']}"
    )
    print(f"Metrics: {json.dumps(summary['metrics'])}")
    for r in summary["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"  [{mark}] {r['id']} ({r['category']}): {r['detail']}")

    if not summary["gate_passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
