# Sentinel action policy

Owner decision: Sentinel acts on its own and waits for a human only in critical cases.
The policy lives in `sentinel/policy.yaml` and is enforced by `sentinel/safeguards.py`. Every action an agent
proposes goes through it, whether the agent is the built-in Remediator, ArcMate via `POST /api/actions/propose`,
or the CLI.

## Modes

| Mode | What runs automatically |
|---|---|
| `autonomous` (default) | Low and medium risk. Critical waits for a human |
| `assist` | Nothing. Every action waits for a human |
| `observe` | Nothing. Actions are recorded as recommendations only |

## Risk tiers in autonomous mode

| Action | Tier | Runs automatically? |
|---|---|---|
| Restart a stateless service (gateway, orders, payments, inventory) | low | Yes |
| Cache flush (`clear_cache`) | low | Yes |
| Scale within the cap (up to `max_auto_replicas`, default 4) | low | Yes |
| Remove a circuit breaker (`unisolate`) | low | Yes |
| Config change (bounded keys), feature flag, load shedding, circuit break, queue clear | low | Yes |
| Roll back a deploy | medium | Yes |
| Resize the DB pool, drain, traffic shift | medium | Yes (resize_pool and set_config are exempt from the stateful rule, capped at medium) |
| Remediation plan | max of its steps | Each step is evaluated by the policy |
| Unknown action kind | critical | No, a human approves |
| Circuit-break / isolate a dependency | medium | Yes |
| Restart, failover or rollback of a stateful service (dbproxy / DB) | critical | No, a human approves |
| Scaling beyond the cap, or adding more than USD 0.25/h of capacity | critical | No, a human approves |
| An action touching more than one service at once | critical | No, a human approves |
| Isolating a service whose blast radius exceeds 3 services | critical | No, a human approves |
| Any action after 2 or more failed recovery attempts on the incident | critical | No, a human approves |
| Any action when the RCA confidence is below 0.6, or there is no RCA | critical | No, a human approves |

Each pending approval records why it needs a human. The reason is stored in `action.approval_reason` (with
`approval_required: true`), shown in the timeline ("Waiting for human approval of ... : <reason>") and returned by
`POST /api/actions/propose`. Only critical actions should be labelled "Waiting on you" in the dashboard.

## Safeguards on every automatic action

| Safeguard | How it works |
|---|---|
| Dry run | Pre-checks run before execution, such as whether a previous version exists or the replica count is valid. A failed dry run blocks the action |
| Pre-action snapshot | Version, previous version, replicas and the latest metrics are stored in `action.params.snapshot` right before execution |
| Post-action verification | The Verifier needs 3 consecutive healthy samples within 40 s |
| Auto-revert or escalate | If verification fails, a reversible action is reverted: `scale` goes back to the snapshot replica count and `isolate` is undone with `unisolate`. Then the next runbook option is tried. After 2 failures, the next action becomes critical (human). After 3 attempts the incident escalates |
| Rate limits | Up to 6 actions per service and 30 overall per 10 minutes |
| Kill switch | `POST /api/killswitch` blocks everything at once, including approved and pending actions |
| Audit trail | Every proposal, approval, rejection, execution and revert is written to `/api/audit` and the incident timeline |
| Defence in depth | The executor refuses medium-risk actions that have no recorded approver, and critical actions unless a human approved them |

## Configuration

Everything is in `sentinel/policy.yaml`, and these environment variables override it:

| Variable | Effect | Default |
|---|---|---|
| `SENTINEL_MODE` | observe / assist / autonomous | autonomous |
| `SENTINEL_AUTO_RISKS` | Tiers that run automatically in autonomous mode, for example `low` | `low,medium` |
| `SENTINEL_RISK_<KIND>` | Base tier per action kind, for example `SENTINEL_RISK_ROLLBACK=critical` | see table |
| `SENTINEL_MAX_AUTO_REPLICAS` | Scaling cap | 4 |
| `SENTINEL_MAX_ADDED_COST` | Max extra USD/h a scale-up may add automatically | 0.25 |
| `SENTINEL_MIN_CONFIDENCE` | Minimum RCA confidence for automatic action | 0.6 |
| `SENTINEL_MAX_FAILED_ATTEMPTS` | Failed attempts after which a human is required | 2 |
| `SENTINEL_RATE_PER_SVC`, `SENTINEL_RATE_GLOBAL`, `SENTINEL_RATE_WINDOW_S` | Rate limits | 6, 30, 600 |
| `SENTINEL_KILLSWITCH=1` | Start with the kill switch engaged | off |

Critical actions can never be configured to run automatically.
