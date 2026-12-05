# Deploying Sentinel

## Local (no Docker)
```
uv venv -p python3.12 .venv && uv pip install -p .venv -r requirements.txt   # or: make venv
make dev          # supervisor: 5 services, chaos :8100, loadgen, collector, api :8000, control :8090
make demo FAULT=db_pool_exhaustion   # inject + watch self-heal
make test
```
Wrap only the LLM-calling process when an auth proxy is needed: `make dev LLM_WRAP="<wrapper> --"`.

## Cloud Run (all-in-one container)
```
PROJECT=my-project SENTINEL_LLM_API_KEY=... ./deploy/cloudrun.sh
```
* `deploy/Dockerfile` (build from repo root with `-f deploy/Dockerfile`): stage 1 builds the dashboard,
  stage 2 is python:3.12-slim running `python -m sentinel.supervisor`. The API + dashboard listen on `$PORT` (8080).
* Cloud Build -> Artifact Registry (`asia-south1-docker.pkg.dev/$PROJECT/sentinel/sentinel:<sha>`), region asia-south1.
* LLM key lives in Secret Manager (`SENTINEL_LLM_API_KEY`), injected with `--set-secrets`; never baked into the image.
* `--min-instances 1 --max-instances 1 --no-cpu-throttling`: the demo system's state (SQLite, demo services) lives in the
  single container and the collector / agent loops need CPU between requests. Cost: ~1 always-on 2 vCPU / 2 GiB instance.
* `deploy/service.yaml` is the declarative equivalent (`gcloud run services replace`).

## Executors
`SENTINEL_EXECUTOR=local` (default; supervisor control API) or `cloudrun` (Cloud Run Admin API v2 via google-auth,
for when each microservice is its own Cloud Run service named `sentinel-<svc>`):
restart = new revision via bumped template annotation, scale = min/max instance count,
rollback = 100% traffic to previous ready revision, isolate = ingress internal-only.

### Real Cloud Run actions: `sentinel-demo-app`
`./deploy/demoapp.sh` deploys a tiny Cloud Run service (the `inventory` demo service from the same image, two
revisions) and grants the Sentinel runtime SA `roles/run.developer` on it. With `SENTINEL_EXECUTOR=hybrid`
(default in `cloudrun.sh`) the in-container demo services are healed locally, the logical service id `demo-app`
is handled by `CloudRunExecutor` (restart = new revision, scale = maxInstanceCount, rollback = traffic to the
previous revision), and with `SENTINEL_CLOUDRUN_MIRROR=1` every successful local restart/scale/rollback is also
mirrored onto `sentinel-demo-app` so a judge can see the real revision/traffic change in the Cloud Console.
