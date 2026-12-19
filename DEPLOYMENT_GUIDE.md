# End-to-End Fresh GCP Deployment & CI/CD Guide

Pre-configured for:
- **GCP Account**: `nikjohns653@gmail.com`
- **GCP Project ID**: `project-f7dbacd9-8e41-418c-8f2`
- **Cloud Run Service**: `conversational-analytics-nl2sql` (`us-central1`)
- **GitHub Repo**: `NIKHIL0653/Conversational-Analytics-Agent-NL2SQL`

---

## Step 1: Authenticate `gcloud` & Select Project

```powershell
# Confirm active account is nikjohns653@gmail.com (run `gcloud auth login` if not)
gcloud auth list
gcloud config set account nikjohns653@gmail.com
gcloud config set project project-f7dbacd9-8e41-418c-8f2
```

---

## Step 2: Enable Required GCP APIs

```powershell
gcloud services enable `
  run.googleapis.com `
  cloudbuild.googleapis.com `
  secretmanager.googleapis.com `
  artifactregistry.googleapis.com `
  bigquery.googleapis.com `
  iamcredentials.googleapis.com `
  sts.googleapis.com
```

---

## Step 3: Create the Cloud Run Service Account & Grant IAM Roles

```powershell
$PROJECT_ID = "project-f7dbacd9-8e41-418c-8f2"
gcloud iam service-accounts create finquery-runner --display-name="FinQuery Cloud Run SA"
$SA = "finquery-runner@$PROJECT_ID.iam.gserviceaccount.com"

foreach ($role in @(
  "roles/bigquery.jobUser",
  "roles/bigquery.dataViewer",
  "roles/run.admin",
  "roles/cloudbuild.builds.editor",
  "roles/iam.serviceAccountUser",
  "roles/artifactregistry.writer",
  "roles/storage.admin"
)) {
  gcloud projects add-iam-policy-binding $PROJECT_ID --member="serviceAccount:$SA" --role=$role
}
```

---

## Step 4: Store API Keys in GCP Secret Manager

Replace the 3 placeholders below with your actual keys, then run in PowerShell (writes without trailing newlines):

```powershell
$PROJECT_ID = "project-f7dbacd9-8e41-418c-8f2"
$SA = "finquery-runner@$PROJECT_ID.iam.gserviceaccount.com"

$GEMINI_KEY     = "PASTE_YOUR_GEMINI_API_KEY"
$NVIDIA_KEY     = "PASTE_YOUR_NVIDIA_API_KEY"
$OPENROUTER_KEY = "PASTE_YOUR_OPENROUTER_API_KEY"

$secrets = @{
  "GEMINI_API_KEY"     = $GEMINI_KEY
  "NVIDIA_API_KEY"     = $NVIDIA_KEY
  "OPENROUTER_API_KEY" = $OPENROUTER_KEY
}

foreach ($name in $secrets.Keys) {
  $tmp = "$PWD\$name.tmp"
  [System.IO.File]::WriteAllText($tmp, $secrets[$name])
  gcloud secrets create $name --data-file=$tmp --project=$PROJECT_ID
  Remove-Item $tmp
  gcloud secrets add-iam-policy-binding $name `
    --project=$PROJECT_ID `
    --member="serviceAccount:$SA" `
    --role="roles/secretmanager.secretAccessor"
}
```

---

## Step 5: Seed the Banking Dataset into BigQuery (`finquery_banking`)

If `project-f7dbacd9-8e41-418c-8f2` does not have the `finquery_banking` dataset yet:

```powershell
cd C:\Users\nikhil\Projects\finquery-agent

# Authenticate ADC for your local seed script
gcloud auth application-default login

# Ensure .env has BQ_PROJECT_ID=project-f7dbacd9-8e41-418c-8f2 and BQ_DATASET=finquery_banking
uv run python -m finquery.warehouse.seed_bigquery
```

---

## Step 6: Set Up Keyless GitHub Actions OIDC (Workload Identity Federation)

```powershell
$PROJECT_ID = "project-f7dbacd9-8e41-418c-8f2"
$REPO = "NIKHIL0653/Conversational-Analytics-Agent-NL2SQL"
$SA = "finquery-runner@$PROJECT_ID.iam.gserviceaccount.com"
$PROJECT_NUMBER = gcloud projects describe $PROJECT_ID --format="value(projectNumber)"

gcloud iam workload-identity-pools create "github-pool" `
  --project=$PROJECT_ID --location="global" --display-name="GitHub Actions Pool"

gcloud iam workload-identity-pools providers create-oidc "github-provider" `
  --project=$PROJECT_ID --location="global" --workload-identity-pool="github-pool" `
  --display-name="GitHub Provider" `
  --issuer-uri="https://token.actions.githubusercontent.com" `
  --attribute-mapping="google.subject=assertion.sub,attribute.actor=assertion.actor,attribute.repository=assertion.repository" `
  --attribute-condition="assertion.repository=='$REPO'"

gcloud iam service-accounts add-iam-policy-binding $SA `
  --project=$PROJECT_ID `
  --role="roles/iam.workloadIdentityUser" `
  --member="principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github-pool/attribute.repository/$REPO"

Write-Host "`n=== COPY INTO GITHUB ACTIONS ==="
Write-Host "Variable GCP_PROJECT_ID = $PROJECT_ID"
Write-Host "Secret   GCP_DEPLOY_SA  = $SA"
Write-Host "Secret   GCP_WORKLOAD_IDENTITY_PROVIDER ="
gcloud iam workload-identity-pools providers describe "github-provider" `
  --project=$PROJECT_ID --location="global" --workload-identity-pool="github-pool" `
  --format="value(name)"
```

---

## Step 7: Add Variables & Secrets in GitHub

Open **GitHub → `NIKHIL0653/Conversational-Analytics-Agent-NL2SQL` → Settings → Secrets and variables → Actions**:

1. **Variables tab → New repository variable**:
   - `GCP_PROJECT_ID` = `project-f7dbacd9-8e41-418c-8f2`
2. **Secrets tab → New repository secret**:
   - `GCP_WORKLOAD_IDENTITY_PROVIDER` = *(output from Step 6)*
   - `GCP_DEPLOY_SA` = `finquery-runner@project-f7dbacd9-8e41-418c-8f2.iam.gserviceaccount.com`
   - *(Optional for live LLM-as-a-Judge evals in CI)*: `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`

---

## Step 8: Push to `main` to Trigger CI/CD & Auto-Deploy

```powershell
cd C:\Users\nikhil\Projects\finquery-agent
git add .
git commit -m "Configure CI/CD, Evals, and Cloud Run deployment for conversational-analytics-nl2sql"
git push -u origin main
```

Watch the **Actions** tab on GitHub:
1. **Stage 1 (`test`)**: `ruff check` + full `pytest` suite
2. **Stage 2 (`evals`)**: Offline guardrail & Schema RAG gate (plus live LLM-as-a-Judge if `GEMINI_API_KEY` is in GitHub secrets)
3. **Stage 3 (`deploy`)**: Deploys `conversational-analytics-nl2sql` to Cloud Run and verifies `/api/v1/health` returns `"warehouse_connected": true`

Retrieve your live public URL anytime:
```powershell
gcloud run services describe conversational-analytics-nl2sql --region us-central1 --format="value(status.url)"
```
