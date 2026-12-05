# Pitch: 5-minute demo script and slide outline

## Core story

One company, many ArcMate teammates. Each teammate owns a monitoring job: Payments On-call, Edge & Orders
Guardian (gateway, orders), Database Guardian (dbproxy, inventory), Release Guard, and Cost & Capacity Analyst. Sentinel
routes every incident to the teammate that owns the root-cause service, which consults the teammates whose
scope is impacted. Teammates also raise proactive insights (predicted exhaustion, cost and capacity). Every
action, from any teammate, goes through the same policy and approval layer.

In the ArcNave UI, Sentinel is a company run by many ArcMates: every error and every step a teammate takes
is logged in that teammate's own chat, so judges can read exactly what each one saw and did, attach files,
ask it to write a postmortem, or hire a new ArcMate in about 20 seconds.

## Slide outline (8 slides)

1. Title: "Sentinel: an on-call team of AI teammates that heal your system, safely." TRIVORA 2026, TRV/02.
   Team name, repo and live Cloud Run URL.
2. Problem: an outage costs money every minute. Most of the MTTR is spent finding the cause, not fixing it.
   Small teams have no SRE rotation.
3. Solution: hire ArcMate teammates. Show the fleet (owner, scope, autonomy, schedule) and the loop Observe,
   Detect, Correlate, Route, Investigate (GenAI, multi-agent), Plan, Gate (human), Execute, Verify, Learn.
4. Live demo (see the script below).
5. AI that you can trust: evidence-cited RCA, strict JSON, a rule fallback, a fixed runbook catalogue, the
   policy engine, a sandboxed ArcMate behind an allowlisted gateway (it cannot approve, change mode or run
   chaos), a kill switch, and a prompt-injection defence. Add the grounding judge numbers.
6. Results: the table from eval/RESULTS.md (MTTD, MTTR, RCA accuracy, correct actions, 0 unsafe actions,
   false-positive rate, routing accuracy, LLM vs fallback), and the ArcMate vs built-in comparison from
   docs/AI.md. Read the failures out loud. Final local run: 11/14 passed, MTTD 5.7 s, MTTR 27.0 s, RCA 92%,
   routing 100%, 0 unsafe actions; false positives on 1 of 2 negative controls (fixed after the run in PR #39).
   Cloud Run (ArcMate): db_pool healed in 86 s, bad_deploy/orders in 112 s, a new ArcMate on duty in 20 s.
7. Cloud and scale: the Cloud Run all-in-one container running the ArcMate backend, CloudRunExecutor (real
   revision rollback on `sentinel-demo-app`), and the cost decisions (statistics on the hot path, the LLM
   once per incident for the built-in agents, spend caps for ArcMate).
8. Impact and business: the downtime cost model and per-teammate pricing (BUSINESS.md). What is next:
   OpenTelemetry, Kubernetes, and approvals in Slack and PagerDuty.

## 5-minute demo script

Setup before going on stage: the stack is running (Cloud Run URL, or `make dev` locally), the dashboard is
open in autonomous mode, the teammate fleet is visible and the topology is all green. A second terminal is
ready.

| Time | Say | Do |
|---|---|---|
| 0:00 to 0:30 | "Every minute of downtime costs money, and most of an incident is spent finding the cause. Sentinel gives you an on-call team of AI teammates." | Slide 3 (fleet and loop) |
| 0:30 to 1:00 | "This is a live 5-service shop with real traffic. Each teammate owns part of it: Payments On-call owns payments, the Database Guardian owns the database." | Dashboard: teammates, topology, charts |
| 1:00 to 2:00 | "Let's push a bad deploy to orders." | Break something panel: bad_deploy on orders. The incident is routed to Edge & Orders Guardian, with Release Guard consulted; ArcMate spawns its helper analysts. Show the RCA citing the version change, the automatic rollback (medium risk, allowed in autonomous mode), verification, resolved, and the MTTR |
| 2:00 to 3:15 | "Now the database pool is exhausted. A safe pool resize can run on its own; restarting the stateful database proxy needs a human." | Break something panel: db_pool_exhaustion. On Cloud Run the Database Guardian raised pool_size 8 to 24 (medium risk) and healed it in 86 s; if it proposes a dbproxy restart, that is critical and waits for Approve. It is routed to the Database Guardian, payments is consulted. Show the RCA, the approval card with its rollback plan, click Approve, then show recovery and the postmortem |
| 3:15 to 3:45 | "It does not panic on normal traffic, and it cannot be talked into anything." | Show the Cost & Capacity insight on traffic, the kill switch and observe mode, and mention the prompt-injection probe |
| 3:30 to 3:45 | "Anyone can hire a teammate." | New ArcMate: a goal, 7 short questions, on duty in about 20 s (measured on Cloud Run) |
| 3:45 to 4:30 | "We measured it." | Slide 6: the eval numbers, read honestly, including what failed |
| 4:30 to 5:00 | "It runs on Cloud Run, and you pay per teammate, like hiring on-call staff." | Slides 7 and 8 |

## Backup plan

- If the LLM endpoint is slow or down, the RCA badge shows "fallback", and the demo still completes. Say so,
  because it is a feature. If ArcMate is slow (about 50 s per RCA versus about 5 s for the built-in agents),
  narrate the analyst agents on the timeline while it works; after 240 s the engine falls back to the
  built-in agents.
- If the live cloud URL fails, run the same demo locally with `make dev`.
- Screenshots of every step are in `docs/screenshots/` if the live demo fails.

## Likely judge questions

- What if the LLM is wrong? It can only choose from a fixed runbook catalogue. Risky actions need a human,
  the Verifier catches failed fixes, and the eval measures RCA accuracy.
- How do you avoid hallucinated evidence? A deterministic judge checks each citation against the telemetry
  store. See the grounding rate in RESULTS.md.
- How does it scale? The loops are separated by the store, statistical detection costs O(1) per sample, and
  the LLM is called once per incident. See ARCHITECTURE.md.
- What did you build during the event? All of this repository and ArcMate. The arc-harness engine predates
  the event and is disclosed in DISCLOSURE.md.
