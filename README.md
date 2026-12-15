# FinQuery — Enterprise Conversational Analytics Agent

**FinQuery** is a production-grade conversational analytics platform built for financial banking. It enables non-technical business users—branch managers, risk officers, and executives—to query **Google BigQuery** in plain English. FinQuery detects ambiguous questions and resolves them via **Human-in-the-Loop (HITL)** clarification, prunes large schemas with **Schema RAG**, routes tasks across **tiered free-tier LLMs (Google Gemini + NVIDIA NIM Nemotron 3.5)**, enforces **AST-level SQL & PII guardrails**, and returns structured **Executive Reports** with full **Observability** and **Automated Evals**—deployed on **Google Cloud Run** with automatic scaling.

---

## End-to-End Architecture

```mermaid
flowchart TB
    U["Business User<br/>(Dark-Mode Web UI)"] -->|"HTTPS / JSON"| CR["Google Cloud Run (Auto-Scaling 0..10)<br/>FastAPI Backend + Single-Page UI"]

    CR -->|"1. Cache Lookup"| CACHE["Semantic Cache<br/>(Normalized + Jaccard Similarity)"]
    CACHE -->|"Cache Hit (0 LLM Cost)"| CR
    CACHE -->|"Cache Miss"| LG["LangGraph StateGraph<br/>(Stateful Orchestrator)"]

    LG -->|"2. Schema Pruning"| RAG["Schema RAG Retriever<br/>(Top-K Tables + 1-Hop FK Bridges)"]
    RAG -->|"Catalog & KPIs"| SEM["Semantic Layer<br/>(catalog.yaml)"]

    LG -->|"3. Model Tiering & Failover"| ROUTER["LLM Router<br/>Fast Tier vs Reasoning Tier"]
    ROUTER -->|"Primary"| GEM["Google Gemini<br/>(3.1-flash-lite / 3.7-flash)"]
    ROUTER -->|"Failover"| NV["NVIDIA NIM Nemotron 3.5<br/>(lightning-30b / super-120b)"]

    LG -->|"4. AST Validation"| GUARD["SQL Guardrails<br/>(sqlglot: Read-Only, Allowlist, PII, Limit)"]
    GUARD -->|"5. Dry-Run + Execute"| BQ["Google BigQuery<br/>(IAM ADC + 1 GB Cost Cap)"]

    CR -->|"6. Telemetry & Audit"| OBS["Observability Layer<br/>(Cloud Logging JSON + /api/v1/metrics + SQLite Audit)"]
    CI["CI / Eval Runner"] -->|"Offline & LLM-as-a-Judge"| EVAL["Evals Layer<br/>(16-Case Banking Golden Dataset)"]
```

---

## Data & Query Flow

```mermaid
sequenceDiagram
    participant User as Business User
    participant API as FastAPI + Cloud Run
    participant Cache as Semantic Cache
    participant Graph as LangGraph Agent
    participant Router as LLM Router (Gemini / NVIDIA)
    participant Guard as sqlglot Guardrails
    participant BQ as Google BigQuery

    User->>API: "How are our loans doing?"
    API->>Cache: Lookup normalized + Jaccard similarity
    Cache-->>API: Cache Miss
    API->>Graph: Invoke StateGraph (session_id, trace_id)
    Graph->>Router: assess_intent (FAST tier + Schema RAG)
    Router-->>Graph: status="ambiguous" + clarifying questions
    Graph-->>API: Return questions + quick-reply chips (HITL)
    API-->>User: Render Clarification Card

    User->>API: "Delinquency rate by loan type"
    API->>Graph: Resume session
    Graph->>Router: assess_intent → status="clear"
    Graph->>Router: generate_sql (REASONING tier + Schema RAG)
    Router-->>Graph: Structured SQLPlan
    Graph->>Guard: Validate AST (SELECT-only, allowlist, PII, LIMIT)
    Guard-->>Graph: Safe SQL
    Graph->>BQ: Execute with maximum_bytes_billed cap
    BQ-->>Graph: Rows + execution_time_ms
    Graph->>Router: synthesize_report (FAST tier, bounded rows[:10])
    Router-->>Graph: Structured ExecutiveReport
    API->>Cache: Store completed report (TTL)
    API->>API: Emit Cloud Logging JSON + SQLite Audit Log
    API-->>User: Executive Report (Headline, KPIs, Table, SQL, Exports)
```

### Step-by-Step Request Lifecycle
1. **Ingress & Trace Correlation**: FastAPI receives `POST /api/v1/chat`, extracts `X-Cloud-Trace-Context` (or generates a UUID `trace_id`), and persists the user turn to the session store.
2. **Semantic Cache Check**: Before invoking any LLM, the normalized query and stopword-filtered tokens are checked against the cache (`>= 0.88` Jaccard similarity, isolated per warehouse backend and bounded by TTL). Repeated executive questions return immediately at zero LLM cost.
3. **Intent & Ambiguity Assessment**: `assess_intent` uses the **Fast** model tier with Schema RAG context to classify the request as `clear`, `ambiguous`, or `out_of_scope`. Ambiguous queries pause the graph and return targeted clarifying questions and quick-reply chips.
4. **Schema RAG & SQL Generation**: `generate_sql` retrieves only the top-`k` relevant tables (plus 1-hop foreign-key join bridges) and matching KPI definitions from `catalog.yaml`. `select_sql_tier()` routes simple lookups to the **Fast** tier and complex multi-dimensional queries or retries to the **Reasoning** tier.
5. **AST Guardrails & Self-Correction**: `validate_sql` parses the SQL into an AST via `sqlglot`, enforcing read-only `SELECT`/`WITH`, table allowlisting, PII protection, and `LIMIT 500`. If validation or BigQuery execution fails, the graph routes back to `generate_sql` with the exact error (up to 2 bounded retries).
6. **Report Synthesis & Telemetry**: `synthesize_report` summarizes the bounded result rows into a structured `ExecutiveReport` (headline, narrative, KPIs, follow-up suggestions), stores it in the Semantic Cache, writes an audit record, and emits a structured JSON log to **Google Cloud Logging**.

---

## Product Capabilities & Technical Features

- **Conversational Fast-Path & Ambiguity Resolution (HITL)**: Pure greetings, help requests, and courtesies (*"hi"*, *"what can you do?"*, *"thanks"*) are answered deterministically with **0 LLM calls** and clickable starter queries. For genuine banking queries that are vague, it asks 1–3 crisp clarifying questions with quick-reply chips.
- **Zero-Cost Multi-Provider Resilience**: Automatic failover from **Google Gemini** to **NVIDIA NIM Nemotron 3.5** if rate limits or transient `503` spikes occur.
- **Cost & Latency Optimization**:
  - **Model Tiering**: Small/fast models handle intent classification, summarization, and simple lookups; larger reasoning models are reserved for complex SQL and error self-correction.
  - **Schema RAG**: Prunes irrelevant tables and metrics per query so prompts stay compact even as the warehouse scales to 100+ tables.
  - **Semantic Caching**: Eliminates redundant LLM calls on repeated or near-duplicate executive questions.
- **Enterprise Data Governance**: AST-level SQL validation blocks DDL/DML (`DROP`, `DELETE`, `UPDATE`), restricts queries to curated catalog tables, blocks raw PII (`full_name`, `email`) outside aggregations, and caps BigQuery scan costs (`maximum_bytes_billed`).
- **Executive-Ready UI**: Pure black-and-white dark-mode web interface with persistent chat history, instant optimistic message rendering, KPI cards, scrollable data tables, CSV/Markdown export, and SQL/audit inspection.

---

## Architecture Layers Explained

### 1. Presentation & API Layer (`src/finquery/frontend/`, `src/finquery/api/main.py`)
- **Single-Page Web UI** (`index.html`): Zero-build HTML/CSS/JS interface served directly by FastAPI at `/`. Supports persistent multi-session chat history, mobile-responsive sidebar drawer, optimistic query rendering, clickable clarification/follow-up chips, and one-click CSV/Markdown downloads.
- **REST API** (`main.py`): Exposes `/api/v1/chat`, `/api/v1/health`, `/api/v1/schema`, `/api/v1/sessions`, `/api/v1/audit`, `/api/v1/cache/stats`, and `/api/v1/metrics` with typed Pydantic v2 request/response contracts and OpenAPI docs at `/docs`.

### 2. Semantic Cache Layer (`src/finquery/cache/semantic_cache.py`)
- Normalizes incoming queries (lowercasing, punctuation stripping, stopword filtering) and checks both exact normalized keys and **token-Jaccard similarity** (`>= 0.88`) before calling the agent.
- Enforces configurable TTL (`SEMANTIC_CACHE_TTL_SECONDS`) and records hit counts for operational observability.

### 3. Agent Orchestration Layer (`src/finquery/agent/graph.py`, `state.py`, `schemas.py`)
- Built on **LangGraph `StateGraph`** with explicit state (`AgentState` TypedDict) and `MemorySaver` checkpointing.
- Uses **Pydantic v2** `with_structured_output()` across all three LLM stages (`IntentAssessment`, `SQLPlan`, `ExecutiveReport`) to guarantee schema-valid JSON responses without brittle string parsing.
- Implements a bounded cyclic self-correction edge (`max_retries=2`) from `validate_sql` and `execute_sql` back to `generate_sql`.

### 4. LLM Router & Model Tiering Layer (`src/finquery/agent/llm_router.py`)
- **Right-Sizing per Node**:
  - `ModelTier.FAST`: `gemini-3.1-flash-lite` (fallback: `gemini-3.5-flash-lite` → NVIDIA `nvidia/nemotron-3.5-lightning-30b-a3b`) for `assess_intent`, `synthesize_report`, and simple SQL lookups.
  - `ModelTier.REASONING`: `gemini-3.7-flash` (fallback: `gemini-3.5-flash` → NVIDIA `nvidia/nemotron-3.5-super-vl-120b-a12b`) for complex analytical SQL and self-correction retries.
- `select_sql_tier()` inspects query complexity keywords and retry count to select the optimal tier dynamically.

### 5. Semantic Layer & Schema RAG (`src/finquery/semantic_layer/catalog.yaml`, `loader.py`, `retriever.py`)
- **`catalog.yaml`**: Single source of truth for the banking domain (`branches`, `customers`, `accounts`, `transactions`, `loans`), column types, PII flags, foreign-key relationships, and canonical KPI formulas (*Delinquency Rate*, *Non-Performing Loan Rate*, *Loan Portfolio Exposure*, *Net Transaction Volume*, *Average Credit Score*, *Account Activation Rate*).
- **Schema RAG (`retriever.py`)**: Scores tables and KPIs against the user query, selects the top-`k` tables (`SCHEMA_TOP_K=3`), and expands 1-hop FK join bridges (e.g., automatically including `customers` when joining `branches` and `loans`).

### 6. SQL Safety & Governance Guardrails (`src/finquery/guardrails/sql_validator.py`)
- Uses **`sqlglot`** to parse generated SQL into an Abstract Syntax Tree (AST) before warehouse execution:
  1. **Read-Only Enforcement**: Rejects multi-statement queries and any non-`SELECT`/`WITH` node (`DROP`, `DELETE`, `UPDATE`, `INSERT`, `ALTER`, `CREATE`, `TRUNCATE`, `CALL`).
  2. **Table Allowlisting**: Ensures all referenced tables (excluding CTE aliases) exist in `catalog.yaml`.
  3. **PII Protection**: Blocks raw selection of `pii: true` columns (`full_name`, `email`) unless wrapped in an aggregate function (`COUNT`, etc.).
  4. **Row-Limit Cap**: Injects `LIMIT 500` when omitted and caps larger limits at `500`.

### 7. Data Warehouse Layer (`src/finquery/warehouse/bigquery_adapter.py`, `base.py`, `factory.py`)
- **`BigQueryAdapter`**: Connects to **Google BigQuery** using IAM Service Account Application Default Credentials (ADC) on Cloud Run (or a service account key locally).
- Enforces `maximum_bytes_billed` (1 GB default) cost guardrails, supports `dry_run=True` byte/cost estimation, and enables query caching.

### 8. Observability & Audit Layer (`src/finquery/observability/store.py`)
- **Cloud Logging Telemetry**: `emit_turn_log()` writes structured JSON to `stdout` with `severity`, `trace_id` (`logging.googleapis.com/trace`), `session_id`, `status`, `cache_hit`, `guardrail_pass`, `row_count`, and `latency_ms`.
- **Operational Metrics (`GET /api/v1/metrics`)**: Aggregates `total_queries`, `by_status`, `cache_hit_rate`, `guardrail_block_rate`, `avg_latency_ms`, and `p95_latency_ms`.
- **Audit & Session History**: Persists every turn and generated SQL in SQLite (`DATA_DIR/finquery_audit.db`) for compliance and session restoration.

### 9. Evals Layer (`src/finquery/evals/golden_dataset.json`, `runner.py`)
- **Golden Dataset**: 16 curated banking evaluation cases spanning `clear_sql`, `ambiguous`, `out_of_scope`, and `adversarial_guardrail`.
- **Offline Evals (`--mode offline`)**: Deterministic CI gate verifying 100% guardrail block rate on adversarial SQL/PII prompts and Schema RAG Recall@K at zero LLM cost.
- **Live Evals (`--mode live`)**: Runs the full LangGraph pipeline and scores report faithfulness/grounding (1–5) using an **LLM-as-a-Judge** (`EvalJudgment` structured output), saving reports to `eval_reports/latest_eval.json`.

### 10. Cloud Deployment & CI/CD Layer (`Dockerfile`, `cloudbuild.yaml`, `.github/workflows/ci-deploy.yml`)
- **Containerization**: Multi-stage `python:3.12-slim` + `uv` `Dockerfile` running as a non-root user with writable `DATA_DIR=/tmp/finquery_data` on port `8080`.
- **Auto-Scaling on Google Cloud Run**: Configured via `cloudbuild.yaml` (`min-instances=0`, `max-instances=10`, `concurrency=80`, `1Gi` memory), with API keys injected from **GCP Secret Manager** and BigQuery access via least-privilege IAM Service Account.

---

## Project Structure

```text
finquery-agent/
├── Dockerfile                        # Non-root production container for Cloud Run
├── cloudbuild.yaml                   # Artifact Registry + Cloud Run auto-scaling deploy
├── .env.example                      # Environment variable template
├── pyproject.toml                    # Dependencies managed via uv
├── SETUP_GUIDE.md                    # Step-by-step credentials, BigQuery & GCP deploy guide
├── README.md
├── src/finquery/
│   ├── config.py                     # Typed Pydantic Settings
│   ├── agent/
│   │   ├── graph.py                  # Compiled LangGraph StateGraph
│   │   ├── llm_router.py             # Model Tiering & Gemini + NVIDIA NIM failover
│   │   ├── prompts.py                # Grounded prompt templates
│   │   ├── schemas.py                # Pydantic v2 structured output models
│   │   └── state.py                  # LangGraph AgentState TypedDict
│   ├── api/
│   │   └── main.py                   # FastAPI REST API + static UI serving
│   ├── cache/
│   │   └── semantic_cache.py         # Normalized + Jaccard semantic query cache
│   ├── evals/
│   │   ├── golden_dataset.json       # 16-case banking evaluation dataset
│   │   └── runner.py                 # Offline deterministic & Live LLM-as-a-Judge runner
│   ├── frontend/
│   │   └── index.html                # Responsive dark-mode single-page web UI
│   ├── guardrails/
│   │   └── sql_validator.py          # sqlglot AST read-only, allowlist, PII & limit checks
│   ├── observability/
│   │   └── store.py                  # Cloud Logging JSON telemetry, metrics & audit store
│   ├── semantic_layer/
│   │   ├── catalog.yaml              # Banking schema, PII flags & KPI glossary
│   │   ├── loader.py                 # Catalog loader
│   │   └── retriever.py              # Schema RAG table & metric pruner
│   └── warehouse/
│       ├── base.py                   # WarehouseAdapter ABC
│       ├── bigquery_adapter.py       # Production BigQuery adapter (dry-run + cost cap)
│       ├── seed_bigquery.py          # CLI to seed banking dataset into BigQuery
│       └── factory.py                # Warehouse backend factory
└── tests/
    ├── test_api.py
    ├── test_evals_and_observability.py
    ├── test_guardrails.py
    ├── test_llm_router.py
    ├── test_schema_rag.py
    ├── test_semantic_cache.py
    └── test_semantic_layer.py
```

---

## Quickstart & Evals

See **[SETUP_GUIDE.md](./SETUP_GUIDE.md)** for complete instructions on obtaining API keys, seeding BigQuery, and deploying to Google Cloud Run.

```powershell
# 1. Install dependencies
uv sync --all-extras

# 2. Configure .env (copy from .env.example and add GEMINI_API_KEY, NVIDIA_API_KEY, BQ_PROJECT_ID)
Copy-Item .env.example .env

# 3. Run the application (API + Web UI at http://localhost:8000)
uv run uvicorn finquery.api.main:app --reload --port 8000

# 4. Run tests & offline evals
$env:GEMINI_API_KEY = "test-dummy-key"
uv run pytest -v
uv run python -m finquery.evals.runner --mode offline

# 5. Run live end-to-end evals (LLM-as-a-Judge)
uv run python -m finquery.evals.runner --mode live
```
