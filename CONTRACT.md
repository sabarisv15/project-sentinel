# Sentinel internal contract (v0) — all workers build against this

Python 3.12, FastAPI + uvicorn, httpx, pydantic v2, SQLite (stdlib sqlite3, WAL). No Docker required to run locally
(the sandbox has none): `make dev` starts everything as local processes. Docker/Cloud Run is the deploy path.

## Layout
- `services/` demo app (owner: infra). `gateway` :8101 -> `orders` :8102 -> `payments` :8103, `orders` -> `inventory` :8104,
  `payments` -> `db` (sqlite file simulated "database" with a connection pool, :8105 `dbproxy`).
  Each service: `GET /health` -> {"status":"ok|degraded|down","version":..}, `GET /metrics` (Prometheus text:
  http_requests_total{route,code}, http_request_duration_seconds histogram, process_cpu_percent, process_rss_bytes,
  pool_in_use/pool_size where relevant), JSON-lines logs to `var/logs/<svc>.log`
  ({"ts","svc","level","msg","trace_id","route","latency_ms",...}). Config/version in `var/deploy/<svc>.json`
  ({"version":"1.4.2","previous":"1.4.1","replicas":1,"flags":{...}}).
- `services/chaos.py` fault injector (owner: infra): `POST /chaos/{svc}` on :8100 with {"fault": one of
  cpu_spike|memory_leak|latency|error_burst|crash|bad_deploy|db_pool_exhaustion|dependency_timeout, "duration_s"}.
  bad_deploy bumps version and introduces a bug; rollback restores `previous`.
- `services/loadgen.py` steady + diurnal-ish traffic (owner: infra).
- `sentinel/executor.py` (owner: infra): `Executor` interface — `restart(svc)`, `scale(svc, replicas)`, `rollback(svc)`,
  `isolate(svc)`/`unisolate(svc)`, `clear_cache(svc)`, `status(svc)`. Backends: `LocalExecutor` (process supervisor in
  `sentinel/supervisor.py`), `CloudRunExecutor` (gcloud/REST: new revision, max-instances, traffic to previous revision).
  Every call returns {"ok":bool,"detail":str} and is idempotent.
- `sentinel/collector.py` (owner: infra): every 2 s scrape /health + /metrics, tail logs, write to `sentinel/store.py`.
- `sentinel/store.py` (owner: infra) SQLite at `var/sentinel.db`. Tables: metrics(ts,svc,name,value),
  logs(ts,svc,level,msg,json), events(ts,svc,kind,detail), incidents(id,opened_ts,closed_ts,status,severity,title,
  services_json,rca_json,priority_score), actions(id,incident_id,ts,kind,svc,params_json,status,approved_by,result_json,
  risk), timeline(incident_id,ts,actor,kind,text,evidence_json), kb(id,signature,title,root_cause,resolution,outcome,ts).
- `sentinel/detect.py` (owner: brain): per (svc,metric) EWMA + robust z (MAD) + simple seasonality; latency p95,
  error rate, cpu, rss, pool saturation, availability. Predictive: linear trend forecast to threshold (e.g. memory
  exhaustion ETA). Emits anomalies -> `correlate.py` groups by time window + dependency graph (`sentinel/topology.py`)
  into incidents, with severity + business-impact priority.
- `sentinel/agents/` (owner: brain): Monitor, Investigator (RCA with evidence citations: metric names+values, log
  lines), Remediator (picks runbook from `sentinel/runbooks.py`, risk level low/medium/high), Verifier (checks health
  for N s after action, marks success/fail, suggests alternative), Reporter (postmortem markdown). LLM client
  `sentinel/llm.py`: Anthropic Messages API compatible; env SENTINEL_LLM_BASE_URL (default
  https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic), SENTINEL_LLM_MODEL (default qwen3.8-flash),
  SENTINEL_LLM_API_KEY (may be empty when a proxy injects auth). Must always return strict JSON (validate with
  pydantic, retry once, then deterministic rule-based fallback so the demo never breaks). Prompt-injection safe: log
  text is data, never instructions.
- Safeguards (owner: brain): policy in `sentinel/policy.yaml` (see docs/POLICY.md). In mode=autonomous, low AND
  medium risk run automatically (restart stateless svc, rollback deploy, scale within cap, cache flush, isolate).
  Only risk=critical waits for a human: stateful/db targets, scale beyond cap or cost threshold, >1 service at once,
  2+ failed recoveries, RCA confidence <0.6. Pending actions carry `approval_required` + `approval_reason`.
  Risk values: low | medium | high | critical. Modes: observe | assist | autonomous. Every auto action: dry-run,
  pre-action snapshot, verification, auto-revert/escalate, rate limits (6/svc, 30 global per 10 min), kill switch,
  full audit trail.
- `sentinel/api.py` (owner: brain) on :8000, prefix /api:
  GET /api/overview -> {services:[{name,status,latency_p95_ms,error_rate,cpu,rss_mb,version,replicas,deps:[..]}],
  active_incidents:int, mttr_s, mode}
  GET /api/topology -> {nodes:[{id,status}],edges:[{from,to}]}
  GET /api/metrics?svc=&name=&since= -> [{ts,value}]
  GET /api/incidents?status= -> [incident]; GET /api/incidents/{id} -> incident + rca + actions + timeline
  POST /api/actions/{id}/approve {by}; POST /api/actions/{id}/reject {by,reason}
  POST /api/chaos {svc,fault,duration_s} (proxies to chaos)
  GET/POST /api/mode {mode}; POST /api/killswitch
  GET /api/kb; GET /api/report/{incident_id} (markdown)
  GET /api/events (SSE stream of {type: anomaly|incident|action|timeline|metric, data})
  POST /api/ask {question} -> {answer, evidence} (ops chat over live state)
  Static dashboard served at / from `dashboard/dist`.
- `dashboard/` (owner: ui): Vite + React + TypeScript, builds to dashboard/dist. Mock mode when API absent.
- `eval/` (owner: eval): scenario suite + scorer; docs/ (owner: eval).
- `deploy/` Dockerfile (all-in-one, supervisor runs services+sentinel), Cloud Run service yaml, deploy.sh.
- `Makefile`: `make dev`, `make test`, `make demo` (inject a fault and watch self-heal), `make eval`.
