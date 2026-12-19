"""
LLM Router — Model Tiering, TTL Circuit Breaker & 3-Provider Free Failover
---------------------------------------------------------------------------
Routes each LangGraph step to an appropriately sized free-tier model and
fails over automatically across Google Gemini, NVIDIA NIM, and OpenRouter:

  ModelTier.FAST (small/fast)
    - Used for: assess_intent, synthesize_report, and simple single-metric SQL
    - Primary:    Gemini     (gemini-3.1-flash-lite → gemini-3.5-flash-lite)
    - Failover 1: NVIDIA     (nvidia/nemotron-3.5-lightning-30b-a3b)
    - Failover 2: OpenRouter (meta-llama/llama-3.1-8b-instruct:free)

  ModelTier.REASONING (medium/large)
    - Used for: complex analytical SQL generation & self-correction retries
    - Primary:    Gemini     (gemini-3.7-flash → gemini-3.5-flash → gemini-3.1-flash-lite)
    - Failover 1: NVIDIA     (nvidia/nemotron-3.5-super-vl-120b-a12b)
    - Failover 2: OpenRouter (meta-llama/llama-3.3-70b-instruct:free)
"""
from __future__ import annotations

import re
import time
from enum import Enum
from typing import Any

from langchain_google_genai import ChatGoogleGenerativeAI

from finquery.config import settings

_COMPLEX_SQL_KEYWORDS = {
    "average", "avg", "between", "branch", "by", "compare", "comparison",
    "delinquency", "delinquent", "exposure", "growth", "monthly", "npl",
    "per", "quarterly", "rate", "ratio", "region", "segment", "top",
    "trend", "versus", "vs", "yearly",
}

CIRCUIT_COOLDOWN_SECONDS = 120.0
_CIRCUIT_OPEN_UNTIL: dict[str, float] = {}


class ModelTier(str, Enum):
    FAST = "fast"
    REASONING = "reasoning"


def mark_model_unhealthy(model_name: str, cooldown_seconds: float = CIRCUIT_COOLDOWN_SECONDS) -> None:
    """Demote a failing model (503/429/timeout) for `cooldown_seconds`."""
    clean = model_name.removeprefix("models/").strip()
    if clean:
        _CIRCUIT_OPEN_UNTIL[clean] = time.monotonic() + cooldown_seconds


def record_model_success(model_name: str) -> None:
    clean = model_name.removeprefix("models/").strip()
    if clean:
        _CIRCUIT_OPEN_UNTIL.pop(clean, None)


def is_model_healthy(model_name: str) -> bool:
    clean = model_name.removeprefix("models/").strip()
    until = _CIRCUIT_OPEN_UNTIL.get(clean)
    if until is None:
        return True
    if time.monotonic() >= until:
        _CIRCUIT_OPEN_UNTIL.pop(clean, None)
        return True
    return False


def reset_circuit_breaker() -> None:
    _CIRCUIT_OPEN_UNTIL.clear()


def select_sql_tier(query: str, retry_count: int = 0) -> ModelTier:
    """
    Route SQL generation to FAST for simple lookups or REASONING for
    multi-dimensional analytics and self-correction retries.
    """
    if retry_count > 0:
        return ModelTier.REASONING
    tokens = set(re.findall(r"[a-z0-9_]+", query.lower()))
    if tokens & _COMPLEX_SQL_KEYWORDS:
        return ModelTier.REASONING
    return ModelTier.FAST


def _is_valid_key(key: str | None) -> bool:
    if not key:
        return False
    cleaned = key.strip()
    return bool(cleaned) and not cleaned.startswith("your-")


def _gemini_models_for_tier(tier: ModelTier) -> list[str]:
    if tier == ModelTier.REASONING:
        raw = [settings.gemini_reasoning_model, "gemini-3.5-flash", settings.gemini_fast_model]
    else:
        raw = [settings.gemini_fast_model, "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    seen: set[str] = set()
    ordered: list[str] = []
    for m in raw:
        if m and m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered


def _build_candidates(tier: ModelTier) -> list[Any]:
    tagged: list[tuple[str, Any]] = []

    # 1. Google Gemini (Primary free tier)
    if _is_valid_key(settings.gemini_api_key):
        for model_name in _gemini_models_for_tier(tier):
            tagged.append(
                (
                    model_name,
                    ChatGoogleGenerativeAI(
                        model=model_name,
                        google_api_key=settings.gemini_api_key,
                        temperature=0,
                        max_retries=1,
                        timeout=15,
                    ),
                )
            )

    # 2. NVIDIA NIM (Free-tier Nemotron failover)
    if _is_valid_key(settings.nvidia_api_key):
        from langchain_openai import ChatOpenAI

        nvidia_model = (
            settings.nvidia_reasoning_model
            if tier == ModelTier.REASONING
            else settings.nvidia_fast_model
        )
        tagged.append(
            (
                nvidia_model,
                ChatOpenAI(
                    model=nvidia_model,
                    api_key=settings.nvidia_api_key,
                    base_url=settings.nvidia_base_url,
                    temperature=0,
                    max_retries=1,
                    timeout=15,
                ),
            )
        )

    # 3. OpenRouter (:free failover to prevent rate-limit outages)
    if _is_valid_key(settings.openrouter_api_key):
        from langchain_openai import ChatOpenAI

        or_model = (
            settings.openrouter_reasoning_model
            if tier == ModelTier.REASONING
            else settings.openrouter_fast_model
        )
        tagged.append(
            (
                or_model,
                ChatOpenAI(
                    model=or_model,
                    api_key=settings.openrouter_api_key,
                    base_url=settings.openrouter_base_url,
                    temperature=0,
                    max_retries=1,
                    timeout=15,
                ),
            )
        )

    if not tagged:
        raise ValueError(
            "No LLM provider configured. Set GEMINI_API_KEY, NVIDIA_API_KEY, or OPENROUTER_API_KEY in .env."
        )

    # Put healthy models first; keep circuit-tripped models at the tail as last resort
    healthy = [llm for name, llm in tagged if is_model_healthy(name)]
    unhealthy = [llm for name, llm in tagged if not is_model_healthy(name)]
    return healthy + unhealthy


def get_structured_llm(schema: type, tier: ModelTier = ModelTier.FAST) -> Any:
    """
    Build a structured-output runnable for `tier` with automatic
    multi-model & cross-provider failover.
    """
    candidates = _build_candidates(tier)
    structured = [llm.with_structured_output(schema) for llm in candidates]
    if len(structured) == 1:
        return structured[0]
    return structured[0].with_fallbacks(structured[1:])


def get_routing_summary() -> dict[str, Any]:
    """Return active free-tier providers & model tiers (safe for /health)."""
    providers: list[str] = []
    if _is_valid_key(settings.gemini_api_key):
        providers.append("gemini")
    if _is_valid_key(settings.nvidia_api_key):
        providers.append("nvidia")
    if _is_valid_key(settings.openrouter_api_key):
        providers.append("openrouter")

    langfuse_enabled = (
        bool(settings.langfuse_public_key and settings.langfuse_secret_key)
        and _is_valid_key(settings.langfuse_public_key)
        and _is_valid_key(settings.langfuse_secret_key)
    )

    return {
        "active_providers": providers,
        "langfuse_enabled": langfuse_enabled,
        "tiers": {
            "fast": {
                "gemini": settings.gemini_fast_model,
                "nvidia": settings.nvidia_fast_model,
                "openrouter": settings.openrouter_fast_model,
            },
            "reasoning": {
                "gemini": settings.gemini_reasoning_model,
                "nvidia": settings.nvidia_reasoning_model,
                "openrouter": settings.openrouter_reasoning_model,
            },
        },
    }
