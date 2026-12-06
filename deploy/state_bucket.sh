#!/usr/bin/env bash
# One-time: GCS bucket that keeps Sentinel's durable state (ArcMates, chats, incidents, counts) across redeploys.
#   PROJECT=... [REGION=asia-south1] [SERVICE=sentinel] [RUNTIME_SA=...] deploy/state_bucket.sh
# Idempotent. The app snapshots /app/var (SQLite via the online backup API) + ARCMATE_HOME into
# gs://$BUCKET/sentinel-state/latest.tar.gz every ~60 s and on SIGTERM, and restores it at boot (sentinel/statesync.py).
set -euo pipefail
PROJECT="${PROJECT:?set PROJECT}"; REGION="${REGION:-asia-south1}"; SERVICE="${SERVICE:-sentinel}"
BUCKET="${BUCKET:-${PROJECT}-sentinel-state}"
PNUM="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PNUM}-compute@developer.gserviceaccount.com}"

if gcloud storage buckets describe "gs://$BUCKET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "==> bucket gs://$BUCKET exists"
else
  echo "==> creating gs://$BUCKET ($REGION, uniform access, public access prevention)"
  gcloud storage buckets create "gs://$BUCKET" --project "$PROJECT" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention
fi
# Versioning = a few previous snapshots to roll back to; lifecycle keeps that bounded.
gcloud storage buckets update "gs://$BUCKET" --versioning
LC="$(mktemp)"; cat > "$LC" <<'JSON'
{"rule": [
  {"action": {"type": "Delete"}, "condition": {"isLive": false, "numNewerVersions": 20}},
  {"action": {"type": "Delete"}, "condition": {"isLive": false, "daysSinceNoncurrentTime": 7}}
]}
JSON
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file "$LC"; rm -f "$LC"

echo "==> granting $RUNTIME_SA roles/storage.objectAdmin on gs://$BUCKET only"
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member "serviceAccount:$RUNTIME_SA" --role roles/storage.objectAdmin >/dev/null

cat <<MSG
==> done. Point the service at it once (quick.sh's 'gcloud run deploy --image' keeps env vars afterwards):
  gcloud run services update $SERVICE --region $REGION --project $PROJECT --update-env-vars SENTINEL_STATE_BUCKET=$BUCKET
Clean demo reset (applied once per new value at the next boot):
  gcloud run services update $SERVICE --region $REGION --project $PROJECT --update-env-vars SENTINEL_STATE_RESET=\$(date +%s)
Inspect:  gcloud storage ls -l gs://$BUCKET/sentinel-state/
Roll back: gcloud storage ls -a gs://$BUCKET/sentinel-state/latest.tar.gz  # then 'gcloud storage cp <gen> gs://$BUCKET/sentinel-state/latest.tar.gz' + redeploy
MSG
