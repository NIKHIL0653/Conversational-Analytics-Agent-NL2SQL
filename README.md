# Conversational Analytics NL2SQL Agent

An enterprise-grade **Conversational Analytics (NL2SQL) Agent** that lets non-technical business users ask questions in plain English against a cloud data warehouse (**Google BigQuery**). When a question is ambiguous, the agent pauses to ask clarifying questions; when it is clear, it generates validated read-only SQL, executes it with hard cost and safety guardrails, and returns a grounded executive summary with KPI metrics and tabular results.

Designed as a production-style system rather than a demo: **multi-provider LLM failover**, **circuit breaking**, **Schema RAG**, **semantic caching**, **AST-level SQL security**, **asynchronous LLM observability**, **automated LLM-as-a-Judge evaluations**, and **keyless OIDC CI/CD to Google Cloud Run**.

---

## Verified Engineering Metrics

| Metric | Verified Result | How It Was Achieved |
| :--- | :--- | :--- |
| **LLM Calls per Standard Query** | **3 → 1 (67% reduction)** | Single-call intent + SQL planning + deterministic fast reporting (`≤ 20 rows, ≤ 6 cols`) |
| **Greeting / Repeat-Query LLM Calls** | **0 LLM calls** | Regex conversational fast-path + semantic query cache (`Jaccard ≥ 0.88`) |
| **Prompt Token Reduction** | **28.7% avg reduction** | Deterministic **Schema RAG** with 1-hop foreign-key join bridge expansion (`100%` recall) |
| **Adversarial SQL / PII Block Rate** | **100% (6/6 blocked)** | Deterministic **`sqlglot` AST validation** (read-only, table allowlist, PII aggregation, `LIMIT 500`) |
| **Live Eval Accuracy & Grounding** | **100% / 5.0 out of 5** | `14/14` live CI cases passed (`intent_accuracy=1.0`, `sql_execution_accuracy=1.0`, `0` regressions) |
| **Telemetry Latency Overhead** | **0 ms added** | **Langfuse v5** traces, token usage, and USD costs flushed via FastAPI `BackgroundTasks` |
| **Warehouse Cost Guardrail** | **1 GB max scan / query** | BigQuery `maximum_bytes_billed` cap + dry-run estimation + query caching |
| **Automated Test Suite** | **77 passed** | Unit, API, guardrail, router, Schema RAG, cache, and observability tests + `ruff` lint |

---

## End-to-End Architecture (Horizontal View)

```mermaid
flowchart LR
    U["User (Browser UI)"] --> API["Layer 1: FastAPI & Dark-Mode UI"]
    API --> FP{"Greeting Fast-Path"}
    FP -->|"Match (0 LLM)"| U
    FP -->|"Miss"| CACHE["Layer 2: Semantic Cache"]
    CACHE -->|"Hit (0 LLM)"| U
    CACHE -->|"Miss"| AGENT["Layer 3: LangGraph Agent"]

    AGENT --> RAG["Layer 5: Semantic Layer & Schema RAG"]
    RAG --> ROUTER["Layer 4: LLM Router (Tiered + Circuit Breaker)"]
    ROUTER --> PROVIDERS["Gemini -> NVIDIA NIM -> OpenRouter"]
    PROVIDERS --> AGENT

    AGENT -->|"Ambiguous"| HITL["HITL Clarifying Questions"]
    HITL --> U

    AGENT -->|"Clear SQL"| GUARD["Layer 6: AST SQL Guardrails (sqlglot)"]
    GUARD -->|"Fail (Max 2 Retries)"| AGENT
    GUARD -->|"Pass"| WH["Layer 7: Google BigQuery"]
    WH -->|"Result Rows"| AGENT
    AGENT --> U

    API -.->|"BackgroundTasks"| OBS["Layer 8: Langfuse v5 + Cloud Logging + Audit DB"]
    CI["Layer 9 & 10: GitHub Actions (Tests + Evals + OIDC)"] -.->|"Auto-Deploy"| API
```

---

## End-to-End Data Flow

1. **Request Intake (`POST /api/v1/chat`)**: The single-page web UI sends `{ session_id, message }` to FastAPI. FastAPI generates a correlation `trace_id` and attaches an `LLMObserver` callback.
2. **Zero-LLM Greeting Fast-Path**: Pure greetings, help requests, or courtesies return immediately via regex matching — **0 LLM calls, sub-millisecond latency**.
3. **Semantic Cache Check**: Normalized text and token-Jaccard similarity (`≥ 0.88`, TTL-bounded) check for repeated executive questions. Cache hits return the stored report and SQL immediately without calling the LLM or warehouse.
4. **Schema RAG Pruning**: Before calling any LLM, the retriever scores catalog tables and KPI templates against the user query, selects the top-k tables, and expands 1-hop foreign-key join bridges so selected tables remain joinable.
5. **Single-Call Planning (`node_plan_or_clarify`)**: A single structured LLM call (`QueryDecision` Pydantic schema) decides whether the query is `clear`, `ambiguous`, or `out_of_scope` — and generates the SQL plan immediately when clear.
   - **Ambiguous** → pauses for **Human-in-the-Loop (HITL)** clarification with clickable quick-reply chips (multi-turn context persisted via `MemorySaver`).
   - **Out-of-scope** → returns polite guidance without touching the warehouse.
6. **AST Security & Cost Guardrails**: Every generated SQL statement is parsed into an Abstract Syntax Tree via `sqlglot`. Violations (DDL/DML, non-allowlisted tables, bare PII columns) route back into a bounded **cyclic self-correction loop (max 2 retries)** using the stronger `REASONING` model tier.
7. **Guarded BigQuery Execution**: Validated SQL runs through a decoupled `WarehouseAdapter` enforcing `maximum_bytes_billed` (1 GB), `use_query_cache=True`, and keyless IAM/ADC authentication.
8. **Report Synthesis**: Small/medium results (`≤ 20 rows, ≤ 6 cols`) build a **deterministic Executive Report (0 extra LLM calls)**. Larger result sets send only `rows[:10]` to the `FAST` tier for narrative synthesis.
9. **Async Observability & Audit**: The HTTP response returns to the user immediately. Structured JSON logs go to **GCP Cloud Logging**, turn records persist to SQLite for the built-in **Observability tab**, and **Langfuse v5** receives explicit generation spans (`model`, `usage_details`, `cost_details`) and quality scores in `BackgroundTasks`.

---

## Layer-Wise Architecture Breakdown

### Layer 1 — Presentation & API Layer
```mermaid
flowchart LR
    UI["Single-Page Dark-Mode UI (index.html)"] -->|"Chat Tab"| CHAT["POST /api/v1/chat"]
    UI -->|"Observability Tab"| MET["GET /api/v1/metrics & /audit"]
    CHAT --> FAST["FastAPI + BackgroundTasks"]
```
- **What it does:** Serves a zero-build, high-contrast dark-mode web UI directly from FastAPI with a built-in **Chat | Observability** tab switcher, KPI cards, numeric tables, SQL viewer, and CSV/Markdown export.
- **Distinguishing factors:** No heavyweight frontend framework or extra server to deploy; resource warmup via FastAPI `_lifespan`; non-blocking telemetry via `BackgroundTasks`.

### Layer 2 — Semantic Cache Layer
```mermaid
flowchart LR
    Q["User Query"] --> N["Normalize & Strip Stopwords"]
    N --> E{"Exact Match?"}
    E -->|"Yes"| HIT["Return Cached Report"]
    E -->|"No"| J{"Jaccard >= 0.88?"}
    J -->|"Yes"| HIT
    J -->|"No"| MISS["Proceed to Agent"]
```
- **What it does:** Stores completed SQL + report responses with TTL expiration and backend isolation.
- **Distinguishing factors:** Catches slightly rephrased executive questions without embedding-model latency or extra cloud cost; lazily prunes expired entries on lookup.

### Layer 3 — Agent Orchestration Layer (`LangGraph`)
```mermaid
flowchart LR
    START(["User Message"]) --> P["plan_or_clarify"]
    P -->|"conversational"| E1(["END"])
    P -->|"ambiguous"| C["ask_clarification (HITL)"]
    P -->|"out_of_scope"| O["out_of_scope"]
    P -->|"clear"| V["validate_sql"]
    V -->|"fail (retry < 2)"| R["increment_retry"]
    R --> P
    V -->|"pass"| X["execute_sql"]
    X -->|"error (retry < 2)"| R
    X -->|"ok"| S["synthesize_report"]
    S --> E2(["END"])
```
- **What it does:** Models the analytics workflow as an explicit `TypedDict` `StateGraph` with conditional routing, multi-turn `MemorySaver` checkpointing, and bounded retries.
- **Distinguishing factors:** Merged intent + SQL into **1 structured call** (`QueryDecision`), deterministic fast-report shortcut, and zero-LLM regex fast-path for greetings.

### Layer 4 — LLM Router & Multi-Provider Failover
```mermaid
flowchart LR
    T["select_sql_tier()"] -->|"Simple / Fast Tasks"| F["FAST Tier"]
    T -->|"Complex Analytics / Retries"| R["REASONING Tier"]
    F --> CB["120s TTL Circuit Breaker"]
    R --> CB
    CB --> P1["Google Gemini"]
    P1 -->|"429 / 503 / Timeout (15s)"| P2["NVIDIA NIM (Nemotron 3.5)"]
    P2 -->|"Error"| P3["OpenRouter (:free)"]
```
- **What it does:** Dynamically routes tasks to right-sized models and transparently fails over across three independent providers using LangChain `.with_fallbacks()`.
- **Distinguishing factors:** Eliminates single-provider rate-limit outages; healthy models stay prioritized while failing models cool down for 120 seconds instead of causing repeated timeouts.

### Layer 5 — Semantic Layer & Schema RAG
```mermaid
flowchart LR
    Q["User Question"] --> TOK["Tokenize & Stem"]
    CAT["YAML Semantic Catalog (Tables, PII, KPIs)"] --> SCR["Weighted Table & KPI Scoring"]
    TOK --> SCR
    SCR --> TOP["Top-K Tables"]
    TOP --> FK["1-Hop FK Join Bridge Expansion"]
    FK --> CTX["Pruned Prompt Schema Context"]
```
- **What it does:** Grounds every prompt in validated table descriptions, column types, PII flags, and canonical KPI SQL templates — retrieving only relevant schema slices per query.
- **Distinguishing factors:** Prevents broken SQL joins after pruning via deterministic **foreign-key bridge expansion** (`branches` + `loans` automatically pulls in the linking table). Cut average prompt tokens by **28.7%** at **100% recall**.

### Layer 6 — SQL Safety & Governance Guardrails (`sqlglot`)
```mermaid
flowchart LR
    SQL["LLM-Generated SQL"] --> AST["sqlglot AST Parser"]
    AST --> R1["Rule 1: Read-Only (SELECT / WITH)"]
    R1 --> R2["Rule 2: Table Allowlist (CTEs Excluded)"]
    R2 --> R3["Rule 3: PII Only Inside Aggregates"]
    R3 --> R4["Rule 4: Inject or Cap LIMIT 500"]
    R4 --> OUT["Safe SQL / Rejection Errors"]
```
- **What it does:** Deterministically validates every SQL query against its parsed syntax tree before execution — never relying on fragile regex filters or prompt instructions alone.
- **Distinguishing factors:** Blocks prompt injection, DDL/DML, multi-statement payloads, unknown system tables, and unaggregated PII columns with **100% effectiveness** in CI evals.

### Layer 7 — Data Warehouse Abstraction (`BigQuery`)
```mermaid
flowchart LR
    A["LangGraph Agent"] --> F["get_warehouse() Singleton Factory"]
    F --> I["WarehouseAdapter ABC"]
    I --> BQ["BigQueryAdapter (IAM/ADC, 1 GB Cap, Dry-Run, Cache)"]
```
- **What it does:** Decouples agent logic from warehouse infrastructure using the **Adapter + Factory** pattern.
- **Distinguishing factors:** Enforces `maximum_bytes_billed` (`1 GB`), supports `dry_run()` cost estimation (`~$5/TB`), uses `use_query_cache=True`, and authenticates keylessly on Cloud Run via Application Default Credentials.

### Layer 8 — Observability & Audit Layer
```mermaid
flowchart LR
    TURN["Agent Turn"] --> OBS["LLMObserver Callback"]
    OBS -->|"Circuit Feedback"| RTR["LLM Router Health"]
    OBS -->|"BackgroundTasks (0 ms)"| LF["Langfuse v5 (Spans, Tokens, Cost, Scores)"]
    TURN --> LOG["Cloud Logging JSON (trace_id)"]
    TURN --> DB["SQLite Audit Store -> UI Observability Tab"]
```
- **What it does:** Captures operational and LLM-specific KPIs (tokens, USD cost, latency, error rate, guardrail block rate, cache hit rate, model/provider breakdowns) correlated by a single `trace_id`.
- **Distinguishing factors:** Uses explicit Langfuse v5 `start_observation(as_type="generation")` spans for exact token/cost attribution (instead of lossy generic callbacks) and degrades gracefully if telemetry keys are unset.

### Layer 9 — Evaluations & Quality Gate Layer
```mermaid
flowchart LR
    DS["20-Case Golden Dataset"] --> OFF["Offline Gate (<1s, 0 LLM Cost): Guardrails + Schema RAG"]
    DS --> LIVE["Live Gate: End-to-End Agent + LLM-as-a-Judge"]
    LIVE --> REG{"Pass >= 85% & P95 Budget & No Regression?"}
    REG -->|"Yes"| PASS["Scorecard Artifact + Langfuse Eval Sync"]
    REG -->|"No"| FAIL["Block Release (Exit Code 1)"]
```
- **What it does:** Replaces manual spot-checking with a dual-mode automated evaluation runner measuring safety, Schema RAG recall, intent accuracy, SQL execution accuracy, narrative grounding (`1–5`), P95 latency, and regressions against a saved baseline.
- **Distinguishing factors:** Attaches `LLMObserver` during live CI evals so production circuit-breaker behavior is tested end-to-end.

### Layer 10 — Cloud Deployment & Keyless CI/CD
```mermaid
flowchart LR
    PUSH["git push (main / prod)"] --> T["Stage 1: Ruff Lint + Pytest (77 tests)"]
    T --> EV["Stage 2: Offline + Live Evals Gate"]
    EV --> DEP["Stage 3: OIDC Auth -> Cloud Run Deploy"]
    DEP --> SMOKE["Post-Deploy /api/v1/health Smoke Check"]
```
- **What it does:** Packages the app as a slim, non-root Python 3.12 container (`uv` frozen lockfile) and deploys automatically to **Google Cloud Run** (`0 → 10` instances, `80` concurrent requests/instance, `1 CPU / 1 GiB RAM`).
- **Distinguishing factors:** **Zero static cloud keys** in GitHub via **Workload Identity Federation (OIDC)**; runtime secrets mounted directly from **GCP Secret Manager**; automated post-deploy health verification confirms BigQuery IAM and table readiness.

---

## Tech Stack

| Layer | Technologies |
| :--- | :--- |
| **API & UI** | FastAPI, Uvicorn, single-page HTML/CSS/JS (dark mode), `BackgroundTasks` |
| **Agent Orchestration** | LangGraph (`StateGraph`, `MemorySaver`), LangChain Core, Pydantic v2 |
| **LLM Providers** | Google Gemini, NVIDIA NIM (Nemotron 3.5), OpenRouter (`:free`) |
| **Semantic & Caching** | YAML Semantic Catalog, Deterministic Schema RAG, SQLite Semantic Cache (Jaccard) |
| **Security & Governance** | `sqlglot` AST parser, Table Allowlist, PII Aggregation Guardrail, `LIMIT 500` |
| **Cloud Data Warehouse** | Google BigQuery (`maximum_bytes_billed`, dry-run, query cache, IAM/ADC) |
| **Observability** | Langfuse v5, GCP Cloud Logging (structured JSON), SQLite Audit Store |
| **Evaluation & Testing** | Custom Evals Runner (`LLM-as-a-Judge`), `pytest`, `ruff` |
| **Deployment & CI/CD** | Docker (`python:3.12-slim` + `uv`), Google Cloud Run, Secret Manager, GitHub Actions (OIDC) |

---

## Repository Structure

```text
.
├── .github/workflows/ci-deploy.yml   # 3-stage CI/CD (test -> evals -> OIDC Cloud Run deploy)
├── Dockerfile                        # Non-root Python 3.12 + uv production container
├── cloudbuild.yaml                   # Alternative GCP-native Cloud Build pipeline
├── pyproject.toml                    # Dependencies, ruff & pytest configuration
├── uv.lock                           # Frozen reproducible lockfile
├── src/finquery/
│   ├── config.py                     # 12-Factor pydantic-settings configuration
│   ├── api/main.py                   # FastAPI routes, warmup, BackgroundTasks
│   ├── frontend/index.html           # Dark-mode single-page UI (Chat + Observability tabs)
│   ├── cache/semantic_cache.py       # Normalized + Jaccard semantic query cache
│   ├── agent/
│   │   ├── graph.py                  # LangGraph StateGraph + fast-path + self-correction
│   │   ├── llm_router.py             # Model tiering, 3-provider failover, 120s circuit breaker
│   │   ├── prompts.py                # Centralized prompt builders with Schema RAG context
│   │   ├── schemas.py                # Pydantic v2 structured output schemas
│   │   └── state.py                  # TypedDict AgentState with add_messages reducer
│   ├── semantic_layer/
│   │   ├── catalog.yaml              # Allowed tables, column specs, PII flags, KPI SQL templates
│   │   ├── loader.py                 # Cached YAML -> Pydantic catalog loader
│   │   └── retriever.py              # Schema RAG scorer + 1-hop FK join bridge expansion
│   ├── guardrails/sql_validator.py   # sqlglot AST validator (4 security/cost rules)
│   ├── warehouse/
│   │   ├── base.py                   # WarehouseAdapter ABC & result dataclasses
│   │   ├── factory.py                # Singleton backend factory
│   │   ├── bigquery_adapter.py       # Production BigQuery adapter (1 GB cap, dry-run, ADC)
│   │   └── seed_bigquery.py          # Dataset & sample schema loader
│   ├── observability/
│   │   ├── llm_observer.py           # Langfuse v5 callback (spans, tokens, cost, scores)
│   │   └── store.py                  # SQLite audit/metrics store + Cloud Logging JSON
│   └── evals/
│       ├── golden_dataset.json       # 20-case golden evaluation dataset
│       └── runner.py                 # Offline & live LLM-as-a-Judge eval gate
└── tests/                            # Unit, API, guardrail, router, RAG & cache test suites
```
