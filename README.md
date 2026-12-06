# ArcNave Sentinel

ArcNave is a company run with AI teammates called ArcMates. They watch your services, fix incidents on their
own when it is safe, ask a person when it is risky, and explain what happened in plain words. ArcMates can
also do everyday work, such as reading and following up on your email.

Built for the TRIVORA 2026 PROJECT SENTINEL challenge (Autonomous AI Operations), team ARCNAVE AI (TRIV348).

**Live demo:** [sentinel-529734450503.asia-south1.run.app](https://sentinel-529734450503.asia-south1.run.app).
No login is needed: the link opens straight into the ArcNave UI.

![ArcNave overview: every ArcMate, its service map, last incident and what is waiting on you](docs/img/60-overview-live.png)

## What it does

Behind ArcNave runs Sentinel, a small online shop made of five services (gateway, orders, payments, inventory
and a database proxy) that is monitored around the clock. When something breaks:

1. **Detect.** Sentinel notices it within seconds (latency, errors, memory, database pool, crashes, bad releases).
2. **Investigate.** The ArcMate that owns that service picks up the incident and works out the root cause from
   real metrics and logs. If another ArcMate fits better, it hands the incident over.
3. **Fix.** It proposes a fix. The safety policy decides: safe fixes run on their own, risky ones (for example
   anything touching the database) wait for a person, dangerous ones are blocked.
4. **Verify.** Sentinel checks the service is healthy again and rolls back a fix that did not work.
5. **Explain.** The chat gets a short plain-words reply (what broke, what was done, how long it took) and a
   step-by-step incident report (`incident-N-trajectory.md`) you can download.

## Meet the ArcMates

| ArcMate | Looks after |
|---|---|
| Payments On-call | Payments, so customers can always pay |
| Edge & Orders Guardian | The website entrance (gateway) and orders |
| Database Guardian | The database proxy and stock. Database fixes always need a human |
| Release Guard | Every new release; undoes a bad one |
| Cost & Capacity Analyst | Spending and capacity. It only makes suggestions |

Each ArcMate has its own chat. Incidents show up there as a compact checkpoint rail (detected, found, fixed,
healthy again), one group per incident, so even hundreds of incidents stay readable. You can talk to any
ArcMate, for example "what broke between 1 and 2pm?", and you can create new ArcMates for any job.

![An incident as a checkpoint rail, the final plain-words reply and the incident report](docs/img/61-incident-rail.png)

## Connectors and the mail ArcMate

ArcMates can use GitHub, Gmail and Google Drive. Sign-in happens on Google or GitHub (OAuth); no password or
code ever goes into chat, and tokens live in Google Secret Manager. Anything an ArcMate wants to send, post or
upload waits for your OK.

- **Sign in from the chat.** If an ArcMate needs a connector that is not connected, it puts a "Sign in with
  Google/GitHub" card right in its chat and carries on once you are signed in.
- **Mail follow-ups.** A mail ArcMate summarises unread mail grouped by what matters (urgent, needs action,
  waiting on you, noise), drafts replies, and offers to watch your inbox. The watch only starts after you
  press **Confirm & create** on its schedule card. New mail then shows up in the chat as compact groups.

| Connectors | Schedule card | Sign-in card in chat |
|---|---|---|
| ![Connectors page with GitHub, Gmail and Drive](docs/img/62-connectors.png) | ![Check Gmail schedule card with Confirm & create, Edit and Not now](docs/img/63-mail-schedule-card.png) | ![Connect GitHub card with a Sign in button](docs/img/64-connect-card.png) |

## Try it in 5 minutes

Open the [live demo](https://sentinel-529734450503.asia-south1.run.app), then:

1. **Break something.** Click the red "Break something" button in the sidebar. It injects a random fault into
   one of the services, never the same one twice in a row. "Choose a fault..." lets you pick one.
2. **Watch the owner pick it up.** The owning ArcMate starts working on it, and its chat fills with checkpoints:
   what it detected, found and did.
3. **Read the result.** When the incident is resolved you get a short plain-words reply and the incident
   report file. The Overview counts update (incidents handled, fixed on their own, time to fix).
4. **Approve risky fixes.** When an ArcMate wants to do something risky, it shows an approval card with
   Approve and Decline, and waits for you.
5. **Ask the chat.** For example: "what broke in the last hour?"
6. **Create a new ArcMate.** Click "New ArcMate", describe its job in a sentence and answer a few questions.
   For a mail ArcMate, sign in with Google when it asks, then ask it to summarise and watch your inbox.

ArcMates, chats and incidents are saved to Cloud Storage every minute and on shutdown, so they survive
redeploys. The older Sentinel ops dashboard is still available at
[/ops](https://sentinel-529734450503.asia-south1.run.app/ops) as a legacy view.

## How it meets the challenge

| PROJECT SENTINEL asks for | Where it is |
|---|---|
| Detect failures and understand why | Sentinel brain (`sentinel/`): anomaly detection on metrics and logs every 2 s; owner ArcMate finds the root cause with evidence |
| Recommend and run recovery, verify it | Fixes through `sentinelctl action propose`, policy check, automatic verification and rollback ([docs/POLICY.md](docs/POLICY.md)) |
| Safeguards and approvals for risky actions | Three tiers: auto, needs a person, blocked. ArcMates never get admin rights; sends and posts need approval |
| Coordinate multiple AI agents | Five owner ArcMates with hand-over between them; any number of extra ArcMates |
| Learn from past incidents | Incident history and memory; ArcMates answer questions about past incidents from the record |
| Meaningful generative AI, with evaluation | Qwen models on the arc-harness engine; scenario evaluation in [eval/RESULTS.md](eval/RESULTS.md) and [eval/cloud/RESULTS_cloud.md](eval/cloud/RESULTS_cloud.md) ([docs/AI.md](docs/AI.md)) |
| Responsible handling of data | Secrets in Secret Manager, nothing secret in chat, raw data never posted to chat, OAuth sign-in only |
| Cloud deployment, reliability, scale, cost | Google Cloud Run (asia-south1), Cloud Build, Artifact Registry, Secret Manager, Cloud Storage snapshots ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) |
| Reproducible demonstration | "Break something" on the live demo, `make demo` locally, [docs/DEMO.md](docs/DEMO.md) |
| Source code and setup | This repository; see "Run it locally" and "Deploy to Google Cloud Run" below |

## How it is built

```
                    Google Cloud Run (asia-south1), one container
 ┌──────────────────────────────────────────────────────────────────────────────┐
 │                                                                              │
 │   ArcNave web UI  (what you see at "/")                                      │
 │        │  chat, incidents, approvals, reports                                │
 │        ▼                                                                     │
 │   ArcMates  ── run on the arc-harness engine (Rust, each in a bwrap sandbox, │
 │        │       Qwen model). They read evidence and propose fixes through     │
 │        │       a gateway; they never get admin rights.                       │
 │        ▼                                                                     │
 │   Sentinel brain: spots anomalies, groups them into incidents, picks the     │
 │        │          owner ArcMate, checks every fix against the safety policy, │
 │        │          verifies recovery, writes the report                       │
 │        ▼                                                                     │
 │   Simulated shop: gateway → orders → payments → dbproxy, orders → inventory  │
 │                   (+ fault injector and traffic generator)                   │
 └──────────────────────────────────────────────────────────────────────────────┘
       built with Cloud Build, image stored in Artifact Registry
```

- **Simulated services** (`services/`): five small web services with health checks, metrics and logs, a
  fault injector and a load generator.
- **Sentinel brain** (`sentinel/`): collects metrics and logs every 2 seconds, detects anomalies, groups them
  into incidents, routes each incident to the owning ArcMate, enforces the safety policy
  ([docs/POLICY.md](docs/POLICY.md)) and verifies every fix.
- **ArcMates**: AI agents on the [arc-harness](https://github.com/sabarisv15/arc-harness) engine, written in
  Rust. Each runs in a bubblewrap (bwrap) sandbox and uses a Qwen model (`qwen3.8-flash`). If the model is
  unavailable, Sentinel falls back to rule-based agents, so the demo keeps working.
- **ArcNave UI**: the web app served at `/`.
- **Connectors** (`sentinel/connectors/`): GitHub, Gmail and Drive through OAuth, with every write held for approval.
- **State** (`sentinel/statesync.py`): snapshots of ArcMates, chats and incidents to Cloud Storage every minute
  and on shutdown, restored on start.

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/AI.md](docs/AI.md).

## Run it locally

You need Python 3.12 on Linux x86-64. Node 20 is only needed to rebuild the legacy dashboard.

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# without ArcMates (rule-based agents, legacy dashboard at http://localhost:8000)
make dev

# with ArcMates and the ArcNave UI
./scripts/fetch_arc.sh                      # downloads the prebuilt arc-harness bundle into vendor/arc/
export SENTINEL_AGENT_BACKEND=arcmate
export SENTINEL_LLM_API_KEY=... QWEN_API_KEY=...   # key for the Anthropic-compatible Qwen endpoint
make dev                                    # open http://localhost:8000
```

In a second terminal:

```bash
make demo     # inject a fault and watch it get fixed (FAULT=latency SVC=inventory make demo)
make test     # unit tests
make eval     # scenario suite -> eval/RESULTS.md
```

The LLM endpoint is configurable with `SENTINEL_LLM_BASE_URL` and `SENTINEL_LLM_MODEL`
(default `qwen3.8-flash`). Set `SENTINEL_LLM_DISABLED=1` to force the rule-based fallback.

## Deploy to Google Cloud Run

```bash
PROJECT=my-gcp-project SENTINEL_LLM_API_KEY=sk-... ./deploy/cloudrun.sh
```

The script enables the needed APIs and creates the Artifact Registry repository `sentinel` in asia-south1.
It stores the LLM key in Secret Manager and fetches the arc-harness bundle (`scripts/fetch_arc.sh`). Then it
builds `deploy/Dockerfile` with Cloud Build (`deploy/cloudbuild.yaml`) and deploys the service `sentinel` as
a single always-on instance. To only build the image:

```bash
gcloud builds submit --config deploy/cloudbuild.yaml \
  --substitutions _IMAGE=asia-south1-docker.pkg.dev/PROJECT/sentinel/sentinel:TAG .
```

Locally: `docker build -f deploy/Dockerfile -t sentinel .` (run `./scripts/fetch_arc.sh` first).

## Results

We measure detection time, time to fix, root-cause accuracy and unsafe actions on a scenario suite, both
locally and on the live Cloud Run deployment. The numbers, including the failures, are in
[eval/RESULTS.md](eval/RESULTS.md) and [eval/cloud/RESULTS_cloud.md](eval/cloud/RESULTS_cloud.md).

## Disclosure

The base [arc-harness](https://github.com/sabarisv15/arc-harness) engine (the Rust agent runtime and its
sandbox) existed before the hackathon. Everything else was built during the hackathon in December 2026: the
ArcMate teammate layer, the ArcNave UI and Sentinel (services, brain, policy, evaluation and deployment).
All third-party libraries, models and AI tools are listed in [docs/DISCLOSURE.md](docs/DISCLOSURE.md).

## More documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, data flow, cloud setup, reliability and cost
- [docs/AI.md](docs/AI.md): models, prompts, safeguards and evaluation
- [docs/POLICY.md](docs/POLICY.md): which fixes run on their own and which need a human
- [docs/DEMO.md](docs/DEMO.md): step-by-step walkthrough
- [docs/PITCH.md](docs/PITCH.md) and [docs/BUSINESS.md](docs/BUSINESS.md): pitch and business model
- [docs/SUBMISSION.md](docs/SUBMISSION.md): deliverable checklist
