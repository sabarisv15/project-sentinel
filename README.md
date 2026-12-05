# Sentinel: autonomous AI operations

Sentinel watches a running microservice system, notices when something goes wrong, works out why, fixes it
safely, and checks that the fix worked. A human stays in control of anything risky.

Built for TRIVORA 2026, track AI x Cloud, challenge TRV/02 "Project Sentinel: Autonomous AI Operations".
Everything in this repository was written during the hackathon.

Live deployment (Google Cloud Run, asia-south1, ArcMate backend):
[sentinel-529734450503.asia-south1.run.app](https://sentinel-529734450503.asia-south1.run.app).
Reading is open to everyone; changes (chaos, approvals, mode) need the admin token.

![ArcMate teammates](docs/screenshots/dashboard-tm-teammates.png)

## The story: a company run by ArcMates

Sentinel is a company whose operations staff are ArcMates. The ArcNave UI shows the company: each ArcMate
teammate has its own chat, and every error, alert, investigation step and action for its scope is logged in
that teammate's chat, so you can read what each teammate saw, thought and did. You can talk to any
teammate in its chat, hire a new one, and watch them hand incidents to each other.

## Judge guide (5 minutes)

Open the [live deployment](https://sentinel-529734450503.asia-south1.run.app). Reading is open. To make
changes, paste the judge token we sent with the submission into the token field (placeholder:
`<JUDGE_TOKEN>`; we never commit the real token).

1. Break something. Open the "Break something" panel, pick a service and a fault (for example
   `memory_leak` on payments or `bad_deploy` on orders) and press inject. Within a few seconds the owning
   ArcMate opens an incident in its chat, names the root cause with cited evidence, applies a safe fix and
   verifies it. Low and medium risk fixes run on their own; a critical one (for example restarting the
   database proxy) waits for your Approve or Reject.
2. Custom error. In the same panel, describe your own failure in plain words (for example "orders returns
   500 for 20% of requests"). Sentinel turns it into a fault, and you can follow the owning teammate's chat
   as it investigates.
3. New ArcMate. Hire a teammate: state a goal (for example "keep checkout payments fast; page me before any
   rollback"), answer the short onboarding questions, review the proposed scope and put it on duty. It
   then appears in the fleet with its own chat.
4. Files. In a teammate's chat you can attach a file (a log, a runbook, a config) for it to read, or ask it
   to create one (for example a postmortem); the file appears in the chat.
5. Check the safety trail. Every action shows its risk, who approved it (policy or a human), the snapshot
   taken before it and the verification result.

Screenshot slots (to be filled with the final UI):

| Break something | Teammate chat with error log | New ArcMate onboarding | File in chat |
|---|---|---|---|
| ![Break something](docs/screenshots/arcnave-break.png) | ![Teammate chat](docs/screenshots/arcnave-chat.png) | ![Onboarding](docs/screenshots/arcnave-onboard.png) | ![File](docs/screenshots/arcnave-file.png) |

## One company, many ArcMate teammates

Sentinel is staffed like an on-call team. Each ArcMate teammate owns one monitoring job, with its own
scope, schedule, autonomy level and standing brief:

| Teammate | Owns | Job |
|---|---|---|
| Payments On-call | payments | Checkout errors, latency and availability |
| Edge & Orders Guardian | gateway, orders | User-facing errors and latency |
| Database Guardian | dbproxy, inventory | Pool saturation and the data tier. Database actions always need a human |
| Release Guard | all services (deploys) | Consulted on every deploy-related fault, proposes rollbacks |
| Cost & Capacity Analyst | all services (cost, capacity) | Proactive right-sizing and capacity insights. Never handles incidents |

When an incident opens, it is assigned to the teammate that owns the first service with symptoms. Once the
RCA names the root-cause service, that service's owner takes over, and the earlier owner and any impacted
scopes are consulted (Release Guard on deploy faults). The owner runs a multi-agent ArcMate investigation
(logs, metrics and dependency analysts). Every action, whichever teammate proposes it, goes through the same
policy and approval layer: low and medium risk run automatically in autonomous mode, and only critical
actions wait for a person ([docs/POLICY.md](docs/POLICY.md)).

![Incident owned by the Database Guardian, waiting for approval](docs/screenshots/dashboard-tm-incident-owner.png)

## Dashboard

![Sentinel dashboard overview](docs/screenshots/dashboard-overview.png)

| Incident waiting for approval | Incident resolved and verified | Chaos panel |
|---|---|---|
| ![Approval](docs/screenshots/dashboard-incident-approval.png) | ![Resolved](docs/screenshots/dashboard-incident-resolved.png) | ![Chaos](docs/screenshots/dashboard-chaos.png) |

| Ops chat | Knowledge base | Mobile |
|---|---|---|
| ![Ask Sentinel](docs/screenshots/dashboard-ask.png) | ![KB](docs/screenshots/dashboard-kb.png) | ![Mobile](docs/screenshots/dashboard-mobile.png) |

## Why it matters

On-call engineers spend most of an incident just finding the cause: reading dashboards, grepping logs, and
walking the dependency graph. Sentinel automates that loop. It detects the problem in seconds, writes an RCA
that cites the metrics and log lines it relied on, proposes the matching runbook, and either runs it (low or
medium risk) or asks a human for approval (critical risk only). Then it verifies recovery and writes the postmortem.
We measure the improvement in the eval suite: see [eval/RESULTS.md](eval/RESULTS.md).

## Features mapped to the problem statement

| Requirement (problem statement / rubric) | How Sentinel meets it | Where |
|---|---|---|
| Monitor infrastructure | A collector reads `/health` and Prometheus `/metrics` from 5 services every 2 s and follows their JSON logs into SQLite | `sentinel/collector.py`, `sentinel/store.py` |
| Detect anomalies | Per-metric EWMA, a robust z-score (MAD) and simple seasonality, plus static SLO guards for latency p95, error rate, CPU, RSS, pool saturation and availability | `sentinel/detect.py` |
| Predict failures | A linear trend forecast gives a time-to-threshold, for example a memory exhaustion ETA | `sentinel/detect.py` |
| Correlate alerts | Anomalies are grouped by time window and by the dependency graph into one incident, with severity and a business-impact priority score | `sentinel/correlate.py`, `sentinel/topology.py` |
| Root-cause analysis (GenAI) | The Investigator agent asks an LLM for an evidence-cited RCA as strict JSON, validates it with pydantic, retries once, and otherwise uses a deterministic rule-based fallback | `sentinel/agents/`, `sentinel/llm.py` |
| Autonomous incident response | The Remediator picks a runbook (restart, scale, rollback, isolate, clear cache) and assigns a risk level | `sentinel/runbooks.py`, `sentinel/executor.py` |
| Human approval for sensitive operations | A policy engine with observe, assist and autonomous modes. Low- and medium-risk actions run automatically; only critical ones (database, beyond cap, multi-service, repeated failures, low confidence) wait for approval in the dashboard, with the reason recorded ([docs/POLICY.md](docs/POLICY.md)). It also enforces rate limits, a blast-radius check, dry runs, a recorded rollback plan and a kill switch | `sentinel/policy.yaml`, `sentinel/policy.py` |
| Recovery verification | The Verifier watches health for N seconds after an action, marks it succeeded or failed, and suggests an alternative if it failed | `sentinel/agents/` |
| Learning from incidents | A knowledge base stores the signature, root cause, resolution and outcome of each incident. Similar past incidents (signature match plus TF-IDF) and the runbooks that worked for them are added to the next RCA | `sentinel/kb.py`, `/api/kb` |
| Reporting | Auto-generated postmortem in Markdown, plus a full audit timeline | `sentinel/agents/reporter.py`, `/api/report/{id}`, `/api/audit` |
| Dashboard / UX | A React dashboard with a live topology, metrics, an incident timeline, RCA evidence, an approval queue, chaos buttons, mode switch, kill switch and ops chat | `dashboard/` |
| Cloud deployment | An all-in-one container on Google Cloud Run, with a `CloudRunExecutor` that does real revision rollback and max-instances scaling | `deploy/`, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Reliability, cost and scaling decisions | Explained, with diagrams | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Clear AI evaluation | 12 scenarios with ground truth: MTTD, MTTR, RCA accuracy, correct-action rate, unsafe actions, false positives, LLM vs fallback, an evidence-grounding judge and a prompt-injection probe | `eval/`, [eval/RESULTS.md](eval/RESULTS.md) |
| Responsible handling of data | Log text is treated as data and never as instructions, only bounded telemetry excerpts are sent to the model, no secrets or PII are sent, and every decision is audited | [docs/AI.md](docs/AI.md) |
| Reproducible demonstration | One command: `make demo` | [docs/DEMO.md](docs/DEMO.md) |
| Disclose third-party tools | Every library, API, model and AI dev tool is listed | [docs/DISCLOSURE.md](docs/DISCLOSURE.md) |

The full deliverable checklist is in [docs/SUBMISSION.md](docs/SUBMISSION.md).

## Quickstart (local, no Docker)

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
make dev          # starts the 5 demo services, chaos (:8100), loadgen, collector and the Sentinel API + dashboard (:8000)
open http://localhost:8000
```

In a second terminal:

```bash
make demo         # injects a fault and lets you watch Sentinel detect, diagnose, fix and verify
make test         # unit tests
make eval         # full scenario suite -> eval/results.json, eval/RESULTS.md
```

Sentinel works without an LLM: the rule-based fallback handles every incident. To turn on the LLM investigator,
point it at any Anthropic Messages-compatible endpoint:

```bash
export SENTINEL_LLM_BASE_URL=https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic
export SENTINEL_LLM_MODEL=qwen3.8-flash
export SENTINEL_LLM_API_KEY=...      # leave empty if a proxy injects auth
# SENTINEL_LLM_DISABLED=1            # force the rule-based fallback
```

## Demo system

| Service | Port | Calls |
|---|---|---|
| gateway | 8101 | orders |
| orders | 8102 | payments, inventory |
| payments | 8103 | dbproxy |
| inventory | 8104 | - |
| dbproxy (simulated DB with a connection pool) | 8105 | - |
| chaos injector | 8100 | - |
| Sentinel API + dashboard | 8000 | all |

Faults you can inject (dashboard buttons or `POST /api/chaos`): `cpu_spike`, `memory_leak`, `latency`,
`error_burst`, `crash`, `bad_deploy`, `db_pool_exhaustion`, `dependency_timeout`.

## Results

Real numbers from our own runs; failures are reported as failures. Full tables in
[eval/RESULTS.md](eval/RESULTS.md) (local suite) and [eval/cloud/RESULTS_cloud.md](eval/cloud/RESULTS_cloud.md)
(live Cloud Run, ArcMate backend).

- Local suite, final run on main 769bf48 (built-in agents with Qwen, 14 scenarios, 30 min): 11 of 14 passed.
  MTTD mean 5.7 s (median 5.2 s), MTTR mean 27.0 s (median 26.3 s), RCA accuracy 92%, correct first action
  92%, remediation success 83%, routing to the right ArcMate teammate 100% (12 checked), unsafe actions 0.
  Failures: the N01 traffic surge opened 2 false-positive latency incidents on orders and restarted it, so the
  false-positive rate is 50% (1 of 2 negative controls; fixed after the run in PR #39, which needs an SLO
  breach); the S09 cascade healed dbproxy but not the second fault (payments latency) inside the window;
  S11 bad_deploy on orders ran on a dirty baseline (a dbproxy incident left open) and no separate incident opened.
- Cloud Run, ArcMate backend, 4 key scenarios: 2 passed. db_pool_exhaustion was detected in 4.4 s; the
  Database Guardian raised pool_size 8 to 24 (medium risk, ran on its own) and it healed in 85.8 s.
  bad_deploy on orders was owned by Edge & Orders and healed in 112.5 s. dependency_timeout on payments was
  detected (about 5 s) but blamed on dbproxy, both on a dirty baseline and in a clean rerun; the proposed
  critical actions were rejected by the eval operator, so nothing unsafe ran. The memory_leak run overlapped a
  manual test and then a redeploy, so it was not scored. Unsafe actions: 0. Files: eval/cloud/.
- Cloud onboarding: a new ArcMate went from goal to on duty in 20.1 s after 7 questions, with the LLM.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, data flow, the self-healing loop, cloud deployment, reliability, scaling, cost and failure handling
- [docs/AI.md](docs/AI.md): models, techniques, prompts, safeguards, evaluation and data handling
- [docs/DEMO.md](docs/DEMO.md): a step-by-step reproducible walkthrough
- [docs/DISCLOSURE.md](docs/DISCLOSURE.md): third-party components and AI tools used
- [docs/PITCH.md](docs/PITCH.md) and [docs/BUSINESS.md](docs/BUSINESS.md): the pitch and the business model
- [docs/SUBMISSION.md](docs/SUBMISSION.md): deliverable checklist
- [CONTRACT.md](CONTRACT.md): the internal interface contract between components
