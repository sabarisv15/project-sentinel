# Sentinel Teammates API

A company workspace runs a fleet of ArcMate teammates. Each one owns a monitoring job: a scope (services and
signals), an autonomy level and a schedule of proactive checks. Incidents are routed to the teammate whose scope
fits best (the owner, who leads), and teammates whose services sit in the blast radius are consulted. Each teammate
talks to its own ArcMate session. Every action still goes through Sentinel's policy and approval layer, and
teammates never receive the admin token.

Writes (POST/PATCH/DELETE) need `X-Sentinel-Token` when `SENTINEL_ADMIN_TOKEN` is set.

## Objects

### Teammate
```json
{
  "id": "payments-oncall",              // slug; generated from name on create if omitted
  "name": "Payments On-call",
  "role": "On-call SRE for the payments service",
  "avatar": "PO",                        // 1-2 letters (or emoji/url); UI decides how to render
  "color": "#7c3aed",
  "scope": {
    "services": ["payments"],            // ["*"] = all services
    "signals": ["*"],                    // subset of SIGNALS below, or ["*"]
    "incidents": true                    // false = never leads/consults on incidents (recommendation-only analyst)
  },
  "autonomy": "auto-low-risk",           // observe | propose | auto-low-risk
  "schedule": [                          // proactive jobs
    {"job": "predictive", "every_s": 600, "last_run": 1796492000.0, "next_run": 1796492600.0}
  ],
  "instructions": "free text appended to the teammate's ArcMate brief",
  "created_by": "seed",                  // "seed" | "operator" | ...
  "enabled": true,
  "paused": false,
  "created_ts": 1796490000.0,
  "updated_ts": 1796490000.0,

  // computed, present on GET responses:
  "status": "idle",                      // idle | investigating | waiting_approval | paused | disabled
  "current_task": null,                  // or {"kind": "investigating"|"consulting"|"chat"|"job", "incident_id": 3,
                                         //     "job": "predictive", "text": "Investigating incident 3", "since": ts}
  "stats": {
    "incidents_handled": 4,              // as owner
    "consults": 2,
    "open_incidents": 1,
    "mttr_s": 81.5,                      // mean (closed_ts - opened_ts) over resolved incidents it owned, null if none
    "success_rate": 0.75,                // resolved / closed owned incidents, null if none closed
    "insights": 6,
    "spend": {"tokens_in": 210000, "tokens_out": 7000, "usd": 0.021, "estimated": true}
  }
}
```
SIGNALS: `latency, errors, resources, pool, availability, deploys, logs, cost, capacity`.
JOBS: `predictive` (forecast threshold breaches), `health` (degradation with no open incident), `cost`
(right-sizing / idle replicas), `digest` (ops digest of the period).

### Activity
```json
{"id": 41, "teammate_id": "payments-oncall", "ts": 1796492035.1, "kind": "rca",
 "incident_id": 3, "text": "RCA: memory_leak on payments (confidence 0.9)", "data": {}}
```
kinds: `assigned, consult, investigating, finding, rca, action_proposed, handoff, fallback, insight, message,
reply, paused, resumed, created, updated, error`.

### Insight
```json
{"id": 7, "teammate_id": "cost-analyst", "ts": 1796492035.1, "kind": "cost",       // predictive|health|cost|digest
 "severity": "info",                                                                 // info | warn | crit
 "title": "orders is over-provisioned", "text": "scale orders 3->2: idle (cpu 9%, p95 120ms) ~33% saving",
 "incident_id": null, "source": "rules", "data": {"svc": "orders", "replicas": 3}}    // source: rules | arcmate
```

### Assignment (per incident)
```json
{"incident_id": 3, "owner": {"teammate_id": "payments-oncall", "name": "Payments On-call", "score": 14.0,
 "reasons": ["root service payments in scope", "signals errors, resources in scope"]},
 "consults": [{"teammate_id": "edge-orders", "name": "Edge & Orders Guardian",
               "reasons": ["orders depends on payments (blast radius)"], "status": "done"}]}
```

## Endpoints

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/teammates` | | `{"teammates": [Teammate...]}` |
| POST | `/api/teammates` | Teammate fields (`name` required) | Teammate (201) |
| GET | `/api/teammates/{id}` | `?activity=20` | Teammate + `"activity": [Activity...]` (newest first) + `"incidents": [{"incident_id", "role", "title", "status", "severity", "opened_ts", "closed_ts"}]` + `"insights": [Insight...]` (last 10) |
| PATCH | `/api/teammates/{id}` | any subset of name, role, avatar, color, scope, autonomy, schedule, instructions, enabled | Teammate |
| DELETE | `/api/teammates/{id}` | | `{"deleted": id}` |
| POST | `/api/teammates/{id}/message` | `{"text": "..."}` | `{"teammate_id", "reply", "evidence": [], "source": "arcmate"|"builtin", "ts"}` (blocks up to ~60 s; a newer message interrupts a running one) |
| POST | `/api/teammates/{id}/interrupt` | | `{"interrupted": true}` |
| POST | `/api/teammates/{id}/pause` | | Teammate (status `paused`; skipped by routing and schedule) |
| POST | `/api/teammates/{id}/resume` | | Teammate |
| POST | `/api/teammates/{id}/run` | `{"job": "predictive"|"health"|"cost"|"digest", "llm": false}` | `{"insights": [Insight...]}` (llm=true asks the teammate's ArcMate session to write it, ~30-60 s) |
| GET | `/api/teammates/{id}/activity` | `?limit=50&after=<activity id>` | `{"activity": [Activity...]}` (oldest first when `after` given, else newest first) |
| GET | `/api/insights` | `?teammate=&kind=&limit=50` | `{"insights": [Insight...]}` newest first |
| GET | `/api/incidents/{iid}/assignment` | | Assignment (404 if none) |

Live updates: the existing event bus publishes `{"type": "teammate", "data": {"teammate_id", "activity": Activity}}`
and `{"type": "insight", "data": Insight}` on the same WebSocket/SSE stream as incidents and timeline.
Incident timelines also get entries with actor `teammate:<id>` (assigned, consult, findings).

## Seeded teammates

| id | name | scope | autonomy | schedule |
|---|---|---|---|---|
| payments-oncall | Payments On-call | payments; all signals | auto-low-risk | predictive 10 min, health 5 min |
| edge-orders | Edge & Orders Guardian | gateway, orders; latency, errors, availability, logs | auto-low-risk | predictive 10 min, health 5 min |
| db-guardian | Database Guardian | dbproxy, inventory; pool, latency, resources, errors | propose | predictive 10 min |
| release-guard | Release Guard | all services; deploys, errors | propose | health 5 min |
| cost-analyst | Cost & Capacity Analyst | all services; cost, capacity, resources (no incidents) | observe | cost hourly, predictive 10 min, digest daily |

## Routing rules
- Score per enabled, unpaused teammate with `scope.incidents`: root service in scope +10 (+3 for a `*` scope),
  other incident services +2 each, +1 per anomaly signal in scope, +12 for a teammate with `deploys` when
  a deploy hit an incident service in the incident window. The highest score leads. Ties go to the more specific scope.
- Consults (max 2): teammates whose explicit services are in the incident's services or are 1-hop
  dependency neighbours of the root service (topology), and that aren't already covered by the owner's scope.
- Autonomy is enforced server-side on the owner's proposals: `observe` turns every proposal into a recommendation
  (status `proposed`, never executed); `propose` turns would-be auto-executes into `pending_approval`;
  `auto-low-risk` follows the normal policy (low risk auto-executes in autonomous mode).
