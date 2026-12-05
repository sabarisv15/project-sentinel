# Reproducible demo walkthrough

This takes about 10 minutes on a laptop with Python 3.12. Node is only needed if you rebuild the dashboard. No Docker is needed.

## 1. Install

```bash
git clone https://github.com/sabarisv15/project-sentinel && cd project-sentinel
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# The dashboard build (dashboard/dist) is committed, and the API serves it at /.
# To rebuild it (needs Node 20+): make dashboard
```

Optional: turn on the LLM investigator (without it, the rule-based fallback is used):

```bash
export SENTINEL_LLM_BASE_URL=https://token-plan.ap-southeast-1.maas.aliyuncs.com/apps/anthropic
export SENTINEL_LLM_MODEL=qwen3.8-flash
export SENTINEL_LLM_API_KEY=<your key>
```

## 2. Start everything

```bash
make dev
# with an auth-injecting proxy around the only process that calls the LLM:
# make dev LLM_WRAP="<wrapper command> --"
```

This starts the supervisor, which runs dbproxy (:8105), inventory (:8104), payments (:8103), orders
(:8102), gateway (:8101), chaos (:8100), loadgen, the collector and the Sentinel API with the dashboard
(:8000).

Check that it is up:

```bash
curl -s localhost:8000/api/overview | python -m json.tool | head -30
```

Every service should report `"status": "ok"`, and `active_incidents` should be `0`.

## 3. Open the dashboard

Go to <http://localhost:8000>. You will see the live topology (all green), the latency, error and resource
charts, the mode selector (`observe`, `assist`, `autonomous`), the kill switch and the ops chat.

Set the mode to `autonomous` in the dashboard, or with:

```bash
curl -s -XPOST localhost:8000/api/mode -H 'content-type: application/json' -d '{"mode":"autonomous"}'
```

## 4. Scenario A: a low-risk fault that heals itself (crash)

```bash
curl -s -XPOST localhost:8000/api/chaos -H 'content-type: application/json' \
  -d '{"svc":"inventory","fault":"crash","duration_s":300}'
```

What to watch:

1. Within seconds, inventory turns red in the topology and orders turns amber.
2. An incident opens, and its RCA names inventory, with evidence such as the failed health check and the
   connection-refused log lines on orders. The badge shows whether the RCA came from the LLM or the
   fallback.
3. The Remediator chooses `restart inventory` (low risk), and the policy runs it automatically.
4. The Verifier watches health. The action is marked succeeded, and the incident resolves.
5. Open the incident and click "Postmortem" to read the generated report (`GET /api/report/{id}`).

## 5. Scenario B: a risky fix that needs approval (bad deploy)

```bash
curl -s -XPOST localhost:8000/api/chaos -H 'content-type: application/json' \
  -d '{"svc":"payments","fault":"bad_deploy","duration_s":300}'
```

1. The error rate on payments jumps right after a version-change event.
2. The RCA blames the payments deploy and cites the version change and the new errors.
3. The proposed action is `rollback payments`, which is medium risk. In autonomous mode it runs automatically
   after a dry run and a pre-action snapshot.
4. payments returns to its previous version, verification passes, and the incident resolves.

To see the approval flow on this scenario, switch to `assist` mode first (`POST /api/mode {"mode":"assist"}`). The
rollback then waits in the approval queue. Click Approve, or run
`curl -XPOST localhost:8000/api/actions/<id>/approve -H 'content-type: application/json' -d '{"by":"you"}'`.
If you click Reject instead, the action is recorded as rejected and the incident stays open with an escalation.

## 6. Scenario C: a cascade (DB pool exhaustion)

```bash
curl -s -XPOST localhost:8000/api/chaos -H 'content-type: application/json' \
  -d '{"svc":"dbproxy","fault":"db_pool_exhaustion","duration_s":300}'
```

payments, orders and gateway all degrade, but Sentinel opens one incident and blames dbproxy (pool
saturation 1.0). Because the target is the database (stateful, data-loss risk), the restart is critical. It waits for a human
with "why approval required" shown on the card.

## 7. Safeguards

- The kill switch (`POST /api/killswitch`) blocks every new action. Inject a fault and watch the action
  become `blocked`.
- Observe mode (`{"mode":"observe"}`): Sentinel detects and diagnoses, but never acts.
- Rate limit: inject the same crash 4 times within 10 minutes. The fourth restart is blocked.

## 8. Ask questions

In the ops chat, ask "Why is checkout slow?" or "What changed on payments in the last 10 minutes?". The
answer comes with the evidence it used (`POST /api/ask`).

## 9. Run the evaluation

```bash
make eval                     # about 35 to 45 minutes: 12 scenarios against the live system
python -m eval.llm_compare    # replay the captured incidents through the LLM and the fallback
cat eval/RESULTS.md
```

## One-command demo

`make demo FAULT=crash` (or any fault, with an optional `SVC=<service>`) injects a fault and prints service
health and the incident timeline as Sentinel detects, diagnoses, fixes and verifies. With no arguments it
runs `db_pool_exhaustion` on dbproxy, which is high risk, so approve the restart in the dashboard when it
asks. `DURATION` and `WATCH_S` control the fault length and how long to watch.

## Cloud

`deploy/deploy.sh` builds the all-in-one image and deploys it to Cloud Run. See
[ARCHITECTURE.md](ARCHITECTURE.md#cloud-deployment). The steps above work against the Cloud Run URL if you
replace `localhost:8000` with it.
