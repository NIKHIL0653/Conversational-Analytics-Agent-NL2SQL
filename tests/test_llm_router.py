"""Tests for Gemini + NVIDIA NIM + OpenRouter Model Tiering, Circuit Breaker & Failover."""
from unittest.mock import patch

import pytest

from finquery.agent.llm_router import (
    ModelTier,
    _build_candidates,
    get_routing_summary,
    get_structured_llm,
    is_model_healthy,
    mark_model_unhealthy,
    record_model_success,
    reset_circuit_breaker,
    select_sql_tier,
)
from finquery.agent.schemas import IntentAssessment, SQLPlan


class TestLLMRouter:
    def setup_method(self):
        reset_circuit_breaker()

    def test_fast_vs_reasoning_tier_models(self):
        with (
            patch("finquery.agent.llm_router.settings.gemini_api_key", "AIzaTestKey"),
            patch("finquery.agent.llm_router.settings.gemini_fast_model", "gemini-3.1-flash-lite"),
            patch("finquery.agent.llm_router.settings.gemini_reasoning_model", "gemini-3.7-flash"),
            patch("finquery.agent.llm_router.settings.nvidia_api_key", "nvapi-test"),
            patch("finquery.agent.llm_router.settings.nvidia_fast_model", "nvidia/nemotron-3.5-lightning-30b-a3b"),
            patch("finquery.agent.llm_router.settings.nvidia_reasoning_model", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
            patch("finquery.agent.llm_router.settings.openrouter_api_key", "sk-or-test"),
        ):
            fast = _build_candidates(ModelTier.FAST)
            reasoning = _build_candidates(ModelTier.REASONING)
            assert fast[0].model == "gemini-3.1-flash-lite"
            assert fast[-2].model_name == "nvidia/nemotron-3.5-lightning-30b-a3b"
            assert fast[-1].model_name == "meta-llama/llama-3.1-8b-instruct:free"
            assert reasoning[0].model == "gemini-3.7-flash"
            assert reasoning[-2].model_name == "nvidia/nemotron-3.5-super-vl-120b-a12b"
            assert reasoning[-1].model_name == "meta-llama/llama-3.3-70b-instruct:free"

    def test_multi_provider_failover_chain(self):
        with (
            patch("finquery.agent.llm_router.settings.gemini_api_key", "AIzaTestKey"),
            patch("finquery.agent.llm_router.settings.nvidia_api_key", "nvapi-test"),
            patch("finquery.agent.llm_router.settings.openrouter_api_key", "sk-or-test"),
        ):
            summary = get_routing_summary()
            assert summary["active_providers"] == ["gemini", "nvidia", "openrouter"]
            assert summary["tiers"]["fast"]["nvidia"] == "nvidia/nemotron-3.5-lightning-30b-a3b"
            assert summary["tiers"]["reasoning"]["openrouter"] == "meta-llama/llama-3.3-70b-instruct:free"
            assert get_structured_llm(SQLPlan, tier=ModelTier.REASONING) is not None
            assert get_structured_llm(IntentAssessment, tier=ModelTier.FAST) is not None

    def test_circuit_breaker_demotes_unhealthy_model(self):
        with (
            patch("finquery.agent.llm_router.settings.gemini_api_key", "AIzaTestKey"),
            patch("finquery.agent.llm_router.settings.gemini_reasoning_model", "gemini-3.7-flash"),
            patch("finquery.agent.llm_router.settings.nvidia_api_key", None),
            patch("finquery.agent.llm_router.settings.openrouter_api_key", None),
        ):
            mark_model_unhealthy("gemini-3.7-flash", cooldown_seconds=60.0)
            assert not is_model_healthy("gemini-3.7-flash")
            candidates = _build_candidates(ModelTier.REASONING)
            # Tripped model should be moved to the tail behind healthy Gemini fallbacks
            assert candidates[0].model != "gemini-3.7-flash"
            assert candidates[-1].model == "gemini-3.7-flash"

            record_model_success("gemini-3.7-flash")
            assert is_model_healthy("gemini-3.7-flash")

    def test_select_sql_tier_routing(self):
        assert select_sql_tier("How many total accounts exist?", retry_count=0) == ModelTier.FAST
        assert select_sql_tier("What is the delinquency rate by region?", retry_count=0) == ModelTier.REASONING
        assert select_sql_tier("How many total accounts exist?", retry_count=1) == ModelTier.REASONING

    def test_no_provider_raises_clear_error(self):
        with (
            patch("finquery.agent.llm_router.settings.gemini_api_key", ""),
            patch("finquery.agent.llm_router.settings.nvidia_api_key", None),
            patch("finquery.agent.llm_router.settings.openrouter_api_key", None),
        ):
            with pytest.raises(ValueError, match="No LLM provider configured"):
                _build_candidates(ModelTier.FAST)
