# ArcNave

ArcNave is a company run with AI teammates called ArcMates. They watch your services, fix incidents and
explain what happened in simple English.

**Live demo:** [sentinel-529734450503.asia-south1.run.app](https://sentinel-529734450503.asia-south1.run.app).
No login is needed: the link opens straight into the ArcNave UI.

![ArcNave overview: every ArcMate, its current incident and what is waiting on you](docs/img/43-dashboard-1440.png)

## What it does

Behind ArcNave runs Sentinel, a small online shop made of five services (gateway, orders, payments, inventory
and a database proxy) that is monitored around the clock. When something breaks:

1. Sentinel notices it within seconds (latency, errors, memory, database pool, crashes, bad releases).
2. The ArcMate that owns that service picks up the incident and works out the root cause, with evidence.
3. It applies a safe fix and checks that the service is healthy again.
4. It explains what happened in plain English and writes an incident report.

Safe fixes run on their own. Risky ones, such as touching the database, wait for a person to approve them.

## Meet the ArcMates

| ArcMate | Looks after |
|---|---|
| Payments Buddy | Payments, so customers can always pay |
| Orders Keeper | The website entrance (gateway) and orders |
| Data Keeper | The database proxy and inventory. Database fixes always need a human |
| Release Checker | Every new release; it is consulted when a deploy causes trouble |
| Cost Saver | Spending and capacity. It only makes suggestions |

Each ArcMate has its own chat. Every alert, finding, fix and result for its services shows up there, so you
can read what it saw, thought and did, and you can talk to it. You can also hire new ArcMates.

## Try it in 5 minutes

Open the [live demo](https://sentinel-529734450503.asia-south1.run.app), then:

1. **Break something.** Click the red "Break something" button in the sidebar. It injects a random fault into
   one of the services, never the same one twice in a row.
2. **Watch the owner pick it up.** The ArcMate that owns the broken service starts working on it in the
   sidebar, and its chat fills with what it detects, finds and does.
3. **Click "What happened".** When the incident is resolved you get a short, plain-English explanation.
4. **Download the incident report.** "Download incident report (.md)" gives you the full write-up.
5. **Ask the chat.** For example: "what broke between 1 and 2pm?"
6. **Create a new ArcMate.** Click "New ArcMate", describe its job in a sentence and answer a few questions.
   From its ⋯ menu you can rename, archive or delete it.
7. **Approve risky fixes.** When an ArcMate wants to do something risky, it shows "Approval needed" with
   Approve and Decline buttons, and waits for you.

| Break something | What happened |
|---|---|
| ![The red Break something button](docs/img/56-break-button.png) | ![A plain-English explanation of a resolved incident](docs/img/57-what-happened.png) |

| An ArcMate's chat | Asking the chat what happened |
|---|---|
| ![An ArcMate's chat with incident events and a jump-to-latest button](docs/img/52-jump-latest.png) | ![Asking an ArcMate what happened](docs/img/58-chat-what-happened.png) |

| The ⋯ menu (rename, archive, delete) | Wide screen layout |
|---|---|
| ![ArcMate menu with rename, edit, pause, archive and delete](docs/img/45-mate-menu.png) | ![Three-column overview at 1600 px](docs/img/55-dashboard-1600-3col.png) |

Some screenshots were taken before the ArcMates got their current names: Payments On-call is now Payments
Buddy, Edge & Orders Guardian is Orders Keeper, Database Guardian is Data Keeper, Release Guard is Release
Checker and Cost & Capacity Analyst is Cost Saver.

The older Sentinel ops dashboard is still available at [/ops](https://sentinel-529734450503.asia-south1.run.app/ops)
as a legacy view.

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
