# Submission checklist (TRIVORA 2026, TRV/02 Project Sentinel)

Status key: [x] done and verified on `main`, [ ] pending.

## Required outcome (from the brief)

| Deliverable | Where | Status |
|---|---|---|
| Deployed prototype | Cloud Run URL in README.md (deploy steps: `deploy/deploy.sh`) | [ ] |
| Working project, runs locally | `make dev`, see docs/DEMO.md | [ ] |
| Source repository | https://github.com/sabarisv15/project-sentinel | [x] |
| Architecture documentation | docs/ARCHITECTURE.md (components, data flow, self-healing loop, cloud, reliability, scaling, cost, failure handling) | [x] |
| Reproducible demonstration | docs/DEMO.md, `make demo`, demo GIF placeholder `docs/media/demo.gif` | [ ] |
| Documentation | README.md, docs/ | [x] |

## AI requirement: "meaningful use of generative AI with clear evaluation and responsible handling of data"

| Item | Where | Status |
|---|---|---|
| GenAI RCA with evidence citations, strict JSON, and a fallback | sentinel/agents/, sentinel/llm.py, docs/AI.md | [ ] |
| Optional multi-agent investigation (ArcMate) | sentinel/agents/arcmate_backend.py, arcmate/ | [ ] |
| Clear evaluation | eval/ (12 scenarios), eval/RESULTS.md, eval/README.md | [ ] |
| RCA grounding judge and prompt-injection probe | eval/judge.py, eval/llm_compare.py | [x] |
| Responsible handling of data | docs/AI.md (data handling), docs/DISCLOSURE.md | [x] |

## Cloud requirement: "deploy a functional component to cloud infrastructure and explain reliability, cost, and scaling decisions"

| Item | Where | Status |
|---|---|---|
| Dockerfile, Cloud Run service YAML, deploy script | deploy/ | [ ] |
| CloudRunExecutor (revision rollback, max-instances) | sentinel/executor.py | [ ] |
| Reliability, cost and scaling explained | docs/ARCHITECTURE.md | [x] |

## Problem-statement features

| Feature | Where | Status |
|---|---|---|
| Infrastructure monitoring | sentinel/collector.py | [ ] |
| Anomaly detection and prediction | sentinel/detect.py | [ ] |
| Correlation and RCA | sentinel/correlate.py, sentinel/agents/ | [ ] |
| Autonomous response with human approval for sensitive operations | sentinel/policy.yaml, approval queue in the dashboard | [ ] |
| Recovery verification | Verifier agent | [ ] |
| Dashboard | dashboard/ | [ ] |
| Postmortems and KB | /api/report/{id}, /api/kb | [ ] |

## Rules

| Rule | Where | Status |
|---|---|---|
| Built during the event | git history (all commits on 5 to 6 December 2026) | [x] |
| Disclose existing components and third-party tools | docs/DISCLOSURE.md (arc-harness predates the event) | [x] |
| Respect data privacy | Synthetic data only; docs/AI.md | [x] |

## Rubric coverage (100 points)

| Criterion | Points | Evidence |
|---|---|---|
| Innovation | 20 | A closed loop: evidence-grounded GenAI RCA, a policy-gated runbook, verification, KB learning, and the optional ArcMate multi-agent investigation |
| Technical implementation | 20 | Tests (`make test`), eval suite, architecture doc |
| AI usage | 15 | docs/AI.md, LLM-vs-fallback comparison, grounding judge |
| Cloud scalability | 15 | Cloud Run deployment, CloudRunExecutor, scaling and cost section |
| Impact | 15 | docs/BUSINESS.md, MTTD and MTTR numbers in eval/RESULTS.md |
| UX | 5 | Dashboard: topology, approval queue, timeline, ops chat |
| Business potential | 5 | docs/BUSINESS.md (users, cost model, pricing) |
| Presentation | 5 | docs/PITCH.md (slides and a 5-minute script), demo GIF |
