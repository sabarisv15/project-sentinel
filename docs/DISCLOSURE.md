# Disclosure: third-party components, pre-existing work and AI tools

The hackathon rules ask us to build during the event, disclose existing components and third-party tools,
and respect data privacy. This file lists everything that was not written in this repository during the
event (5 December 2026, 09:00 IST to 6 December 2026, 09:00 IST).

## Pre-existing work by the team

In short: the arc-harness engine (the Rust agent loop) predates the event. ArcMate and all of Sentinel were
built inside the hackathon window.

| Component | What it is | Origin and license | How Sentinel uses it |
|---|---|---|---|
| arc-harness | A Rust agent harness: a tool-using LLM loop with sandboxed bash, file tools, web, skills, subagents, context compaction, an approvals gate and trajectories | The owner's own project, [github.com/sabarisv15/arc-harness](https://github.com/sabarisv15/arc-harness), Apache-2.0. First commit 2026-11-01, before the hackathon | The ArcMate agent backend (`SENTINEL_AGENT_BACKEND=arcmate`, the default on Cloud Run). We use the prebuilt Linux binary from public release `rc-2-925cda3` (fetched by `scripts/fetch_arc.sh`; earlier development used draft `rc-1-79274b0`, arc-harness 0.1.0). It is the same engine; rc-2 adds the approval gate, steering, liveness checks and USD spend tracking. We use its harness engine and its `arcmate serve` HTTP API |

Built during the event:

- ArcMate, the always-on coworker and multi-agent layer in the arc-harness repo (`harness/src/arcmate`:
  sessions, a team of helper agents, plans, memory, a model gateway with spend caps, and the serve API).
  Its first commit was on 2026-12-05 at 15:31 IST.
- All of this repository, including the Sentinel-specific ArcMate integration: `sentinel/cli.py`
  (`sentinelctl`), `arcmate/sentinel.yaml`, `arcmate/skills/sentinel-oncall/SKILL.md` and
  `sentinel/agents/arcmate_backend.py`, the loopback agent gateway (allowlisted endpoints) and
  `arcmate/harness.sentinel.yaml`.

Sentinel runs fully without arc-harness or ArcMate. Locally the default backend is the built-in agents
(`SENTINEL_AGENT_BACKEND=builtin`). If ArcMate times out or returns an invalid RCA, the engine falls back
to the built-in agents and records an "engine fallback" timeline entry.

## Third-party libraries

Python (pinned in `requirements.txt`):

| Library | Purpose | License |
|---|---|---|
| FastAPI | HTTP API for Sentinel and the demo services | MIT |
| Uvicorn | ASGI server | BSD-3-Clause |
| httpx | HTTP client (collector, executor, LLM client, eval) | BSD-3-Clause |
| Pydantic v2 | Validation of LLM output and API models | MIT |
| PyYAML | Loading the policy and config files | MIT |
| pytest | Tests | MIT |
| google-auth, requests | Cloud Run Admin API calls in `CloudRunExecutor` | Apache-2.0 |
| sqlite3, statistics, threading (stdlib) | Store, detection, loops | PSF |

Dashboard (pinned in `dashboard/package.json` and the lockfile):

| Library | Purpose | License |
|---|---|---|
| React, React DOM 18.3.1 | UI | MIT |
| Recharts 2.15.0 | Metric charts | MIT |
| Vite 5.4.11, @vitejs/plugin-react 4.3.4 | Build tool | MIT |
| TypeScript 5.6.3, @types/react, @types/react-dom | Language and types | Apache-2.0 / MIT |
| Vitest 2.1.8 | Dashboard unit tests | MIT |

The full dependency tree is in `dashboard/package-lock.json`.

Docs: the diagrams are [Mermaid](https://mermaid.js.org/), which GitHub renders.

## External APIs and services

| Service | Use | Data sent |
|---|---|---|
| Alibaba Cloud Model Studio, Qwen 3.8 Flash (`qwen3.8-flash`) through its Anthropic Messages-compatible endpoint | RCA, postmortems, ops chat, and the optional ArcMate agents | Bounded telemetry excerpts from the synthetic demo system (metric summaries, truncated log lines, topology). No PII or secrets |
| Google Cloud Run, Artifact Registry and Cloud Build | Cloud deployment, plus the target of `CloudRunExecutor` | Container image, and the logs on stdout |

## Models

- Qwen 3.8 Flash (Alibaba): the only model used at runtime by default.
- Optional, off by default: Claude Sonnet through the ArcMate gateway, if an operator configures it. We did
  not use it in the evaluation runs.
- No model was trained or fine-tuned. Anomaly detection is statistical.

## AI tools used during development

- Perplexity Computer, an agentic assistant whose orchestrator and worker agents run on Anthropic Claude
  models, was used to plan, write code, write tests and write documentation in this repository. The work was
  split across agents (infrastructure, brain, dashboard, eval and docs). Commits carry the trailer
  `Co-authored-by: Perplexity <noreply@perplexity.ai>`.
- arc-harness and ArcMate (above) were developed by the owner and are also used at runtime.
- The team reviewed and integrated all generated code. The tests and the eval suite in this repo are the
  evidence that it works.

## Data and privacy

- All business data in the demo services (orders, payments, inventory) is synthetic.
- No user data is collected. The dashboard has no analytics or trackers.
- Credentials are read from the environment or injected by a proxy, and they are never committed.
