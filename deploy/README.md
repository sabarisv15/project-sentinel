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

## Durable state across redeploys

Cloud Run's disk is wiped on every deploy, so the supervisor (PID 1) snapshots the state to GCS
(`sentinel/statesync.py`): `/app/var` (SQLite copied with the online backup API, never a raw file copy) plus
`ARCMATE_HOME` (teammates, sessions, workspaces, schedules). Runtime dirs (`run/`, `logs/`, `db/`, `deploy/`),
`-wal/-shm`, sockets and `node_modules` are skipped.

- One-time: `PROJECT=... ./deploy/state_bucket.sh` creates `gs://$PROJECT-sentinel-state` (asia-south1, uniform
  access, versioned, runtime SA gets objectAdmin on that bucket only), then set `SENTINEL_STATE_BUCKET` on the service.
- Boot: restore `sentinel-state/latest.tar.gz` before any service starts. During a deploy the new instance asks the
  old one for a hand-off (`handoff.json`), waits <=25 s for its final snapshot, then takes the lease (`lease.json`);
  the old instance is fenced and never uploads again, so it can't overwrite newer state.
- Running: snapshot every 60 s (`SENTINEL_STATE_INTERVAL_S`), uploaded only when the content hash changed.
  SQLite databases are always included whatever their size (the harness's `arcmate.sqlite` holds every ArcMate and
  chat); other files over `SENTINEL_STATE_MAX_FILE_MB` (50) are skipped and listed in `GET /api/admin/state`.
- Each snapshot also exports every ArcMate, its session and its messages through the live harness API
  (`var/arcmate_export.json`). On restore, before the harness starts, anything in that export that the restored
  `arcmate.sqlite` lacks is added back (deleted ArcMates stay deleted). This guards against a disk file that is staler
  than the harness serving it (belt-and-braces; rev 00042's New Helper was a UI delete, not this).
  `scripts/rebuild_arcmate.py` rebuilds a deleted ArcMate offline from a snapshot (sync record + trajectory). A mismatch is logged as `[statesync] WARNING: the live
  harness serves teammates missing from ...`, with the `arcmate serve` pids and any deleted or replaced
  `arcmate.sqlite*` fds; `GET /api/admin/state` shows `arcmate_export`, `arcmate_reconcile` and `arcmate_procs`.
  Turn it off with `SENTINEL_STATE_ARCMATE_EXPORT=0`.
- SIGTERM (10 s grace): final snapshot first (<=6 s), then all processes are stopped in parallel.
- If the restore fails (bucket unreadable), uploads stay disabled so an empty disk never overwrites the bucket.
- Reset for a clean demo: `--update-env-vars SENTINEL_STATE_RESET=<new value>` (applied once per value), or
  `POST /api/admin/state/reset` with body `{"confirm":"RESET"}` and the admin token (`X-Sentinel-Token`).
  `GET /api/admin/state` shows status; `POST /api/admin/state/snapshot` forces a snapshot. These need the real
  `SENTINEL_ADMIN_TOKEN` even in open mode.
- gcsfuse alternative: mount the bucket as a Cloud Run volume (e.g. `/mnt/state`) and set `SENTINEL_STATE_DIR=/mnt/state`
  instead of the bucket var. Only tarballs go there; SQLite stays on local disk (never run it live on gcsfuse).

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
| Gmail | search, read a message, unread mail; a mail watch (`sentinelctl gmail watch start --every N` posts a Confirm & create card; once a person confirms, Sentinel checks every N min (min 1, default 5) and each new mail becomes a card in that ArcMate's chat, no model call; `GET /api/connectors/gmail/watch?teammate=` is the dashboard poll: cadence, last/next check, new since start, last N mails, pending proposals; `SENTINEL_MAIL_WATCH=0` turns it off) | send an email: a draft is created first, every recipient must be in `GMAIL_SEND_ALLOWLIST`; reply in-thread to the sender of a mailbox message (draft first) |
| Google Drive | search, read a file | upload a Markdown report |

`sentinelctl connector ok gmail|github|drive` is the one connection check (exit 0 connected, 1 not, 3 could not
check; `say` and `account` are what the ArcMate repeats verbatim). ArcMate's own catalog status for these CLI
connectors is only re-probed every 10 minutes, so the prompt tells the mate to trust this command instead.

Safety model (the live app is public, open mode):

* Credentials come from Secret Manager (written by the in-app Sign in, or by you) or the service env. They are never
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

### Connect from the ArcNave page (recommended)

ArcNave > Connectors has **Sign in with GitHub** and **Sign in with Google** (Google connects Gmail and Drive
together). After GitHub sign-in you tick the repositories ArcMates may use. The app checks the credential, stores it in
Secret Manager (one secret per name, a new version each time, older versions disabled), hot-loads it (no redeploy) and
reads it back at startup, so a redeploy keeps the connection. **Disconnect** disables the secret versions, clears
memory and revokes the grant. The connect dialog shows the open-mode warning. Connecting never skips approvals:
every send, comment, issue and upload is still an Approve/Decline card.

One-time setup (an admin, once per deployment):

1. **GitHub OAuth app**: GitHub > Settings > Developer settings > OAuth Apps > New. Homepage
   `https://sentinel-529734450503.asia-south1.run.app`, callback
   `https://sentinel-529734450503.asia-south1.run.app/api/connectors/github/callback`. Scope asked at sign-in: `repo`
   (or `public_repo` when every repo already in `GITHUB_REPOS` is public).
2. **Google OAuth web client**: Google Cloud > APIs & Services > Credentials > Create OAuth client ID > **Web
   application**, authorized redirect URI
   `https://sentinel-529734450503.asia-south1.run.app/api/connectors/google/callback`. Enable the Gmail and Drive APIs
   and configure the consent screen as in step 2 below (same 4 scopes; publish it for long-lived refresh tokens).
3. Store the client ids/secrets (the app reads them from env or Secret Manager; no redeploy needed after a restart):
   ```
   printf '%s' '<github client id>'     | gcloud secrets versions add GITHUB_OAUTH_CLIENT_ID --data-file=-
   printf '%s' '<github client secret>' | gcloud secrets versions add GITHUB_OAUTH_CLIENT_SECRET --data-file=-
   printf '%s' '<google client id>'     | gcloud secrets versions add GOOGLE_OAUTH_WEB_CLIENT_ID --data-file=-
   printf '%s' '<google client secret>' | gcloud secrets versions add GOOGLE_OAUTH_WEB_CLIENT_SECRET --data-file=-
   gcloud run services update sentinel --region asia-south1   # new revision: reloads them at startup
   ```
   (`deploy/cloudrun.sh` pre-creates every connector secret; otherwise `gcloud secrets create NAME
   --replication-policy automatic` first.)
4. **IAM** for the runtime service account (`529734450503-compute@developer.gserviceaccount.com`): on each connector
   secret `roles/secretmanager.secretVersionManager` (add / disable versions) + `roles/secretmanager.secretAccessor`
   (read back). `deploy/cloudrun.sh` grants exactly that. If the secrets are not pre-created the SA would also need
   `secretmanager.secrets.create` (`roles/secretmanager.admin` on the project), which we avoid.

`deploy/cloudrun.sh` no longer mounts connector secrets with `--set-secrets`: a mounted `:latest` would pin the
deploy-time value (Disconnect could not remove it) and a disabled latest version would fail the revision. Values set
in the service env still win and show as "set by the deploy" (the UI cannot disconnect those).

Admin fallback without OAuth: `POST /api/connectors/github/connect {"token": "github_pat_...", "repos": [...]}`
(classic tokens with broad scopes are refused). Connect endpoints refuse ArcMate identities, are rate limited (per IP
and global) and write one `[connectors.audit]` log line per event (names and accounts only, never values).

API used by the page: `GET /api/connectors` (per item: `state` connected | not_connected | error | needs_repos,
`connect.start_url`, `oauth_ready`, `oauth_missing`, `redirect_uri`, `account`, `source`, `can_disconnect`,
`warning`); `GET /api/connectors/{github|google}/start[?connector=gmail|drive][&return=/path][&format=json]` (302 to the
provider, or 503 JSON `{error, redirect_uri}` until the OAuth client exists); the callback redirects to `return` with
`?connected=github|google` or `?error=...`; `GET|POST /api/connectors/github/repos`; `POST /api/connectors/{name}/disconnect`.

### Secret Manager names (one secret per env var, same name)

| Secret | Required | Value |
|---|---|---|
| `GITHUB_TOKEN` | GitHub | fine-grained personal access token (below) |
| `GITHUB_REPOS` | GitHub | allowed repos, comma separated: `owner/repo,owner/other` |
| `GOOGLE_CLIENT_ID` | Gmail + Drive | OAuth client ID (Desktop app) |
| `GOOGLE_CLIENT_SECRET` | Gmail + Drive | OAuth client secret |
| `GOOGLE_REFRESH_TOKEN` | Gmail + Drive | from `scripts/google_oauth_token.py` |
| `GMAIL_SEND_ALLOWLIST` | optional | allowed recipients, comma separated; `@example.com` allows a whole domain. Default after Sign in with Google: only the signed-in address (`GOOGLE_ACCOUNT_EMAIL`); otherwise empty = sending disabled |
| `GMAIL_REPLY_TO_SENDERS` | optional | `1` (default): `gmail reply` may answer the sender of a message in the mailbox even if not allowlisted (still a draft + approval card; Cc must be allowlisted). `0`: replies follow `GMAIL_SEND_ALLOWLIST` only |
| `GITHUB_OAUTH_CLIENT_ID` / `GITHUB_OAUTH_CLIENT_SECRET` | Sign in with GitHub | GitHub OAuth app (above) |
| `GOOGLE_OAUTH_WEB_CLIENT_ID` / `GOOGLE_OAUTH_WEB_CLIENT_SECRET` | Sign in with Google | Google OAuth web client (above) |
| `GITHUB_ACCOUNT`, `GOOGLE_ACCOUNT_EMAIL`, `GOOGLE_REFRESH_CLIENT` | written by the app | signed-in account and which client issued the refresh token |
| `DRIVE_UPLOAD_FOLDER_ID` | optional | Drive folder id for uploaded reports (default `DRIVE_FOLDER_ID`, else My Drive) |
| `DRIVE_FOLDER_ID` | optional | limit Drive search/read to this folder |
| `GMAIL_QUERY_SCOPE` | optional | Gmail query ANDed into every search; only messages found that way can be read |
| `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` / `GMAIL_REFRESH_TOKEN`, `DRIVE_CLIENT_ID` / `DRIVE_CLIENT_SECRET` / `DRIVE_REFRESH_TOKEN` | optional | per-service overrides of the shared `GOOGLE_*` values |

Manual alternative (no OAuth apps): steps 1-3 below.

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

`--update-secrets` adds to the existing ones (the LLM key stays). Simpler: skip the `run services update` and restart
the service; the app reads the secrets from Secret Manager at startup (env empty), and Disconnect in the UI then works.
A full `deploy/cloudrun.sh` redeploy drops the env mounts and keeps the connection the same way. Check:
`curl -s $URL/api/connectors?refresh=1 | jq '.servers[] | {name,label,detail}'`; ArcNave > Connectors shows the same.
Rotate: add a new secret version and run `gcloud run services update $SERVICE --region $REGION` (new revision).
Revoke: delete the PAT on GitHub / remove the app at https://myaccount.google.com/permissions.
