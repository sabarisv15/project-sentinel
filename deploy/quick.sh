#!/usr/bin/env bash
# Fast redeploy: code + arc-harness bundle only, on top of the image Cloud Run is serving now.
#   PROJECT=... REGION=asia-south1 deploy/quick.sh [tag]
set -euo pipefail
PROJECT="${PROJECT:?set PROJECT}"; REGION="${REGION:-asia-south1}"; SERVICE="${SERVICE:-sentinel}"
TAG="${1:-$(git rev-parse --short HEAD)-quick}"
REPO="$REGION-docker.pkg.dev/$PROJECT/sentinel/sentinel"
BASE="$(gcloud run services describe "$SERVICE" --region "$REGION" --project "$PROJECT" --format='value(spec.template.spec.containers[0].image)')"
echo "base image: $BASE"
rm -rf vendor/arc && ./scripts/fetch_arc.sh vendor/arc
gcloud builds submit --project "$PROJECT" --config deploy/cloudbuild.quick.yaml \
  --substitutions "_IMAGE=$REPO:$TAG,_BASE=$BASE" .
gcloud run deploy "$SERVICE" --region "$REGION" --project "$PROJECT" --image "$REPO:$TAG" --quiet
