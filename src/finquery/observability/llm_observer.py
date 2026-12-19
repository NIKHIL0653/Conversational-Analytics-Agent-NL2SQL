"""
LLM Observability — Token, Cost, Latency & Langfuse Telemetry
-------------------------------------------------------------
Single-responsibility module for capturing per-LLM-call metrics and streaming
complete traces, generations (model, usage_details, cost_details), and scores
to Langfuse (when configured), while gracefully degrading to local-only mode.
"""
from __future__ import annotations

import os
import time
from functools import lru_cache
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

from finquery.config import settings

# Reference per-1M-token USD pricing (input, output) for cost attribution
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.1-flash-lite": (0.075, 0.30),
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "gemini-3.5-flash": (0.15, 0.60),
    "gemini-3.7-flash": (0.15, 0.60),
    "nvidia/nemotron-3.5-lightning-30b-a3b": (0.10, 0.30),
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (0.35, 1.00),
}
_DEFAULT_PRICING_PER_1M = (0.15, 0.60)


def _is_valid_key(key: str | None) -> bool:
    if not key:
        return False
    cleaned = key.strip()
    return bool(cleaned) and not cleaned.startswith("your-")


def _infer_provider(model_name: str) -> str:
    lower = model_name.lower()
    if ":free" in lower or "openrouter" in lower or "meta-llama/" in lower:
        return "openrouter"
    if "nemotron" in lower or "nvidia/" in lower:
        return "nvidia"
    if "gemini" in lower:
        return "gemini"
    return "unknown"


def _estimate_cost(model_name: str, input_tokens: int, output_tokens: int) -> tuple[float, float, float]:
    clean = model_name.removeprefix("models/")
    in_rate, out_rate = _MODEL_PRICING_PER_1M.get(clean, _DEFAULT_PRICING_PER_1M)
    in_cost = round((input_tokens * in_rate) / 1_000_000, 6)
    out_cost = round((output_tokens * out_rate) / 1_000_000, 6)
    return in_cost, out_cost, round(in_cost + out_cost, 6)


@lru_cache(maxsize=1)
def get_langfuse_client() -> Any:
    """Initialize and cache a singleton Langfuse client (avoids OTEL thread leaks)."""
    if not (_is_valid_key(settings.langfuse_public_key) and _is_valid_key(settings.langfuse_secret_key)):
        return None

    langfuse_url = settings.effective_langfuse_url
    os.environ["LANGFUSE_PUBLIC_KEY"] = settings.langfuse_public_key or ""
    os.environ["LANGFUSE_SECRET_KEY"] = settings.langfuse_secret_key or ""
    os.environ["LANGFUSE_HOST"] = langfuse_url
    os.environ["LANGFUSE_BASE_URL"] = langfuse_url

    from langfuse import Langfuse

    return Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        host=langfuse_url,
    )


class LLMObserver(BaseCallbackHandler):
    """Captures per-call LLM tokens, cost, latency, and publishes to Langfuse."""

    def __init__(self, trace_id: str | None = None, session_id: str | None = None) -> None:
        super().__init__()
        self.trace_id = trace_id
        self.session_id = session_id
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0
        self.llm_calls = 0
        self.llm_errors = 0
        self.estimated_cost_usd = 0.0
        self.model_used: str | None = None
        self.provider: str | None = None
        self.generations: list[dict[str, Any]] = []
        self._inflight: dict[Any, dict[str, Any]] = {}

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: Any,
        invocation_params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        params = invocation_params or {}
        model = (
            params.get("model")
            or params.get("model_name")
            or (serialized.get("kwargs") or {}).get("model")
            or (serialized.get("kwargs") or {}).get("model_name")
            or ""
        )
        prompt_preview = (prompts[0][:500] if prompts else "")
        self._inflight[run_id] = {
            "model": str(model),
            "t0": time.perf_counter(),
            "prompt_preview": prompt_preview,
        }

    def on_llm_end(self, response: LLMResult, *, run_id: Any, **kwargs: Any) -> None:
        self.llm_calls += 1
        ctx = self._inflight.pop(run_id, {})
        model_name = ctx.get("model", "")
        latency_ms = round((time.perf_counter() - ctx.get("t0", time.perf_counter())) * 1000, 2)

        in_tok = 0
        out_tok = 0
        tot_tok = 0
        output_preview = ""

        if response.generations:
            gen0 = response.generations[0][0]
            output_preview = str(getattr(gen0, "text", "") or "")[:500]
            msg = getattr(gen0, "message", None)
            if msg and not output_preview:
                output_preview = str(getattr(msg, "content", "") or "")[:500]
            usage = getattr(msg, "usage_metadata", None) if msg else None
            if isinstance(usage, dict):
                in_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                tot_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
            resp_meta = getattr(msg, "response_metadata", None) if msg else None
            if isinstance(resp_meta, dict) and not model_name:
                model_name = str(resp_meta.get("model_name") or resp_meta.get("model") or "")

        if tot_tok == 0 and isinstance(response.llm_output, dict):
            tu = response.llm_output.get("token_usage") or response.llm_output.get("usage") or {}
            if isinstance(tu, dict):
                in_tok = int(tu.get("prompt_tokens") or tu.get("input_tokens") or 0)
                out_tok = int(tu.get("completion_tokens") or tu.get("output_tokens") or 0)
                tot_tok = int(tu.get("total_tokens") or (in_tok + out_tok))
            if not model_name:
                model_name = str(response.llm_output.get("model_name") or "")

        clean_model = model_name.removeprefix("models/") if model_name else "unknown"
        provider = _infer_provider(clean_model)
        in_cost, out_cost, tot_cost = _estimate_cost(clean_model, in_tok, out_tok)

        if clean_model != "unknown":
            self.model_used = clean_model
            self.provider = provider
            from finquery.agent.llm_router import record_model_success
            record_model_success(clean_model)

        self.input_tokens += in_tok
        self.output_tokens += out_tok
        self.total_tokens += tot_tok
        self.estimated_cost_usd = round(self.estimated_cost_usd + tot_cost, 6)

        self.generations.append(
            {
                "model": clean_model,
                "provider": provider,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": tot_tok,
                "input_cost_usd": in_cost,
                "output_cost_usd": out_cost,
                "cost_usd": tot_cost,
                "latency_ms": latency_ms,
                "prompt_preview": ctx.get("prompt_preview", ""),
                "output_preview": output_preview,
            }
        )

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        self.llm_errors += 1
        ctx = self._inflight.pop(run_id, {})
        model_name = ctx.get("model", "")
        if model_name:
            from finquery.agent.llm_router import mark_model_unhealthy
            mark_model_unhealthy(model_name)

    def summary(self) -> dict[str, Any]:
        return {
            "model_used": self.model_used,
            "provider": self.provider,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "llm_calls": self.llm_calls,
            "llm_errors": self.llm_errors,
            "estimated_cost_usd": self.estimated_cost_usd,
        }

    def finalize(
        self,
        *,
        user_prompt: str,
        status: str,
        guardrail_pass: bool | None = None,
        cache_hit: bool = False,
        tags: list[str] | None = None,
    ) -> None:
        """Publish trace, explicit generation spans (model/usage/cost), and scores to Langfuse."""
        client = get_langfuse_client()
        if client is None:
            return

        try:
            from langfuse import propagate_attributes

            trace_ctx = {"trace_id": self.trace_id} if (self.trace_id and len(self.trace_id) == 32) else None
            with propagate_attributes(
                session_id=self.session_id,
                trace_name="finquery_turn",
                tags=tags or ["finquery"],
            ):
                root = client.start_observation(
                    trace_context=trace_ctx,
                    name="finquery_turn",
                    as_type="span",
                    input={"prompt": user_prompt},
                    output={"status": status, "summary": self.summary()},
                    level="ERROR" if status == "error" else ("WARNING" if status == "blocked" else "DEFAULT"),
                )
                for idx, g in enumerate(self.generations, 1):
                    gen = root.start_observation(
                        name=f"llm_call_{idx}",
                        as_type="generation",
                        model=g["model"],
                        input=g["prompt_preview"],
                        output=g["output_preview"],
                        usage_details={
                            "input": g["input_tokens"],
                            "output": g["output_tokens"],
                            "total": g["total_tokens"],
                        },
                        cost_details={
                            "input": g["input_cost_usd"],
                            "output": g["output_cost_usd"],
                            "total": g["cost_usd"],
                        },
                        metadata={"provider": g["provider"], "latency_ms": g["latency_ms"]},
                    )
                    gen.end()
                root.end()

                if trace_ctx:
                    if guardrail_pass is not None:
                        client.create_score(
                            trace_id=self.trace_id,
                            name="guardrail_pass",
                            value=1.0 if guardrail_pass else 0.0,
                            data_type="NUMERIC",
                        )
                    client.create_score(
                        trace_id=self.trace_id,
                        name="cache_hit",
                        value=1.0 if cache_hit else 0.0,
                        data_type="NUMERIC",
                    )
            client.flush()
        except Exception:
            # Never break user responses if telemetry fails
            pass
