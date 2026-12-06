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

## ArcMate sandbox stack

The runtime image (Ubuntu 24.04) carries the ArcNave sandbox stack from the "Arcnave Sandbox Full Stack Specification"
so ArcMates can read any attachment (logs, gz/zip, PDFs incl. scans via OCR, xlsx/csv/docx/pptx, images, json) and
create downloadable files (PDF reports, xlsx, docx, pptx, charts/png):

- apt: bubblewrap, poppler-utils, tesseract-ocr(-eng), LibreOffice core/writer/calc/impress, ghostscript, imagemagick,
  ffmpeg, pandoc, jq, ripgrep, sqlite3, zip/unzip, file, build-essential, Python 3.12 (system-wide pip packages:
  pymupdf, pdfplumber, pypdf, pypdfium2, pdf2image, pytesseract, reportlab, openpyxl, xlrd, python-docx, python-pptx,
  numpy, pandas, scipy, matplotlib, pillow, pillow-heif, opencv-python-headless, bs4, lxml, requests, pyyaml,
  markdown-it-py, markdownify, pytest).
- Node 20 with global playwright, sharp, docx, pptxgenjs (`NODE_PATH=/usr/local/lib/node_modules`) and Playwright
  Chromium in `/opt/arcnave/ms-playwright` (`PLAYWRIGHT_BROWSERS_PATH`), `SAL_USE_VCLPLUGIN=svp`. No Rust.
- arc-harness mounts /usr, /usr/local and /opt read-only in every bwrap sandbox (`arcmate/harness.sentinel.yaml`
  `sandbox.ro_binds`, fail_closed), and auto-detects the Playwright and Node paths.

Check it: `deploy/verify_sandbox.sh` runs the spec's checks (BWRAP_OK, PLAYWRIGHT_OK webgl= true, PY_STACK_OK, tool
versions, docx -> PDF -> PNG -> OCR round trip) inside bwrap with ArcMate's mounts and env; the result is
`sandbox_stack` in `GET /api/arcmate/status`. End to end with a live ArcMate and model:
`python3 tests/e2e_arcmate_files.py` (attaches tests/fixtures/files/*, asks for an analysis, then a PDF report and an
xlsx summary, downloads and validates both).

## Connectors (GitHub, Gmail, Google Drive)

ArcMates can use three real connectors through `sentinelctl` (see `arcmate/skills/sentinel-oncall/SKILL.md`):

| Connector | Reads (run at once) | Writes (ALWAYS an Approve/Decline card first) |
|---|---|---|
| GitHub | issues, pull requests, a file, CI status | create an issue, comment on an issue/PR |
| Gmail | search, read a message | send an email: a draft is created first, every recipient must be in `GMAIL_SEND_ALLOWLIST` |
| Google Drive | search, read a file | upload a Markdown report |

Safety model (the live app is public, open mode):

* Credentials are read from env only, injected by Cloud Run `--set-secrets` from Secret Manager. They are never
  written to disk, logs, API responses or the UI (`sentinel/connectors/base.py:redact`).
* `GET /api/connectors` is public and shows only `Connected` (env set AND a live health check passed within the last
  2 minutes) or `Not connected – setup needed`, plus non-secret config (allowed repos, send allowlist).
* Reads and write proposals (`/api/connectors/{github|gmail|drive}/{read|propose}`, `/api/connectors/report`) are
  served only to the ArcMate agent gateway (a per-deployment secret header) or an admin token. An anonymous visitor
  cannot read the mailbox, Drive or private repos through the API.
* Every write becomes a pending connector action and an Approve/Decline card in the ArcMate's ArcNave chat. Nothing is
  sent or written until a person approves (there is no auto-approve, in any mode). The gateway never forwards
  approve/reject and the API refuses approvals carrying the agent identity. On approve, the allowlists and the kill
  switch are checked again; actions expire after 24 h (`SENTINEL_CONNECTOR_APPROVAL_TTL_S`); at most 10 proposals per
  10 minutes (`SENTINEL_CONNECTOR_WRITES_PER_10MIN`). Gmail: the draft's actual To/Cc/Bcc are re-checked right before
  sending; declining deletes the draft.
* Note: in open mode anyone with the link can press Approve, as for every other approval. What ArcMates read is shown
  in their (public) chats, so scope reads: `GMAIL_QUERY_SCOPE` (e.g. `label:sentinel`) and `DRIVE_FOLDER_ID`.

### Secret Manager names (one secret per env var, same name)

| Secret | Required | Value |
|---|---|---|
| `GITHUB_TOKEN` | GitHub | fine-grained personal access token (below) |
| `GITHUB_REPOS` | GitHub | allowed repos, comma separated: `owner/repo,owner/other` |
| `GOOGLE_CLIENT_ID` | Gmail + Drive | OAuth client ID (Desktop app) |
| `GOOGLE_CLIENT_SECRET` | Gmail + Drive | OAuth client secret |
| `GOOGLE_REFRESH_TOKEN` | Gmail + Drive | from `scripts/google_oauth_token.py` |
| `GMAIL_SEND_ALLOWLIST` | to send email | allowed recipients, comma separated; `@example.com` allows a whole domain. Empty = sending disabled |
| `DRIVE_UPLOAD_FOLDER_ID` | optional | Drive folder id for uploaded reports (default `DRIVE_FOLDER_ID`, else My Drive) |
| `DRIVE_FOLDER_ID` | optional | limit Drive search/read to this folder |
| `GMAIL_QUERY_SCOPE` | optional | Gmail query ANDed into every search; only messages found that way can be read |
| `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` / `GMAIL_REFRESH_TOKEN`, `DRIVE_CLIENT_ID` / `DRIVE_CLIENT_SECRET` / `DRIVE_REFRESH_TOKEN` | optional | per-service overrides of the shared `GOOGLE_*` values |

### 1. GitHub fine-grained PAT

1. GitHub > Settings > Developer settings > Personal access tokens > **Fine-grained tokens** > Generate new token.
2. Resource owner: the account/org of the repos. Expiration: 90 days (rotate by adding a new secret version).
3. Repository access: **Only select repositories** (exactly the repos you will put in `GITHUB_REPOS`).
4. Repository permissions: **Contents: Read-only**, **Issues: Read and write**, **Pull requests: Read and write**
   (PR comments), **Commit statuses: Read-only**, **Checks: Read-only** (CI status). Metadata: Read-only (automatic).
   Nothing else.
5. Generate and copy the token (starts with `github_pat_`).

### 2. Google OAuth client + refresh token

1. Google Cloud Console (any project, e.g. the Sentinel one) > APIs & Services > **Enable APIs**: Gmail API and
   Google Drive API (`gcloud services enable gmail.googleapis.com drive.googleapis.com`).
2. **OAuth consent screen**: User type External (or Internal for Workspace); add your account as a Test user.
   Scopes: `gmail.readonly`, `gmail.compose`, `drive.readonly`, `drive.file`. While the app is in "Testing", refresh
   tokens expire after 7 days: publish it ("In production"; unverified is fine for your own account) for a long-lived one.
3. Credentials > Create credentials > **OAuth client ID** > Application type **Desktop app**. Download the JSON.
4. On your laptop (a browser is needed; standard-library Python only):
   ```
   python3 scripts/google_oauth_token.py --client-secrets ~/Downloads/client_secret_XXXX.json > /tmp/rt
   ```
   It opens Google's consent page, receives the redirect on `http://127.0.0.1:<port>/` and prints only the refresh
   token. `--only gmail` / `--only drive` asks for fewer scopes; `--no-browser` prints the URL.

### 3. Create the secrets and wire them into Cloud Run

```
PROJECT=$(gcloud config get-value project); REGION=asia-south1; SERVICE=sentinel
SA=$(gcloud run services describe $SERVICE --region $REGION --format='value(spec.template.spec.serviceAccountName)')

new() { gcloud secrets create "$1" --replication-policy=automatic --quiet 2>/dev/null || true
        gcloud secrets versions add "$1" --data-file=- --quiet
        gcloud secrets add-iam-policy-binding "$1" --member "serviceAccount:$SA" \
          --role roles/secretmanager.secretAccessor --quiet >/dev/null; }

printf '%s' 'github_pat_...'                    | new GITHUB_TOKEN
printf '%s' 'owner/repo'                        | new GITHUB_REPOS
python3 -c "import json;print(json.load(open('client_secret.json'))['installed']['client_id'],end='')" | new GOOGLE_CLIENT_ID
python3 -c "import json;print(json.load(open('client_secret.json'))['installed']['client_secret'],end='')" | new GOOGLE_CLIENT_SECRET
tr -d '\n' < /tmp/rt                            | new GOOGLE_REFRESH_TOKEN && rm /tmp/rt
printf '%s' 'you@example.com'                   | new GMAIL_SEND_ALLOWLIST
printf '%s' '<drive folder id>'                 | new DRIVE_UPLOAD_FOLDER_ID     # optional

gcloud run services update $SERVICE --region $REGION --update-secrets \
GITHUB_TOKEN=GITHUB_TOKEN:latest,GITHUB_REPOS=GITHUB_REPOS:latest,\
GOOGLE_CLIENT_ID=GOOGLE_CLIENT_ID:latest,GOOGLE_CLIENT_SECRET=GOOGLE_CLIENT_SECRET:latest,\
GOOGLE_REFRESH_TOKEN=GOOGLE_REFRESH_TOKEN:latest,GMAIL_SEND_ALLOWLIST=GMAIL_SEND_ALLOWLIST:latest,\
DRIVE_UPLOAD_FOLDER_ID=DRIVE_UPLOAD_FOLDER_ID:latest
```

`--update-secrets` adds to the existing ones (the LLM key stays). `deploy/cloudrun.sh` wires every connector secret
that exists in Secret Manager automatically, so a later full redeploy keeps them. Check:
`curl -s $URL/api/connectors?refresh=1 | jq '.servers[] | {name,label,detail}'`; ArcNave > Connectors shows the same.
Rotate: add a new secret version and run `gcloud run services update $SERVICE --region $REGION` (new revision).
Revoke: delete the PAT on GitHub / remove the app at https://myaccount.google.com/permissions.
