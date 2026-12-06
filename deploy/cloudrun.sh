#!/usr/bin/env bash
# Deploy Sentinel (all-in-one container) to Cloud Run in asia-south1.
#   PROJECT=my-gcp-project [SENTINEL_LLM_API_KEY=sk-...] ./deploy/cloudrun.sh
# Builds deploy/Dockerfile with Cloud Build, pushes to Artifact Registry, stores the LLM key in
# Secret Manager (secret SENTINEL_LLM_API_KEY) and deploys service "sentinel".
set -euo pipefail
PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-asia-south1}"
SERVICE="${SERVICE:-sentinel}"
REPO="${REPO:-sentinel}"
TAG="${TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%s)}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/sentinel:${TAG}"
SECRET="SENTINEL_LLM_API_KEY"
cd "$(dirname "$0")/.."
[ -n "$PROJECT" ] || { echo "set PROJECT"; exit 1; }
gcloud config set project "$PROJECT" >/dev/null

echo "==> enabling APIs"
gcloud services enable run.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com \
  secretmanager.googleapis.com --quiet

echo "==> artifact registry ${REPO}"
gcloud artifacts repositories describe "$REPO" --location "$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$REPO" --repository-format=docker --location "$REGION" --quiet

echo "==> secret ${SECRET}"
if ! gcloud secrets describe "$SECRET" >/dev/null 2>&1; then
  gcloud secrets create "$SECRET" --replication-policy=automatic --quiet
fi
if [ -n "${SENTINEL_LLM_API_KEY:-}" ]; then
  printf '%s' "$SENTINEL_LLM_API_KEY" | gcloud secrets versions add "$SECRET" --data-file=- --quiet
fi
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"
gcloud secrets add-iam-policy-binding "$SECRET" --member "serviceAccount:${RUNTIME_SA}" \
  --role roles/secretmanager.secretAccessor --quiet >/dev/null

# Connectors (GitHub, Gmail, Google Drive) are connected from the ArcNave Connectors page ("Sign in with ...").
# The app writes each credential to Secret Manager itself (same name as its env var) and reads them back at startup,
# so they are NOT mounted with --set-secrets here (a mounted ":latest" would pin the deploy-time value, break
# Disconnect, and fail the revision once Disconnect disables that version). The runtime SA needs to create,
# version, disable and read those secrets. Least privilege: the secrets are pre-created here (no versions) and the
# runtime SA gets version manager + accessor on each one only (no project-wide Secret Manager role).
SECRETS="SENTINEL_LLM_API_KEY=${SECRET}:latest,QWEN_API_KEY=${SECRET}:latest"
for S in GITHUB_TOKEN GITHUB_REPOS GITHUB_ACCOUNT GITHUB_OAUTH_CLIENT_ID GITHUB_OAUTH_CLIENT_SECRET \
         GOOGLE_REFRESH_TOKEN GOOGLE_REFRESH_CLIENT GOOGLE_ACCOUNT_EMAIL GOOGLE_OAUTH_WEB_CLIENT_ID \
         GOOGLE_OAUTH_WEB_CLIENT_SECRET GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET GMAIL_SEND_ALLOWLIST GMAIL_QUERY_SCOPE \
         DRIVE_FOLDER_ID DRIVE_UPLOAD_FOLDER_ID; do
  gcloud secrets describe "$S" >/dev/null 2>&1 || \
    gcloud secrets create "$S" --replication-policy automatic --labels sentinel=connector --quiet >/dev/null
  for ROLE in roles/secretmanager.secretVersionManager roles/secretmanager.secretAccessor; do
    gcloud secrets add-iam-policy-binding "$S" --member "serviceAccount:${RUNTIME_SA}" --role "$ROLE" \
      --quiet >/dev/null
  done
done
echo "    connector secrets ready (runtime SA: version manager + accessor on each)"

AGENT_BACKEND="${SENTINEL_AGENT_BACKEND:-arcmate}"
mkdir -p vendor
if [ "$AGENT_BACKEND" = "arcmate" ] && [ ! -x vendor/arc/arc-rc1 ]; then
  echo "==> fetching ArcMate binary into vendor/arc"
  ./scripts/fetch_arc.sh vendor/arc || { echo "WARN: ArcMate fetch failed; falling back to builtin agents"; AGENT_BACKEND=builtin; }
fi

echo "==> building ${IMAGE}"
gcloud builds submit --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" .

echo "==> deploying ${SERVICE}"
# Single always-on instance (state snapshots to gs://$PROJECT-sentinel-state, see deploy/state_bucket.sh); SQLite and the background loops
# (collector, loadgen, agents) need CPU outside requests -> --no-cpu-throttling, min=max=1.
gcloud run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --platform managed \
  --allow-unauthenticated --port 8080 --cpu 2 --memory 2Gi --no-cpu-throttling \
  --min-instances 1 --max-instances 1 --concurrency 80 --service-account "$RUNTIME_SA" --timeout 3600 \
  --execution-environment gen2 --cpu-boost \
  --set-env-vars "SENTINEL_AGENT_BACKEND=${AGENT_BACKEND},SENTINEL_EXECUTOR=${SENTINEL_EXECUTOR:-hybrid},GOOGLE_CLOUD_PROJECT=${PROJECT},SENTINEL_CLOUDRUN_REGION=${REGION},SENTINEL_CLOUDRUN_DEMO_SERVICE=${DEMO_SERVICE:-sentinel-demo-app},SENTINEL_CLOUDRUN_MIRROR=${SENTINEL_CLOUDRUN_MIRROR:-1},SENTINEL_LLM_MODEL=${SENTINEL_LLM_MODEL:-qwen3.8-flash},SENTINEL_LLM_BASE_URL=${SENTINEL_LLM_BASE_URL:-https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic},SENTINEL_STATE_BUCKET=${SENTINEL_STATE_BUCKET:-${PROJECT}-sentinel-state}" \
  --set-secrets "${SECRETS}" --quiet

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo "==> deployed: ${URL}"
curl -fsS "${URL}/api/overview" | head -c 400 && echo
