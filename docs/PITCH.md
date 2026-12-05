# Pitch: 5-minute demo script and slide outline

## Slide outline (8 slides)

1. Title: "Sentinel: operations that heal themselves, safely." TRIVORA 2026, TRV/02. Team name, and the
   repo and live URL.
2. Problem: an outage costs money every minute. Most of the MTTR is spent finding the cause, not fixing it.
   Small teams have no SRE rotation.
3. Solution: the loop Observe, Detect, Correlate, Investigate (GenAI), Plan, Gate (human), Execute, Verify,
   Learn. Use the self-healing diagram from ARCHITECTURE.md.
4. Live demo (see the script below).
5. AI that you can trust: evidence-cited RCA, strict JSON, a rule fallback, a fixed runbook catalogue, a
   policy engine, a kill switch, and a prompt-injection defence. Add the grounding judge numbers.
6. Results: the table from eval/RESULTS.md, showing MTTD, MTTR, RCA accuracy, correct actions, 0 unsafe
   actions, the false-positive rate, and LLM vs fallback.
7. Cloud and scale: the Cloud Run all-in-one container, CloudRunExecutor (real revision rollback), and the
   cost decisions (statistics on the hot path, the LLM once per incident).
8. Impact and business: the downtime cost model, users, and the pricing sketch (BUSINESS.md). What is next:
   OpenTelemetry, Kubernetes, and approvals in Slack and PagerDuty.

## 5-minute demo script

Setup before going on stage: `make dev` is running, the dashboard is open at :8000 in autonomous mode, and
the topology is all green. A second terminal is ready.

| Time | Say | Do |
|---|---|---|
| 0:00 to 0:30 | "Every minute of downtime costs money, and most of an incident is spent finding the cause. Sentinel watches your system, finds the cause with GenAI, fixes it within a safety policy, and proves it is fixed." | Show slide 3 (the loop) |
| 0:30 to 1:00 | "This is a live 5-service shop: gateway, orders, payments, inventory and a database. There is real traffic, and Sentinel reads metrics and logs every 2 seconds." | Dashboard: topology, charts |
| 1:00 to 2:00 | "Let's crash inventory." | Click Chaos, then inventory, then crash. Point at the red node, the incident card, and the RCA with its cited evidence. Point at the automatic restart (low risk), then verification, then resolved, with the MTTR shown |
| 2:00 to 3:15 | "A bad deploy rolls back on its own. A database restart is critical, so Sentinel asks first." | Inject bad_deploy on payments and show the automatic rollback (medium risk). Then inject db_pool_exhaustion on dbproxy. Show the RCA, the approval card and its reason ("stateful: data-loss risk"), then click Approve. Show the recovery and the postmortem |
| 3:15 to 3:45 | "It does not panic on normal traffic, and it cannot be talked into anything." | Show the kill switch and observe mode, and mention the prompt-injection probe from the eval |
| 3:45 to 4:30 | "We measured it." | Slide 6: the eval numbers, read honestly, including what failed |
| 4:30 to 5:00 | "It runs on Cloud Run for a fraction of a cent per incident in model cost. For small teams this is an SRE on call 24x7." | Slides 7 and 8 |

## Backup plan

- If the LLM endpoint is slow or down, the RCA badge shows "fallback", and the demo still completes. Say so,
  because it is a feature.
- If the live cloud URL fails, run the same demo locally with `make dev`.
- Pre-recorded GIF: `docs/media/demo.gif`.

## Likely judge questions

- What if the LLM is wrong? It can only choose from a fixed runbook catalogue. Risky actions need a human,
  the Verifier catches failed fixes, and the eval measures RCA accuracy.
- How do you avoid hallucinated evidence? A deterministic judge checks each citation against the telemetry
  store. See the grounding rate in RESULTS.md.
- How does it scale? The loops are separated by the store, statistical detection costs O(1) per sample, and
  the LLM is called once per incident. See ARCHITECTURE.md.
- What did you build during the event? All of this repository and ArcMate. The arc-harness engine predates
  the event and is disclosed in DISCLOSURE.md.
