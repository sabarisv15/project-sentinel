# Impact and business case

## Who it is for

| User | Pain | What Sentinel gives them |
|---|---|---|
| On-call engineers at small and mid-size SaaS teams (5 to 50 engineers, no dedicated SRE team) | Pages at 3 AM, and 30 to 60 minutes of dashboard and log digging before anyone knows the cause | Detection in seconds, an evidence-cited RCA, and a one-click (or automatic) runbook |
| Platform and SRE leads | Alert fatigue, runbooks that are not followed, and postmortems that are never written | Correlated incidents instead of alert storms, policy-gated automation, and auto-generated postmortems |
| Engineering managers and CTOs | Downtime costs revenue and trust, but hiring a 24x7 SRE rotation is expensive | Lower MTTR, an audit trail, and a measurable reliability scorecard |
| Students and colleges running lab clusters | No ops expertise on hand | A safe "observe" or "assist" mode that teaches as it diagnoses |

## Downtime cost model

The cost of an incident is roughly:

\[ \text{cost} = \text{MTTR (hours)} \times \text{revenue per hour} \times \text{share of traffic affected} + \text{engineer hours} \times \text{loaded rate} \]

Example for a mid-size e-commerce SaaS with INR 2 crore (about USD 240k) of annual online revenue, so about
INR 2,300 per hour, and 2 user-facing incidents a week:

| | Manual on-call | With Sentinel |
|---|---|---|
| Time to detect | 5 to 15 min (until a customer or a threshold alert notices) | Seconds (see the MTTD in eval/RESULTS.md) |
| Time to diagnose | 20 to 45 min | Included in the time to detect, as the RCA is ready when the incident opens |
| Time to fix and verify | 10 to 20 min | 1 to 3 min, plus the approval time for risky actions |
| Typical MTTR | 45 to 60 min | Under 5 min for the faults in our suite |
| Engineer time per incident | 1 to 2 people x 1 hour | Review and approval, about 5 min |

At 100 incidents a year, cutting MTTR from about 50 minutes to about 5 minutes removes roughly 75 hours of
partial downtime and roughly 100 to 150 engineer-hours of firefighting. The bigger win is usually trust:
fewer checkout failures, and fewer SLA credits.

These are illustrative industry-style ranges, not customer data. The Sentinel numbers come from our own
eval suite on the demo system ([eval/RESULTS.md](../eval/RESULTS.md)).

## Why teams would trust it

- It starts in `observe` mode, moves to `assist`, and is promoted to `autonomous` only for low-risk runbooks.
  Trust grows with the track record shown in the KB and eval reports.
- Every RCA cites evidence, and the grounding judge checks it.
- A human always approves rollbacks, database actions and isolation.

## Pricing sketch

| Plan | Price | Includes |
|---|---|---|
| Community | Free, self-hosted | Detection, RCA with the rule-based fallback, observe and assist modes, single node |
| Team | About USD 15 per monitored service per month | LLM RCA, autonomous low-risk runbooks, approvals in Slack and the dashboard, postmortems, KB |
| Business | About USD 40 per service per month | Cloud Run, Kubernetes and VM executors, SSO, audit export, custom runbooks and policies, ArcMate multi-agent investigations |

Unit economics: the LLM is called about once per incident with a bounded context of a few thousand tokens.
With a flash-class model this costs a small fraction of a cent per incident, so gross margin is driven by
hosting, not by inference.

## Go-to-market

1. An open-source core for developers and colleges, with `make demo` as the hook.
2. Integrations next: Prometheus and OpenTelemetry ingestion, Slack and PagerDuty approvals, and Kubernetes
   and Cloud Run executors.
3. Land with observe mode on one service, and expand when the scorecard shows MTTR going down.

## Competitive landscape

Observability platforms (Datadog, Grafana, New Relic) detect and show problems, and AIOps add-ons correlate
alerts. Sentinel closes the loop: it diagnoses with cited evidence, acts within a policy, verifies the fix,
and learns from it. It is also small enough to self-host.
