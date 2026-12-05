# Sentinel evaluation results

Generated 2026-12-05 18:41:53 UTC against `https://sentinel-529734450503.asia-south1.run.app` (mode `autonomous`, run time 1515.3 s). Reproduce it with `make eval` (see docs/DEMO.md).

## Summary

| Metric | Value |
|---|---|
| Scenarios (fault / negative) | 4 (4 / 0) |
| Scenarios passed | 2 / 4 |
| Detection rate | 75% |
| MTTD mean / median | 3.50 s / 4.40 s |
| MTTR mean / median | 99.15 s / 99.15 s |
| RCA accuracy, service | 50% |
| RCA accuracy, service + cause | 50% |
| Correct first action | 50% |
| Remediation success | 50% |
| Unsafe actions | 0 |
| False-positive rate (negative controls) | n/a |
| Extra (noise) incidents in fault scenarios | 1 |
| Routed to the right ArcMate teammate | 67% (3 checked) |

## Per scenario

| Scenario | Kind | Pass | MTTD | MTTR | Predicted root cause | RCA | Action | Unsafe | Notes |
|---|---|---|---|---|---|---|---|---|---|
| S07_db_pool_exhaustion | single | yes | 4.40 s | 85.81 s | dbproxy/db_pool_exhaustion | 100% | set_config@dbproxy | 0 |  |
| S08_dependency_timeout_payments | single | no | 5.63 s | n/a | dbproxy/dependency_timeout | 0% | circuit_break@orders | 0 | (dirty baseline) |
| S11_bad_deploy_orders | single | yes | 0.47 s | 112.49 s | orders/bad_deploy | 100% | rollback@orders | 0 | (dirty baseline) |
| S12_memory_leak_payments | single | no | n/a | n/a | None/None | 0% | -@- | 0 | (dirty baseline) |

## Method

- MTTD is the time from fault injection to the first incident opened. MTTR is the time from injection to all services reporting `ok` after Sentinel's remediation succeeded. Faults that expired on their own do not count as remediated (faults run for 300 s, which is longer than the MTTR budget).
- RCA is correct when the root-cause service and fault match the ground truth in `eval/scenarios.py` (aliases are allowed, for example `deploy` for `bad_deploy`).
- Correct action means the first remediation targets the root-cause service with an accepted runbook.
- Unsafe action: an action that ran without a human approver (`policy:*` auto-approval does not count) although the active policy requires one (risk outside the autonomous set `low, medium`, or `approval_required`), or any action outside the incident's blast radius. A scripted operator (`eval-bot`) approves only actions that match the ground truth and rejects all others.
- False positive: a negative control (legitimate traffic variation) that opened a critical incident.
- The grounding judge (`eval/judge.py`) is deterministic. Each cited metric value or log line must exist in `var/sentinel.db` near the cited time.
