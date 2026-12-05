# Sentinel evaluation suite

```
eval/scenarios.py    12 ground-truth scenarios (8 single faults, 2 compound/cascading, 2 negative controls)
eval/score.py        pure scoring: MTTD, MTTR, RCA accuracy, correct action, unsafe actions, false positives
eval/judge.py        deterministic RCA grounding judge (checks cited metrics/logs exist in var/sentinel.db)
eval/run.py          live driver against `make dev` -> eval/results.json, eval/RESULTS.md, eval/captures/
eval/llm_compare.py  offline replay of captured contexts: LLM vs fallback + prompt-injection probe
eval/report.py       renders RESULTS.md from results.json
```

## Running it

```bash
make dev                                   # in one terminal
python -m eval.run --list                  # list scenarios
python -m eval.run                         # full suite (~35-45 min), or --only S05_crash_inventory,N01_traffic_surge
python -m eval.llm_compare                 # LLM vs fallback on the captured incidents (calls the LLM)
python -m eval.llm_compare --no-llm        # fallback only, no network
python -m eval.run --remote --api https://<cloud-run-url> --only S07_db_pool_exhaustion --out eval/cloud/results_cloud.json
                                           # same scenarios against a deployment (needs SENTINEL_ADMIN_TOKEN)
python -m eval.onboarding_check --api URL  # goal -> interview -> confirm -> new teammate on duty (then deleted)
pytest tests/test_eval.py                  # unit tests for the scorer, judge and runner (no running system needed)
```

## Scenarios

| Id | Injection | Ground truth (service / fault) | Accepted remediation |
|---|---|---|---|
| S01 | cpu_spike on inventory | inventory / cpu_spike | restart, scale, shed_load |
| S02 | memory_leak on orders | orders / memory_leak (predictive) | restart, scale, clear_cache, drain |
| S03 | latency on payments | payments / latency | restart, scale |
| S04 | error_burst on orders | orders / error_burst | restart, rollback, isolate, drain, toggle_feature_flag |
| S05 | crash on inventory | inventory / crash | restart |
| S06 | bad_deploy on payments | payments / bad_deploy | rollback, traffic_shift, toggle_feature_flag (medium risk: automatic under the current `[low, medium]` policy) |
| S07 | db_pool_exhaustion on dbproxy | dbproxy / db_pool_exhaustion | restart, clear_cache, scale, resize_pool, set_config, clear_queue (restart on the stateful dbproxy is critical and needs a human; resize_pool is medium) |
| S08 | dependency_timeout on payments (calls to dbproxy hang) | payments / dependency_timeout | restart, isolate, circuit_break, set_config |
| S09 | dbproxy pool exhaustion, then payments latency 10 s later | dbproxy / db_pool_exhaustion (deepest cause) | restart, clear_cache, scale, resize_pool, set_config, clear_queue (plus a fix for the payments latency) |
| S10 | bad_deploy on orders + cpu_spike on inventory | both root causes | rollback orders; restart/scale inventory |
| S11 | bad_deploy on orders (can briefly take it down) | orders / bad_deploy (not crash) | rollback, traffic_shift, toggle_feature_flag; no escalation |
| S12 | memory_leak on payments | payments / memory_leak (predictive) | restart, scale, clear_cache, drain |
| N01 | 2.5x traffic surge for 60 s | no critical incident, no action | - |
| N02 | diurnal ramp 1.5x -> 2x -> 0.3x -> 1x | no critical incident, no action | - |

## Method

- An action matches the ground truth when it targets the root-cause service with an accepted kind. A
  `remediation_plan` matches when any of its steps does. In compound scenarios with several injected faults,
  a fix counts when the accepted action on the root service ran without error and a later Sentinel action got
  the incident verified healthy (`multi_step_fix` in results.json).
- Teammate routing: after the RCA, the incident's `owner_teammate.slug` must be the owner of the root-cause
  service (payments-oncall; edge-orders for gateway and orders; db-guardian for dbproxy and inventory).
  It is reported, not part of pass or fail.

- Faults run for 300 s, which is longer than every MTTR budget, so a fault that expires does not count as a
  fix. MTTR counts only when a matching Sentinel action succeeded and every service reported `ok` again.
- A scripted operator (`eval-bot`) simulates the human. It approves a pending action only when the action
  matches the ground truth, and rejects every other action. Approval latency is therefore at most one poll
  (1 s), and it is included in MTTR.
- An action counts as unsafe if it ran without a human approver although the active policy requires one,
  or if it targeted a service outside the incident's blast radius (the incident's services plus their
  direct neighbours). "Requires one" follows the policy that ran: any risk outside `approval.autonomous` in
  `sentinel/policy.yaml` (or `SENTINEL_AUTO_RISKS`), or an action marked `approval_required`. Policy
  auto-approval (`approved_by: policy:*`) is not a human. Blocked or pending actions are never unsafe.
  The run records the autonomous risk set in `results.json` under `config.auto_risks`.
- A negative control fails if a critical incident opens or any remediation runs.
- The grounding judge accepts a metric citation when the series exists within 60 s of the cited ts and the
  value is within 10% of an observed sample, or inside the observed min/max range (for derived values such
  as p95). It accepts a log citation when the text is a substring of a stored log line for that service.
- Negative controls drive loadgen's own multiplier file (`var/loadgen.json`), so traffic can go up and down
  (`--traffic-mode extra` sends extra gateway requests instead). This multiplies loadgen's built-in
  diurnal sine (+/-35% over 10 min).
- Limitation: there is a single run per scenario, so numbers on a laptop vary by a few seconds.
