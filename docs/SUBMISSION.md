# Submission checklist (TRIVORA 2026, TRV/02 Project Sentinel)

Status key: [x] done and verified on `main`, [ ] pending.

## Required outcome (from the brief)

| Deliverable | Where | Status |
|---|---|---|
| Deployed prototype | [sentinel-529734450503.asia-south1.run.app](https://sentinel-529734450503.asia-south1.run.app) (Cloud Run, asia-south1, ArcMate backend; deploy steps: `deploy/cloudrun.sh`). Key scenarios measured against it: eval/cloud/RESULTS_cloud.md | [x] |
| Working project, runs locally | `make dev`, see docs/DEMO.md | [x] |
| Source repository | https://github.com/sabarisv15/project-sentinel | [x] |
| Architecture documentation | docs/ARCHITECTURE.md (components, data flow, self-healing loop, cloud, reliability, scaling, cost, failure handling) | [x] |
| Reproducible demonstration | docs/DEMO.md, `make demo`, `make eval` (the full suite reproduces eval/RESULTS.md) | [x] |
| Documentation | README.md, docs/ | [x] |

## AI requirement: "meaningful use of generative AI with clear evaluation and responsible handling of data"

| Item | Where | Status |
|---|---|---|
| GenAI RCA with evidence citations, strict JSON, and a fallback | sentinel/agents/, sentinel/llm.py, docs/AI.md | [x] |
| Multi-agent investigation (ArcMate teammates; default on Cloud Run) | sentinel/agents/arcmate_backend.py, sentinel/teammates.py, arcmate/ | [x] |
| Clear evaluation | eval/ (14 scenarios), eval/RESULTS.md, eval/cloud/RESULTS_cloud.md, eval/README.md | [x] |
| RCA grounding judge and prompt-injection probe | eval/judge.py, eval/llm_compare.py | [x] |
| Responsible handling of data | docs/AI.md (data handling), docs/DISCLOSURE.md | [x] |

## Cloud requirement: "deploy a functional component to cloud infrastructure and explain reliability, cost, and scaling decisions"

| Item | Where | Status |
|---|---|---|
| Dockerfile, Cloud Run service YAML, deploy script | deploy/ | [x] |
| CloudRunExecutor (revision rollback, max-instances) | sentinel/executor.py | [x] |
| Reliability, cost and scaling explained | docs/ARCHITECTURE.md | [x] |

## Problem-statement features

| Feature | Where | Status |
|---|---|---|
| Infrastructure monitoring | sentinel/collector.py | [x] |
| Anomaly detection and prediction | sentinel/detect.py | [x] |
| Correlation and RCA | sentinel/correlate.py, sentinel/agents/ | [x] |
| Autonomous response with human approval for sensitive operations | sentinel/policy.yaml, docs/POLICY.md, approval queue in the dashboard | [x] |
| Recovery verification | Verifier agent | [x] |
| Dashboard | dashboard/ | [x] |
| Postmortems and KB | /api/report/{id}, /api/kb | [x] |

## Rules

| Rule | Where | Status |
|---|---|---|
| Built during the event | git history (all commits on 5 to 6 December 2026) | [x] |
| Disclose existing components and third-party tools | docs/DISCLOSURE.md (arc-harness predates the event) | [x] |
| Respect data privacy | Synthetic data only; docs/AI.md | [x] |

## Rubric coverage (100 points)

| Criterion | Points | Evidence |
|---|---|---|
| Innovation | 20 | A fleet of ArcMate teammates that each own a monitoring job (routing, consults, onboarding interview), on a closed loop: evidence-grounded GenAI RCA, policy-gated safe actions and plans, verification, KB learning |
| Technical implementation | 20 | Tests (`make test`), eval suite, architecture doc |
| AI usage | 15 | docs/AI.md, LLM-vs-fallback comparison, grounding judge |
| Cloud scalability | 15 | Cloud Run deployment, CloudRunExecutor, scaling and cost section |
| Impact | 15 | docs/BUSINESS.md, MTTD and MTTR numbers in eval/RESULTS.md |
| UX | 5 | Dashboard: topology, approval queue, timeline, ops chat |
| Business potential | 5 | docs/BUSINESS.md (users, cost model, per-teammate pricing) |
| Presentation | 5 | docs/PITCH.md (slides and a 5-minute script), screenshots in docs/screenshots |
