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

# Connectors (GitHub, Gmail, Google Drive): every connector value lives in Secret Manager under the same name as its
# env var. Only secrets that exist are wired, so a redeploy never drops them (--set-secrets replaces the whole set).
SECRETS="SENTINEL_LLM_API_KEY=${SECRET}:latest,QWEN_API_KEY=${SECRET}:latest"
for S in GITHUB_TOKEN GITHUB_REPOS GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET GOOGLE_REFRESH_TOKEN \
         GMAIL_CLIENT_ID GMAIL_CLIENT_SECRET GMAIL_REFRESH_TOKEN GMAIL_SEND_ALLOWLIST GMAIL_QUERY_SCOPE \
         DRIVE_CLIENT_ID DRIVE_CLIENT_SECRET DRIVE_REFRESH_TOKEN DRIVE_FOLDER_ID DRIVE_UPLOAD_FOLDER_ID; do
  if gcloud secrets describe "$S" >/dev/null 2>&1; then
    gcloud secrets add-iam-policy-binding "$S" --member "serviceAccount:${RUNTIME_SA}" \
      --role roles/secretmanager.secretAccessor --quiet >/dev/null
    SECRETS="${SECRETS},${S}=${S}:latest"
    echo "    connector secret ${S}: wired"
  fi
done

AGENT_BACKEND="${SENTINEL_AGENT_BACKEND:-arcmate}"
mkdir -p vendor
if [ "$AGENT_BACKEND" = "arcmate" ] && [ ! -x vendor/arc/arc-rc1 ]; then
  echo "==> fetching ArcMate binary into vendor/arc"
  ./scripts/fetch_arc.sh vendor/arc || { echo "WARN: ArcMate fetch failed; falling back to builtin agents"; AGENT_BACKEND=builtin; }
fi

echo "==> building ${IMAGE}"
gcloud builds submit --config deploy/cloudbuild.yaml --substitutions "_IMAGE=${IMAGE}" .

echo "==> deploying ${SERVICE}"
# Single always-on instance: state lives in the container's SQLite and the background loops
# (collector, loadgen, agents) need CPU outside requests -> --no-cpu-throttling, min=max=1.
gcloud run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --platform managed \
  --allow-unauthenticated --port 8080 --cpu 2 --memory 2Gi --no-cpu-throttling \
  --min-instances 1 --max-instances 1 --concurrency 80 --service-account "$RUNTIME_SA" --timeout 3600 \
  --execution-environment gen2 --cpu-boost \
  --set-env-vars "SENTINEL_AGENT_BACKEND=${AGENT_BACKEND},SENTINEL_EXECUTOR=${SENTINEL_EXECUTOR:-hybrid},GOOGLE_CLOUD_PROJECT=${PROJECT},SENTINEL_CLOUDRUN_REGION=${REGION},SENTINEL_CLOUDRUN_DEMO_SERVICE=${DEMO_SERVICE:-sentinel-demo-app},SENTINEL_CLOUDRUN_MIRROR=${SENTINEL_CLOUDRUN_MIRROR:-1},SENTINEL_LLM_MODEL=${SENTINEL_LLM_MODEL:-qwen3.8-flash},SENTINEL_LLM_BASE_URL=${SENTINEL_LLM_BASE_URL:-https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic}" \
  --set-secrets "${SECRETS}" --quiet

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo "==> deployed: ${URL}"
curl -fsS "${URL}/api/overview" | head -c 400 && echo
