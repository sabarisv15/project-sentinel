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
        """The one incident report file: Summary (plain), Timeline (local clock, SENTINEL_TZ), Root cause,
        What was done, Evidence (incl. the ArcMate's own technical notes), Follow-ups."""
        from .. import plain
        from ..history import clock, default_tz, get_tz, resolution_summary
        inc = self.db.get_incident(incident_id)
        if inc is None:
            raise KeyError(incident_id)
        tz = get_tz(None)
        tzname = getattr(tz, "key", None) or default_tz()
        tzlabel = "IST" if tzname in ("Asia/Kolkata", "Asia/Calcutta", "IST") else tzname
        rca = inc.get("rca") or {}
        acts = self.db.list_actions(incident_id)
        tl = self.db.timeline(incident_id)
        dur = (inc["closed_ts"] or time.time()) - inc["opened_ts"]
        when = lambda ts: f"{clock(ts, tz, True)} {tzlabel}" if ts else "-"  # noqa: E731
        try:
            summary = plain.template(self.db, incident_id)
        except Exception:
            summary = resolution_summary(self.db, incident_id)
        lines = [f"# Incident report: INC-{inc['id']}", "", f"**{inc['title']}**", "",
                 "| Status | Severity | Opened | Closed | Time to fix | Services |", "|---|---|---|---|---|---|",
                 f"| {inc['status']} | {inc['severity']} | {when(inc['opened_ts'])} | {when(inc['closed_ts'])} | "
                 f"{plain.mmss(dur)} | {', '.join(inc['services'])} |", "",
                 "## Summary", "", summary, ""]
        lines += ["## Timeline", "", f"All times {tzlabel}.", ""]
        skip = ("update", "agent", "helper_done", "spawn")
        for e in tl:
            if (e["kind"] in skip and not str(e.get("actor", "")).startswith("human")) or (
                    e["kind"] == "report" and str(e.get("actor", "")).startswith("arcmate")):
                continue
            text = " ".join(str(e["text"]).replace("**", "").split())[:300]
            lines.append(f"- **{clock(e['ts'], tz)}** {text}")
        lines += ["", "## Root cause", ""]
        if rca:
            lines += [str(rca.get("summary") or "RCA summary not available."), "",
                      f"- **Service:** `{rca.get('root_cause_service')}`",
                      f"- **Fault:** `{rca.get('fault')}` ({plain.FAULT_PLAIN.get(str(rca.get('fault')), 'unclassified')})",
                      f"- **Confidence:** {rca.get('confidence')} (source: {rca.get('source')})"]
            if rca.get("alternatives"):
                lines += ["- **Alternatives considered:** " + ", ".join(
                    f"{a['fault']} on {a['svc']} ({a['confidence']})" for a in rca["alternatives"])]
        else:
            lines.append("RCA not available.")
        lines += ["", "## What was done", ""]
        if acts:
            lines += ["| # | Action | Risk | Status | Approved by | Result |", "|---|---|---|---|---|---|"]
            for a in acts:
                res = (a.get("result") or {})
                ver = res.get("verification", {}) if isinstance(res, dict) else {}
                detail = (res.get("detail", "") if isinstance(res, dict) else str(res))[:80]
                if ver:
                    detail += f" / verify: {ver.get('detail', '')[:60]}"
                lines.append(f"| {a['id']} | {a['kind']} {a['svc']} | {a['risk']} | {a['status']} | "
                             f"{a.get('approved_by') or '-'} | {detail.replace('|', '/')} |")
            lines += ["", "Rollback plans recorded before execution:", ""]
            lines += [f"- #{a['id']}: {(a.get('params') or {}).get('rollback_plan', '-')}" for a in acts]
        else:
            lines.append("No actions were needed.")
        lines += ["", "## Evidence", ""]
        for e in rca.get("evidence", []) if rca else []:
            if e.get("type") == "metric":
                lines.append(f"- metric `{e['svc']}.{e.get('name')}` = {e.get('value')}"
                             + (f" (baseline {e['baseline']})" if e.get("baseline") is not None else "")
                             + (f" at {clock(e['ts'], tz)}" if e.get("ts") else ""))
            elif e.get("type") == "log":
                lines.append(f"- log `{e['svc']}`: `{(e.get('msg') or e.get('text') or '')[:160]}`")
            else:
                lines.append(f"- event `{e.get('svc')}`: {e.get('msg') or e.get('text') or e.get('name')}")
        notes = [e for e in tl if str(e.get("actor", "")).startswith("arcmate") and e["kind"] in ("report", "finding")]
        if notes:
            lines += ["", "### ArcMate's notes", ""]
            for e in notes:
                lines += [f"**{clock(e['ts'], tz)} · {e['actor'].split(':', 1)[-1]}**", "", str(e["text"]).strip(), ""]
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
