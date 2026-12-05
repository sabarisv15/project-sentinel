#!/usr/bin/env bash
# Deploy the tiny Cloud Run target "sentinel-demo-app" that Sentinel heals with REAL Cloud Run
# operations (HybridExecutor / CloudRunExecutor): restart = new revision, scale = max instances,
# rollback = 100% traffic to the previous revision.
# It reuses the Sentinel image and runs just the `inventory` demo service (no dependencies).
# Deploys two revisions (1.0.0 then 1.0.1) so there is a previous revision to roll back to, and grants the
# Sentinel runtime service account permission to manage it.
#   PROJECT=... [IMAGE=...] ./deploy/demoapp.sh
set -euo pipefail
PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-asia-south1}"
NAME="${NAME:-sentinel-demo-app}"
IMAGE="${IMAGE:-${REGION}-docker.pkg.dev/${PROJECT}/sentinel/sentinel:latest}"
[ -n "$PROJECT" ] || { echo "set PROJECT"; exit 1; }
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"

for V in 1.0.0 1.0.1; do
  echo "==> deploying ${NAME} revision APP_VERSION=${V}"
  gcloud run deploy "$NAME" --project "$PROJECT" --region "$REGION" --image "$IMAGE" \
    --command python --args="-m,services.run,inventory" \
    --set-env-vars "SENTINEL_SVC_HOST=0.0.0.0,SENTINEL_PORT_INVENTORY=8080,SENTINEL_VAR=/tmp/var,APP_VERSION=${V}" \
    --port 8080 --cpu 1 --memory 512Mi --min-instances 0 --max-instances 2 \
    --allow-unauthenticated --service-account "$RUNTIME_SA" --quiet
done

echo "==> granting ${RUNTIME_SA} run.developer on ${NAME} + actAs on itself"
gcloud run services add-iam-policy-binding "$NAME" --project "$PROJECT" --region "$REGION" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/run.developer --quiet >/dev/null
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME_SA" --project "$PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/iam.serviceAccountUser --quiet >/dev/null

URL="$(gcloud run services describe "$NAME" --project "$PROJECT" --region "$REGION" --format='value(status.url)')"
echo "==> ${NAME}: ${URL}"
curl -fsS "${URL}/health" && echo
gcloud run revisions list --service "$NAME" --project "$PROJECT" --region "$REGION" --format='table(name,active)'
echo "Sentinel uses it with SENTINEL_EXECUTOR=hybrid (service id 'demo-app'); SENTINEL_CLOUDRUN_MIRROR=1 mirrors local heals."
