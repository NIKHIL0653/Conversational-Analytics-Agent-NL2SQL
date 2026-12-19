"""
Central configuration for FinQuery.
Loaded once at startup from .env (or environment variables).
"""
from enum import Enum
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class WarehouseBackend(str, Enum):
    DUCKDB = "duckdb"
    BIGQUERY = "bigquery"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- LLM & Model Tiering (Free-Tier Multi-Provider Failover) ---
    gemini_api_key: str = Field("", description="Google Gemini API key (free tier)")
    gemini_model: str = Field("gemini-3.1-flash-lite", description="Default/fast Gemini model")
    gemini_fast_model: str = Field("gemini-3.1-flash-lite", description="Fast tier for intent & report")
    gemini_reasoning_model: str = Field("gemini-3.7-flash", description="Reasoning tier for SQL gen")

    # Optional free-tier failover provider: NVIDIA NIM (Nemotron)
    nvidia_api_key: str | None = Field(None, description="NVIDIA NIM API key (free tier failover)")
    nvidia_base_url: str = Field("https://integrate.api.nvidia.com/v1")
    nvidia_fast_model: str = Field("nvidia/nemotron-3.5-lightning-30b-a3b")
    nvidia_reasoning_model: str = Field("nvidia/nemotron-3.5-super-vl-120b-a12b")

    # Optional free-tier failover provider: OpenRouter (:free models)
    openrouter_api_key: str | None = Field(None, description="OpenRouter API key (:free failover)")
    openrouter_base_url: str = Field("https://openrouter.ai/api/v1")
    openrouter_fast_model: str = Field("meta-llama/llama-3.1-8b-instruct:free")
    openrouter_reasoning_model: str = Field("meta-llama/llama-3.3-70b-instruct:free")

    # --- Schema RAG & Semantic Caching ---
    schema_top_k: int = Field(3, description="Top-k tables retrieved per query")
    semantic_cache_enabled: bool = Field(True)
    semantic_cache_ttl_seconds: int = Field(3600)
    semantic_cache_threshold: float = Field(0.88)
    redis_url: str | None = Field(None, description="Optional Redis URL; defaults to SQLite")

    # --- Langfuse LLM Observability (optional) ---
    langfuse_public_key: str | None = Field(None)
    langfuse_secret_key: str | None = Field(None)
    langfuse_host: str = Field("https://cloud.langfuse.com")
    langfuse_base_url: str | None = Field(None)

    @property
    def effective_langfuse_url(self) -> str:
        return (self.langfuse_base_url or self.langfuse_host or "https://cloud.langfuse.com").strip()

    # --- Storage & Warehouse ---
    data_dir: Path = Field(Path("./data"), description="Writable dir for SQLite state/cache (/tmp on Cloud Run)")
    warehouse_backend: WarehouseBackend = Field(WarehouseBackend.DUCKDB)
    duckdb_path: Path = Field(Path("./data/finquery.duckdb"))

    # --- BigQuery (optional) ---
    google_application_credentials: str | None = Field(None)
    bq_project_id: str | None = Field(None)
    bq_dataset: str = Field("finquery_banking")
    bq_max_bytes_billed: int = Field(1_073_741_824)  # 1 GB

    # --- API ---
    api_base_url: str = Field("http://localhost:8000")
    api_max_retries: int = Field(2, description="Max SQL self-correction retries")


# Singleton — import settings from here everywhere
settings = Settings()
