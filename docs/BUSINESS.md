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

## Pricing sketch: pay per ArcMate teammate

The product is a company staffed by ArcMates: customers hire teammates the way they hire on-call staff, and
each teammate keeps an auditable chat log of every error it handled and every action it took. Onboarding a
new teammate took 20.1 s on our Cloud Run deployment, so adding a seat is self-serve.

Sentinel is sold the way a company staffs on-call: you "hire" ArcMate teammates, and each one owns a
monitoring job with its own scope, schedule, autonomy level and brief. Every incident is routed to the
teammate that owns the root-cause service, and teammates whose scope is impacted are consulted.
Every action still goes through the same policy and approval layer, whatever the teammate.

| Teammate (example) | Owns | Typical job |
|---|---|---|
| Payments On-call | payments | Checkout errors and latency, payment-path incidents |
| Edge & Orders Guardian | gateway, orders | User-facing errors and latency at the edge |
| Database Guardian | dbproxy (stateful), inventory | Pool saturation and data-tier health; any action on the database needs a human |
| Release Guard | all services, deploy events | Bad deploys and rollback proposals |
| Cost & Capacity Analyst | all services | Proactive capacity and cost insights (traffic trends, over-provisioning) |

| Plan | Price | Includes |
|---|---|---|
| Community | Free, self-hosted | Detection, built-in agents with the rule-based fallback, observe and assist modes, 1 teammate |
| Team | About USD 29 per teammate per month (up to 10 services per teammate) | LLM RCA, autonomous low-risk runbooks, approvals in the dashboard, postmortems, KB, routing and consults |
| Business | About USD 79 per teammate per month | Cloud Run, Kubernetes and VM executors, SSO, audit export, custom runbooks and policies, predictive and cost insights, priority support |

Why per teammate: buyers already think in on-call headcount, so the comparison is "a teammate for USD 29 to 79
a month versus a share of a 24x7 SRE rotation". A team of 5 teammates on the Business plan costs about USD
400 a month; one prevented hour of checkout downtime (see the cost model above) usually pays for it.

Unit economics: the built-in investigator calls the LLM about once per incident with a bounded context of a
few thousand tokens, which is a small fraction of a cent per incident with a flash-class model. ArcMate
multi-agent investigations use more tokens (several analyst agents and tool calls), and the ArcMate model
gateway caps spend per session, so the per-teammate price covers the inference cost with room to spare.
Hosting, not inference, drives gross margin.

## Go-to-market

1. An open-source core for developers and colleges, with `make demo` as the hook.
2. Integrations next: Prometheus and OpenTelemetry ingestion, Slack and PagerDuty approvals, and Kubernetes
   and Cloud Run executors.
3. Land with observe mode on one service, and expand when the scorecard shows MTTR going down.

## Competitive landscape

Observability platforms (Datadog, Grafana, New Relic) detect and show problems, and AIOps add-ons correlate
alerts. Sentinel closes the loop: it diagnoses with cited evidence, acts within a policy, verifies the fix,
and learns from it. It is also small enough to self-host.
