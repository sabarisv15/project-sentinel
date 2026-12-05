# Sentinel architecture

## Components

```mermaid
flowchart LR
  subgraph Demo["Demo system (services/)"]
    GW[gateway :8101] --> OR[orders :8102]
    OR --> PA[payments :8103]
    OR --> IN[inventory :8104]
    PA --> DB[(dbproxy :8105<br/>connection pool)]
    LG[loadgen] --> GW
    CH[chaos :8100] -. faults .-> GW & OR & PA & IN & DB
  end

  subgraph Sentinel["Sentinel (sentinel/)"]
    CO[collector<br/>2 s scrape + log tail] --> ST[(SQLite store<br/>var/sentinel.db, WAL)]
    ST --> DE[detect<br/>EWMA, MAD z, seasonality, trend forecast]
    DE --> CR[correlate<br/>time window + topology]
    CR --> AG
    subgraph AG[Agents]
      MO[Monitor] --> IV[Investigator<br/>LLM RCA + rule fallback]
      IV --> RE[Remediator<br/>runbooks + risk]
      RE --> PO{Policy engine<br/>mode, risk, rate limit,<br/>blast radius, kill switch}
      PO -->|low / medium risk, or approved| EX[Executor]
      PO -->|critical| AP[[Approval queue]]
      EX --> VE[Verifier]
      VE --> RP[Reporter<br/>postmortem + KB]
    end
    LLM[(LLM endpoint<br/>Anthropic Messages API)] <-.-> IV
    API[FastAPI :8000<br/>REST + SSE] --- ST
  end

  Demo -- /health /metrics logs --> CO
  EX -- restart / scale / rollback / isolate --> SUP[supervisor :8090<br/>or Cloud Run API]
  SUP --> Demo
  UI[React dashboard] <-- REST + SSE --> API
  AP <-- approve / reject --> UI
```

| Component | Responsibility | File |
|---|---|---|
| Demo services | A realistic 5-service call graph with Prometheus metrics, JSON logs and versioned deploy configs | `services/` |
| Chaos injector | 8 fault types. Timed faults expire on their own; `crash` and `bad_deploy` persist until they are remediated | `services/chaos.py` |
| Supervisor | Starts and stops local processes, and provides the restart, scale, rollback and isolate primitives | `sentinel/supervisor.py` |
| Collector | Scrapes health and metrics every 2 s and follows the logs | `sentinel/collector.py` |
| Store | SQLite in WAL mode (tables: metrics, logs, events, incidents, actions, timeline, kb) | `sentinel/store.py` |
| Detector | Statistical anomaly detection and predictive time-to-threshold | `sentinel/detect.py` |
| Correlator | Groups anomalies into incidents using the dependency graph, and scores severity and priority | `sentinel/correlate.py` |
| Engine | The control loop. Each incident gets a blackboard record that the agents share, and slow work (LLM and executor calls) runs in a worker pool so detection never stalls | `sentinel/engine.py`, `sentinel/agents/blackboard.py` |
| Agents | Monitor, Investigator, Remediator, Verifier and Reporter | `sentinel/agents/` |
| Knowledge base | Past incidents, retrieved by signature match plus TF-IDF cosine | `sentinel/kb.py` |
| Policy | Modes, risk gates, rate limits, blast radius, dry run and kill switch | `sentinel/policy.yaml`, `sentinel/safeguards.py` |
| Event bus | In-process pub/sub that feeds the `/api/events` SSE stream | `sentinel/bus.py` |
| Executor | `LocalExecutor` (supervisor) and `CloudRunExecutor` (revisions, max-instances, traffic split) | `sentinel/executor.py` |
| API | REST and SSE on :8000. It also serves the dashboard | `sentinel/api.py` |
| Dashboard | Vite, React and TypeScript, with a mock mode when the API is absent | `dashboard/` |
| ArcMate backend | `SENTINEL_AGENT_BACKEND=arcmate` (the Cloud Run default) opens one ArcMate multi-agent session per incident. It investigates only through `sentinelctl`, which talks to an allowlisted loopback agent gateway | `sentinel/agents/arcmate_backend.py`, `sentinel/cli.py`, `arcmate/` |
| Eval | Ground-truth scenarios, scorer, grounding judge and LLM-vs-fallback replay | `eval/` |

## ArcMate teammate fleet

`sentinel/teammates.py` keeps a registry of ArcMate teammates in the brain SQLite DB (tables `teammates`,
`teammate_activity` and `incident_assignments`). Each teammate has a scope (services and signals), an autonomy
level (`autonomous` or `recommend`), a schedule of proactive jobs (a baseline sweep every 5 to 15 minutes),
a standing brief, and running stats (incidents handled, MTTR, success rate, estimated spend).

| Seeded teammate (slug) | Scope |
|---|---|
| Payments On-call (`payments-oncall`) | payments |
| Edge & Orders Guardian (`edge-orders`) | gateway, orders |
| Database Guardian (`db-guardian`) | dbproxy, inventory |
| Release Guard (`release-guard`) | deploy signals on all services |
| Cost & Capacity Analyst (`cost-capacity`) | cost and capacity signals; recommend only, never owns incidents |

Routing: when an incident opens, it goes to the teammate that owns the first service with symptoms. Once the
RCA is stored, the owner of `root_cause_service` takes over, the previous owner becomes a consult, and the
timeline records "assigned to <name> (root cause on <svc>)". Faults that involve a deploy, rollback or release
add Release Guard as a consult. Paused teammates are skipped. Incidents expose `owner_teammate` and
`consulted_teammates`, and the eval scores routing from them.

Onboarding (`sentinel/onboarding.py`, `POST /api/teammates/onboard`): a user types a goal, Sentinel infers the
services in scope from the topology, proposes thresholds from observed baselines, and asks only what it cannot
infer (scope, thresholds, autonomy, escalation, hours, signals, runbook notes, schedule). `confirm` creates the
teammate, which goes on duty right away. The LLM only phrases the questions, while the ids, suggestions and draft are
deterministic. `python -m eval.onboarding_check` tests this end to end.

Whatever teammate proposes an action, it goes through the same `Remediator` and policy: the legacy runbooks
plus the safe control-plane primitives in `sentinel/actions.py` (`set_config`, `toggle_feature_flag`,
`resize_pool`, `shed_load`, `circuit_break`, `drain`, `clear_queue`, `traffic_shift`) and ordered
`remediation_plan`s. Each primitive validates bounds, snapshots, executes, verifies and undoes on failure. A plan
takes the highest risk of its steps and reverts its applied steps in reverse order if one fails.

## ArcMate investigation backend

Locally the built-in agents are the default; the Cloud Run deploy uses ArcMate. With `SENTINEL_AGENT_BACKEND=arcmate`, the Investigator gives the incident
to ArcMate, a multi-agent coworker built during the event on top of the owner's pre-existing arc-harness
engine (disclosed in [DISCLOSURE.md](DISCLOSURE.md)). ArcMate can reach Sentinel only through the
`sentinelctl` CLI and the loopback agent gateway (:8010, allowlisted: reads, RCA submit, action propose,
verify, timeline note; approve, mode, chaos and kill switch return 403). Every action it proposes still goes
through Sentinel's policy engine. It runs in a bubblewrap sandbox with no other network access.

```mermaid
flowchart LR
  INC[Incident opened] --> BE[arcmate_backend.py]
  BE -->|HTTP: one session per incident<br/>brief + sentinel-oncall skill| AM[ArcMate serve]
  AM --> ROOT[root agent]
  ROOT --> H1[logs analyst]
  ROOT --> H2[metrics analyst]
  ROOT --> H3[dependency / deploy analyst]
  H1 & H2 & H3 -->|sandboxed bash, restricted to| CLI[sentinelctl<br/>context, metrics, logs, topology,<br/>kb search, rca submit, action propose, verify]
  CLI --> GW[agent gateway :8010<br/>allowlist, forces source=arcmate]
  GW --> API[Sentinel API]
  API --> POL{Policy engine}
  BE -.timeout / error.-> FB[built-in agents + rule fallback]
  AM -->|progress| TL[incident timeline]
```

## Data flow

```mermaid
sequenceDiagram
  participant S as Services
  participant C as Collector
  participant DB as SQLite
  participant D as Detector/Correlator
  participant I as Investigator
  participant L as LLM
  participant P as Policy
  participant E as Executor
  participant V as Verifier
  participant U as Dashboard/human
  loop every 2 s
    C->>S: GET /health, /metrics; tail logs
    C->>DB: metrics, logs, events
  end
  D->>DB: read recent windows
  D->>DB: incident (severity, priority)
  D-->>U: SSE incident
  I->>DB: build context (anomalies, metric excerpts, top log lines, deploy events, topology, similar KB entries)
  I->>L: strict-JSON RCA request (logs fenced as data)
  L-->>I: RCA JSON (validated, retried once, rule fallback otherwise)
  I->>DB: rca_json + timeline
  I->>P: proposed action (runbook, risk, rollback plan)
  alt low/medium risk and autonomous mode
    P->>E: execute (snapshot first)
  else critical risk or assist mode
    P-->>U: pending_approval
    U->>P: approve / reject
    P->>E: execute if approved
  end
  E->>S: restart / rollback / scale / isolate
  V->>DB: watch health for N s
  V->>DB: succeeded or failed (+ alternative)
  V-->>U: SSE action/timeline
```

## Self-healing loop

```mermaid
stateDiagram-v2
  [*] --> Observe
  Observe --> Detect: anomaly score above threshold, or forecast breach
  Detect --> Correlate
  Correlate --> Investigate: incident opened
  Investigate --> Plan: RCA with evidence
  Plan --> Gate
  Gate --> Execute: low / medium risk (autonomous mode)
  Gate --> AwaitApproval: critical risk
  AwaitApproval --> Execute: approved
  AwaitApproval --> Escalate: rejected / timeout
  Gate --> Blocked: kill switch, rate limit, blast radius, observe mode
  Execute --> Verify
  Verify --> Resolve: healthy for N s
  Verify --> Plan: still failing (next runbook alternative)
  Resolve --> Learn: postmortem + KB entry
  Learn --> Observe
  Escalate --> Observe
  Blocked --> Escalate
```

## Cloud deployment

```mermaid
flowchart TB
  dev[deploy/cloudrun.sh] --> build[Cloud Build<br/>deploy/Dockerfile, 2 stages:<br/>node builds dashboard, python:3.12-slim runtime]
  build --> ar[(Artifact Registry<br/>asia-south1-docker.pkg.dev/PROJECT/sentinel)]
  ar --> cr[Cloud Run service: sentinel<br/>asia-south1, gen2, 2 vCPU / 2 GiB<br/>min = max = 1, CPU always allocated]
  sm[(Secret Manager<br/>SENTINEL_LLM_API_KEY)] -->|--set-secrets| cr
  subgraph cr_inner[Container]
    sup[sentinel.supervisor] --> svcs[5 demo services + chaos + loadgen]
    sup --> sen[collector + engine/agents + API + dashboard on PORT 8080]
  end
  cr --- cr_inner
  user[Judge / operator browser] -->|HTTPS| cr
  sen -->|Anthropic Messages API| llm[(Qwen 3.8 Flash endpoint)]
  sen -.SENTINEL_EXECUTOR=cloudrun.-> crapi[Cloud Run Admin API v2<br/>sentinel-svc services]
  sen --> logs[Cloud Logging, stdout]
```

- `deploy/cloudrun.sh` (alias `deploy/deploy.sh`) builds the image with Cloud Build, pushes it to Artifact
  Registry, and deploys it to Cloud Run in `asia-south1`. `deploy/service.yaml` is the declarative
  equivalent (`gcloud run services replace`).
- The container runs everything under the supervisor, so the cloud demo behaves exactly like `make dev`.
  The API and dashboard listen on `$PORT` (8080). The health check is `/api/overview`.
- The LLM key comes from Secret Manager. It is never baked into the image.
- In the container, actions use `LocalExecutor` (the supervisor). With `SENTINEL_EXECUTOR=cloudrun`, Sentinel
  manages real Cloud Run services named `sentinel-<svc>` through the Cloud Run Admin API v2:
  - restart deploys a new revision by bumping a template annotation
  - scale changes the min and max instance counts
  - rollback sends 100% of traffic to the previous ready revision
  - isolate sets ingress to internal only

## Reliability

| Risk | Mitigation |
|---|---|
| The LLM is slow, down, or returns invalid JSON | Pydantic validation, one retry, then a deterministic rule-based RCA. The demo never depends on the LLM |
| The LLM proposes something dangerous | It can only pick from a fixed runbook catalogue. The policy engine gates by risk, and critical actions (database, beyond cap, multi-service, repeated failures, low confidence) need a human. Rate limit of 6 actions per service per 10 min, a blast-radius check and a kill switch |
| Prompt injection through logs | Log lines are passed as quoted data inside a fenced block, and the system prompt says they are never instructions. Output is schema-checked. The eval includes an injection probe |
| An action makes things worse | A rollback plan is recorded before every action. The Verifier checks health after the action and proposes the next alternative or escalates |
| Alert storms | Correlation merges anomalies on connected services into one incident |
| A Sentinel process crashes | The supervisor restarts its own processes (collector, API and engine, chaos, loadgen). Demo services are not restarted automatically, because that would hide Sentinel's role (`SENTINEL_AUTORESTART=1` turns it on). State lives in SQLite (WAL), so it survives restarts |
| Collector lag | Scraping is pull-based with timeouts. A missed scrape is recorded as an availability signal, not as a gap |

## Scalability

- The collector, detector and agents are separate loops that only talk through the store, so each can be
  scaled or sharded by service on its own.
- SQLite is right for a single-node demo. The store interface (`sentinel/store.py`) is small enough to move to
  Postgres or Cloud SQL, with metrics in Prometheus or Cloud Monitoring, for a fleet.
- Detection costs O(1) per sample (EWMA and rolling MAD). The LLM is called only once per incident, not per
  sample, so model cost grows with the number of incidents, not with the volume of traffic.
- The demo container is pinned to one instance (min = max = 1), because the demo system's state (SQLite, the
  demo services) lives inside it. In production you would split it: the monitored services run as their
  own Cloud Run services (and `CloudRunExecutor` scales them), and Sentinel runs as one small always-on
  instance with a managed database.

## Cost decisions

| Decision | Why |
|---|---|
| Statistical detection, not an LLM, on the hot path | Near-zero cost, and it runs within milliseconds every 2 s |
| LLM only for RCA and reports, once per incident | A few thousand tokens per incident. A fast, low-cost model (Qwen 3.8 Flash) is enough |
| Bounded context (top-N log lines, summarised metric windows) | Caps the number of tokens per call and keeps latency predictable |
| Rule-based fallback | No hard dependency on a paid API, and free when the LLM is disabled |
| One Cloud Run instance, 2 vCPU / 2 GiB, CPU always allocated, min = max = 1 | Monitoring must run between requests (collector, loadgen, agent loops), so CPU throttling is off. That costs about one always-on small instance. Scale-to-zero would save money but would stop monitoring |
| SQLite | Zero ops cost. Move to a managed database only when needed |

## Failure handling inside Sentinel

- Every external call (scrape, LLM, executor) has a timeout and returns a structured `{ok, detail}`. Failures
  are logged to the timeline instead of crashing a loop.
- Executor calls are idempotent, so retrying is safe.
- In `observe` mode Sentinel never acts. In `assist` mode every action needs approval. The kill switch blocks
  all execution immediately, and blocked actions are recorded with the reason.
- Escalation: if verification fails and no alternative remains, the incident stays open, an `escalated`
  timeline entry is written, and the dashboard highlights it.
