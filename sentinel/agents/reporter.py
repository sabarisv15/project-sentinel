"""Reporter agent: incident report markdown + knowledge-base entry (what happened, why, what fixed it)."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from ..kb import KnowledgeBase, make_signature


def _t(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Reporter:
    name = "reporter"

    def __init__(self, db, kb: KnowledgeBase | None = None):
        self.db = db
        self.kb = kb or KnowledgeBase(db)

    def learn(self, incident_id: int, outcome: str) -> int | None:
        inc = self.db.get_incident(incident_id)
        if not inc or not inc.get("rca"):
            return None
        rca = inc["rca"]
        acts = [a for a in self.db.list_actions(incident_id) if a["status"] in ("succeeded", "failed")]
        resolution = "; ".join(f"{a['kind']} {a['svc']} {a['status']}" for a in acts) or "no action"
        sig = rca.get("signature") or make_signature(rca.get("root_cause_service", "?"), rca.get("fault", "unknown"),
                                                     [])
        return self.kb.add(sig, inc["title"], rca.get("summary", ""), resolution, outcome)

    def report(self, incident_id: int) -> str:
        inc = self.db.get_incident(incident_id)
        if inc is None:
            raise KeyError(incident_id)
        rca = inc.get("rca") or {}
        acts = self.db.list_actions(incident_id)
        tl = self.db.timeline(incident_id)
        dur = (inc["closed_ts"] or time.time()) - inc["opened_ts"]
        lines = [f"# Incident report: INC-{inc['id']} {inc['title']}", "",
                 f"- **Status:** {inc['status']}  |  **Severity:** {inc['severity']}  |  "
                 f"**Priority:** {inc.get('priority_score')}",
                 f"- **Opened:** {_t(inc['opened_ts'])}  |  **Closed:** {_t(inc['closed_ts'])}  |  "
                 f"**Duration:** {dur:.0f}s",
                 f"- **Services affected:** {', '.join(inc['services'])}", "", "## Summary", "",
                 rca.get("summary", "RCA not available."), "", "## Root cause", ""]
        if rca:
            lines += [f"- **Service:** `{rca.get('root_cause_service')}`", f"- **Fault:** `{rca.get('fault')}`",
                      f"- **Confidence:** {rca.get('confidence')}  (source: {rca.get('source')})", ""]
            lines += ["### Evidence", ""]
            for e in rca.get("evidence", []):
                if e.get("type") == "metric":
                    lines.append(f"- metric `{e['svc']}.{e.get('name')}` = {e.get('value')}"
                                 + (f" (baseline {e['baseline']})" if e.get("baseline") is not None else "")
                                 + (f" at {_t(e.get('ts'))}" if e.get("ts") else ""))
                elif e.get("type") == "log":
                    lines.append(f"- log `{e['svc']}` {_t(e.get('ts'))}: `{(e.get('msg') or '')[:160]}`")
                else:
                    lines.append(f"- event `{e['svc']}` {e.get('name')}: {e.get('msg')}")
            if rca.get("alternatives"):
                lines += ["", "Alternatives considered: " + ", ".join(
                    f"{a['fault']} on {a['svc']} ({a['confidence']})" for a in rca["alternatives"])]
        lines += ["", "## Actions", "", "| # | Action | Risk | Status | Approved by | Result |",
                  "|---|---|---|---|---|---|"]
        for a in acts:
            res = (a.get("result") or {})
            ver = res.get("verification", {}) if isinstance(res, dict) else {}
            detail = (res.get("detail", "") if isinstance(res, dict) else str(res))[:80]
            if ver:
                detail += f" / verify: {ver.get('detail', '')[:60]}"
            lines.append(f"| {a['id']} | {a['kind']} {a['svc']} | {a['risk']} | {a['status']} | "
                         f"{a.get('approved_by') or '-'} | {detail.replace('|', '/')} |")
        if acts:
            lines += ["", "Rollback plans recorded before execution:"]
            lines += [f"- #{a['id']}: {a['params'].get('rollback_plan', '-')}" for a in acts]
        lines += ["", "## Timeline", ""]
        for e in tl:
            lines.append(f"- {_t(e['ts'])} **{e['actor']}** [{e['kind']}] {e['text']}")
        lines += ["", "## Follow-ups", ""]
        fault = rca.get("fault")
        follow = {
            "memory_leak": "Profile allocations in the affected service; add a memory limit + alert on RSS slope.",
            "bad_deploy": "Add canary analysis / automated rollback gate to the deploy pipeline.",
            "db_pool_exhaustion": "Audit connection lifecycle (leaks); add pool timeouts and saturation alerts.",
            "cpu_spike": "Find the hot path (profiling); consider autoscaling on CPU.",
            "dependency_timeout": "Tune client timeouts / add circuit breakers and retries with jitter.",
            "crash": "Investigate the fatal error; ensure liveness probes restart the service.",
            "error_burst": "Inspect stack traces; add tests for the failing route.",
            "latency": "Trace slow requests; set latency SLO alerts.",
        }.get(fault or "", "Review detector thresholds and runbooks for this pattern.")
        lines.append(f"- {follow}")
        if rca.get("similar_incidents"):
            lines.append(f"- Similar past incidents (KB): {', '.join('#' + str(i) for i in rca['similar_incidents'])}")
        return "\n".join(lines) + "\n"
