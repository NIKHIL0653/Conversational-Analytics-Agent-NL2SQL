# FinQuery — Step-by-Step Setup Guide

This guide walks you through obtaining all required API keys and credentials, configuring `.env`, and running **FinQuery** locally with **DuckDB** (zero cloud cost) or in production mode with **Google BigQuery**.

---

## Prerequisites

- **uv** (Python package manager): Verify with `uv --version`. If not installed, run:
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
- **Google Account** (for Gemini API Studio, and optionally Google Cloud BigQuery).

---

## Step 1: Install Dependencies

```powershell
cd C:\Users\nikhil\Projects\finquery-agent
uv sync --all-extras
```

---

## Step 2: Get Your Google Gemini API Key (Required)

FinQuery uses Google Gemini (`gemini-3.1-flash-lite`, with automatic fallbacks) via `langchain-google-genai` for intent classification, SQL generation, and executive report synthesis.

1. Go to **Google AI Studio**: [https://aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey)
2. Sign in with your Google account.
3. Click **"Create API key"** (select an existing Google Cloud project or create a new one when prompted).
4. Copy the generated key (starts with `AIza...`).

### Step 2b (Optional): Free-Tier Failover with NVIDIA NIM (Nemotron)
If Gemini hits rate limits or `503` high-demand spikes, FinQuery automatically fails over to **NVIDIA NIM** free-tier Nemotron models:
1. Go to [https://build.nvidia.com/](https://build.nvidia.com/) and sign in.
2. Open any model (e.g., `nvidia/nemotron-3.5-lightning-30b-a3b`) → click **Get API Key** → **Generate Key**.
3. Paste the key (`nvapi-...`) into `NVIDIA_API_KEY=` in `.env`.

---

## Step 3: Create Your `.env` File (Local DuckDB Mode)

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Open `.env` and paste your Gemini API key (and optional failover keys):

```env
GEMINI_API_KEY=AIzaSy...your-key-here...
GEMINI_MODEL=gemini-3.1-flash-lite
GEMINI_FAST_MODEL=gemini-3.1-flash-lite
GEMINI_REASONING_MODEL=gemini-3.7-flash

NVIDIA_API_KEY=
NVIDIA_FAST_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b
NVIDIA_REASONING_MODEL=nvidia/nemotron-3.5-super-vl-120b-a12b

SCHEMA_TOP_K=3
SEMANTIC_CACHE_ENABLED=true
SEMANTIC_CACHE_TTL_SECONDS=3600

WAREHOUSE_BACKEND=duckdb
DUCKDB_PATH=./data/finquery.duckdb
```

> **That's it for Local Mode!** On first startup, FinQuery automatically creates `./data/finquery.duckdb` and seeds 5 banking tables (`branches`, `customers`, `accounts`, `transactions`, `loans`).

---

## Step 4: Run the Application

Inside `C:\Users\nikhil\Projects\finquery-agent`, run:

```powershell
uv run uvicorn finquery.api.main:app --reload --port 8000
```
- **Web UI**: [http://localhost:8000](http://localhost:8000)
- **API Docs (Swagger UI)**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health Check & Routing**: [http://localhost:8000/api/v1/health](http://localhost:8000/api/v1/health)

---

## Step 5 (Optional): Connect Google BigQuery

If you want to run FinQuery against a real **Google BigQuery** data warehouse instead of local DuckDB:

### 5.1 Create a GCP Project & Enable BigQuery API
1. Go to the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (or select an existing one) and note the **Project ID** (e.g. `my-finquery-project`).
3. In the left menu, go to **APIs & Services → Library**, search for **BigQuery API**, and click **Enable**.

### 5.2 Create a Service Account & Download JSON Key
1. Go to **IAM & Admin → Service Accounts** ([link](https://console.cloud.google.com/iam-admin/serviceaccounts)).
2. Click **+ Create Service Account**:
   - Name: `finquery-agent`
   - Click **Create and Continue**.
3. Grant the following IAM roles:
   - **BigQuery Job User** (allows running queries)
   - **BigQuery Data Editor** (allows seeding the sample tables; for strict read-only production, use **BigQuery Data Viewer** after seeding)
4. Click **Done**.
5. Click on the newly created service account → **Keys** tab → **Add Key → Create new key → JSON** → **Create**.
6. Save the downloaded `.json` file to:
   ```text
   C:\Users\nikhil\Projects\finquery-agent\credentials\bigquery-key.json
   ```
   *(Make sure `credentials/` is in `.gitignore` — never commit JSON keys to Git!)*

### 5.3 Update `.env` for BigQuery
```env
WAREHOUSE_BACKEND=bigquery
GOOGLE_APPLICATION_CREDENTIALS=./credentials/bigquery-key.json
BQ_PROJECT_ID=my-finquery-project
BQ_DATASET=finquery_banking
BQ_MAX_BYTES_BILLED=1073741824
```

### 5.4 Seed the Banking Dataset into BigQuery
Run the included seed helper once to create the `finquery_banking` dataset and upload all 5 banking tables:

```powershell
uv run python -m finquery.warehouse.seed_bigquery
```

Restart the FastAPI backend, and the UI header badge will switch to **`BIGQUERY · Connected`**.

---

## Step 6: Test the Docker Container Locally (Optional)

Start **Docker Desktop**, then build and run the container locally:

```powershell
cd C:\Users\nikhil\Projects\finquery-agent
docker build -t finquery:latest .
docker run --rm -p 8080:8080 --env-file .env -e WAREHOUSE_BACKEND=duckdb finquery:latest
```
Open **[http://localhost:8080](http://localhost:8080)** to verify the containerized app works.

---

## Step 7: Host on Google Cloud Run & Get Your Live Public Link

FinQuery includes a production [Dockerfile](./Dockerfile) and a GitHub Actions CI/CD workflow ([ci-deploy.yml](./.github/workflows/ci-deploy.yml)). On Cloud Run, the container uses **IAM Service Account identity** to access BigQuery—no JSON key file needed.

### 7.1 Install & Initialize Google Cloud CLI
1. Install the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install).
2. Authenticate and select your project:
   ```powershell
   gcloud auth login
   gcloud config set project YOUR_PROJECT_ID
   ```

### 7.2 Enable Required GCP APIs
```powershell
gcloud services enable run.googleapis.com cloudbuild.googleapis.com secretmanager.googleapis.com artifactregistry.googleapis.com bigquery.googleapis.com
```

### 7.3 Store API Keys in Secret Manager (PowerShell-safe, no trailing newline)
```powershell
[System.IO.File]::WriteAllText("$PWD\gemini.tmp", "YOUR_GEMINI_API_KEY")
gcloud secrets create GEMINI_API_KEY --data-file="$PWD\gemini.tmp"
Remove-Item "$PWD\gemini.tmp"

[System.IO.File]::WriteAllText("$PWD\nvidia.tmp", "YOUR_NVIDIA_API_KEY")
gcloud secrets create NVIDIA_API_KEY --data-file="$PWD\nvidia.tmp"
Remove-Item "$PWD\nvidia.tmp"

# Optional: Langfuse LLM Observability secrets
[System.IO.File]::WriteAllText("$PWD\lf_pub.tmp", "YOUR_LANGFUSE_PUBLIC_KEY")
gcloud secrets create LANGFUSE_PUBLIC_KEY --data-file="$PWD\lf_pub.tmp"
Remove-Item "$PWD\lf_pub.tmp"

[System.IO.File]::WriteAllText("$PWD\lf_sec.tmp", "YOUR_LANGFUSE_SECRET_KEY")
gcloud secrets create LANGFUSE_SECRET_KEY --data-file="$PWD\lf_sec.tmp"
Remove-Item "$PWD\lf_sec.tmp"
```

### 7.4 Create a Dedicated Cloud Run Service Account (Least Privilege)
```powershell
gcloud iam service-accounts create finquery-runner --display-name="FinQuery Cloud Run SA"

# Grant BigQuery read + query permissions
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/bigquery.jobUser"

gcloud projects add-iam-policy-binding YOUR_PROJECT_ID `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/bigquery.dataViewer"

# Allow Cloud Run to read your secrets
gcloud secrets add-iam-policy-binding GEMINI_API_KEY `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding NVIDIA_API_KEY `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding LANGFUSE_PUBLIC_KEY `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"

gcloud secrets add-iam-policy-binding LANGFUSE_SECRET_KEY `
  --member="serviceAccount:finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/secretmanager.secretAccessor"
```

### 7.5 Deploy to Cloud Run & Get Your Live URL
```powershell
gcloud run deploy finquery `
  --source . `
  --region us-central1 `
  --service-account="finquery-runner@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --allow-unauthenticated `
  --min-instances 0 `
  --max-instances 10 `
  --concurrency 80 `
  --memory 1Gi `
  --set-env-vars "WAREHOUSE_BACKEND=bigquery,BQ_PROJECT_ID=YOUR_PROJECT_ID,BQ_DATASET=finquery_banking,DATA_DIR=/tmp/finquery_data,LANGFUSE_BASE_URL=https://cloud.langfuse.com" `
  --set-secrets "GEMINI_API_KEY=GEMINI_API_KEY:latest,NVIDIA_API_KEY=NVIDIA_API_KEY:latest,LANGFUSE_PUBLIC_KEY=LANGFUSE_PUBLIC_KEY:latest,LANGFUSE_SECRET_KEY=LANGFUSE_SECRET_KEY:latest"
```
When deployment finishes, `gcloud` prints your live HTTPS link:
```text
Service URL: https://finquery-xxxxxxxxxx-uc.a.run.app
```
You can also retrieve the URL anytime with:
```powershell
gcloud run services describe finquery --region us-central1 --format="value(status.url)"
```
Verify `/api/v1/health` on your live URL (`https://.../api/v1/health`) shows `"warehouse_connected": true` and `"llm_configured": true`, then add the link to your resume and GitHub `README.md`!

---

## Step 8: Auto-Deploy on Every Push via GitHub Actions

[ci-deploy.yml](./.github/workflows/ci-deploy.yml) runs `pytest` + offline evals on every push to `main` and then auto-deploys to **Cloud Run** (`--min-instances 0 --max-instances 10 --concurrency 80`).

To authorize GitHub Actions to deploy to your GCP project (one-time setup):

```powershell
# 1. Create a deployer Service Account with Cloud Run + Cloud Build + IAM roles
gcloud iam service-accounts create github-deployer --display-name="GitHub Actions Deployer"

foreach ($role in @("roles/run.admin", "roles/cloudbuild.builds.editor", "roles/artifactregistry.writer", "roles/storage.admin", "roles/iam.serviceAccountUser")) {
  gcloud projects add-iam-policy-binding YOUR_PROJECT_ID `
    --member="serviceAccount:github-deployer@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
    --role="$role"
}

# 2. Create Workload Identity Pool & OIDC Provider for GitHub
gcloud iam workload-identity-pools create "github-pool" --location="global" --display-name="GitHub Pool"

gcloud iam workload-identity-pools providers create-oidc "github-provider" `
  --location="global" `
  --workload-identity-pool="github-pool" `
  --display-name="GitHub Provider" `
  --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository" `
  --attribute-condition="assertion.repository=='NIKHIL0653/Conversational-Analytics-Agent-NL2SQL'" `
  --issuer-uri="https://token.actions.githubusercontent.com"

# 3. Allow your GitHub repo to impersonate github-deployer
$PROJECT_NUM = gcloud projects describe YOUR_PROJECT_ID --format="value(projectNumber)"
gcloud iam service-accounts add-iam-policy-binding "github-deployer@YOUR_PROJECT_ID.iam.gserviceaccount.com" `
  --role="roles/iam.workloadIdentityUser" `
  --member="principalSet://iam.googleapis.com/projects/$PROJECT_NUM/locations/global/workloadIdentityPools/github-pool/attribute.repository/NIKHIL0653/Conversational-Analytics-Agent-NL2SQL"

# 4. Print the exact value to paste into GCP_WORKLOAD_IDENTITY_PROVIDER
gcloud iam workload-identity-pools providers describe "github-provider" `
  --location="global" --workload-identity-pool="github-pool" --format="value(name)"
```

Then in your GitHub repo **Settings → Secrets and variables → Actions**:
- **Variable**: `GCP_PROJECT_ID` = `YOUR_PROJECT_ID`
- **Secret**: `GCP_WORKLOAD_IDENTITY_PROVIDER` = *(output from step 4 above)*
- **Secret**: `GCP_DEPLOY_SA` = `github-deployer@YOUR_PROJECT_ID.iam.gserviceaccount.com`

---

## Step 9: Running Evals & Viewing Observability Metrics

### 9.1 Offline Evals (CI / Zero LLM Cost)
Checks 100% guardrail block rate on adversarial SQL/PII prompts and Schema RAG Recall@K:
```powershell
$env:GEMINI_API_KEY = "test-dummy-key"
uv run python -m finquery.evals.runner --mode offline
```

### 9.2 Live End-to-End Evals (LLM-as-a-Judge)
Runs the full LangGraph agent against `golden_dataset.json` and scores report grounding (1–5):
```powershell
uv run python -m finquery.evals.runner --mode live
```
Results are saved to `./data/eval_reports/latest_eval.json`.

### 9.3 Live Observability (Langfuse + Built-In Dashboard + Cloud Logging)
- **Built-In Recruiter Dashboard**: Click the **Observability** tab in the web UI (`http://localhost:8000`) to view Total Queries, Total Tokens, Avg/P95 Latency, Cache Hit Rate, Guardrail Blocks, Error Rate, Estimated Cost, and Model/Provider breakdowns without needing any login.
- **Langfuse LLM Tracing (Optional)**:
  1. Sign up for the free tier at [cloud.langfuse.com](https://cloud.langfuse.com) → **Project Settings → API Keys**.
  2. Paste `LANGFUSE_PUBLIC_KEY=pk-lf-...` and `LANGFUSE_SECRET_KEY=sk-lf-...` into `.env` (keep `LANGFUSE_HOST=https://cloud.langfuse.com` or your self-hosted URL).
  3. Restart `uvicorn` — every LangGraph turn will stream full spans, tokens, and cost into Langfuse.
- **Operational Metrics API**: `GET /api/v1/metrics` returns all aggregated KPIs in JSON.
- **Google Cloud Logging**: On Cloud Run, every turn emits structured JSON logs (`trace_id`, `status`, `model_used`, `total_tokens`, `estimated_cost_usd`, `cache_hit`, `guardrail_pass`, `latency_ms`) directly to Cloud Logging.

---

## Troubleshooting

| Issue | Fix |
|---|---|
| `GEMINI_API_KEY` validation error on startup | Ensure `.env` exists in `finquery-agent/` and `GEMINI_API_KEY` is set. |
| API unreachable on localhost | Make sure `uvicorn` is running on port `8000`. |
| BigQuery `403 Access Denied` | Verify the service account has both `roles/bigquery.jobUser` and `roles/bigquery.dataViewer`. |
| Cloud Run `503` / cold start | With `--min-instances 0`, the first request after idle takes ~3–5s to wake the container. |
