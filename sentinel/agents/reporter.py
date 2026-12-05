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
        sev = {"sev1": "High", "sev2": "Medium", "sev3": "Low"}.get(str(inc.get("severity")), str(inc.get("severity")))
        status = {"resolved": "Fixed", "mitigating": "Being fixed"}.get(str(inc["status"]), "Still open")
        svcs = ", ".join(plain._cap(plain.svc_name(x)) for x in inc["services"])
        lines = [f"# Incident report: {plain.incident_line(inc)}", "",
                 "| Status | Priority | Started | Fixed at | Time to fix | Affected |", "|---|---|---|---|---|---|",
                 f"| {status} | {sev} | {when(inc['opened_ts'])} | {when(inc['closed_ts'])} | "
                 f"{plain.mmss(dur)} | {svcs} |", "",
                 "## Summary", "", summary, ""]
        lines += ["## Timeline", "", f"All times {tzlabel}.", ""]
        seen = set()
        for e in tl:
            line = plain.step_line(e["kind"], e["text"], e.get("actor", ""), inc)
            if not line or line in seen:
                continue  # internal bookkeeping (sessions, models, policy ids) or a repeat (refined RCA)
            seen.add(line)
            lines.append(f"- **{clock(e['ts'], tz)}** {line}")
        lines += ["", "## Root cause", ""]
        if rca:
            fault = plain.FAULT_PLAIN.get(str(rca.get("fault")), "something went wrong")
            lines += [f"{plain._cap(plain.svc_name(rca.get('root_cause_service')))}: {fault}.", "",
                      "What the investigation saw:", "", str(rca.get("summary") or "No details recorded.")]
            if rca.get("alternatives"):
                lines += ["", "Other causes that were checked and ruled out: " + ", ".join(
                    f"{plain.FAULT_PLAIN.get(a['fault'], a['fault'])} in {plain.svc_name(a['svc'])}"
                    for a in rca["alternatives"]) + "."]
        else:
            lines.append("The cause was not recorded.")
        lines += ["", "## What was done", ""]
        if acts:
            lines += ["| # | Fix | Risk | Outcome | Approved by | Result |", "|---|---|---|---|---|---|"]
            for a in acts:
                res = (a.get("result") or {})
                ver = res.get("verification", {}) if isinstance(res, dict) else {}
                detail = (res.get("detail", "") if isinstance(res, dict) else str(res))
                if ver:
                    detail += f"; check afterwards: {ver.get('detail', '')}"
                ok = {"succeeded": "Worked", "failed": "Didn't work", "pending_approval": "Waiting for OK",
                      "denied": "Not allowed", "blocked": "Not allowed", "reverted": "Undone",
                      "cancelled": "No longer needed"}.get(a["status"],
                                                                                              a["status"])
                by = a.get("approved_by") or "-"
                by = "Automatically (safe step)" if str(by).startswith("policy:") else by
                lines.append(f"| {a['id']} | {plain._cap(plain.action_text(a['kind'], a['svc']))} | {a['risk']} | "
                             f"{ok} | {by} | {' '.join(str(detail).split()).replace('|', '/')} |")
            lines += ["", "How each fix could be undone (recorded before it ran):", ""]
            lines += [f"- {a['id']}: {(a.get('params') or {}).get('rollback_plan', '-')}" for a in acts]
        else:
            lines.append("No fix was needed.")
        lines += ["", "## Evidence", ""]
        for e in rca.get("evidence", []) if rca else []:
            if e.get("type") == "metric":
                lines.append(f"- {plain._cap(plain.svc_name(e['svc']))} {plain.metric_name(e.get('name'))}: "
                             f"{e.get('value')}" + (f" (normal: {e['baseline']})" if e.get("baseline") is not None
                                                    else "") + (f" at {clock(e['ts'], tz)}" if e.get("ts") else ""))
            elif e.get("type") == "log":
                lines.append(f"- {plain._cap(plain.svc_name(e['svc']))} log: \"{(e.get('msg') or e.get('text') or '')}\"")
            else:
                lines.append(f"- {plain._cap(plain.svc_name(e.get('svc')))}: {e.get('msg') or e.get('text') or e.get('name')}")
        notes = [e for e in tl if str(e.get("actor", "")).startswith("arcmate") and e["kind"] in ("report", "finding")
                 and not plain.is_noise(e["text"])]
        if notes:
            lines += ["", "### ArcMate's notes", "", "The ArcMates' own technical notes, unedited.", ""]
            done = set()
            for e in notes:
                t = str(e["text"]).strip()
                if t in done:
                    continue
                done.add(t)
                who = e["actor"].split(":", 1)[-1].rsplit("/", 1)[-1].replace("_", " ") or "lead"
                who = "Lead ArcMate" if who in ("root", "arcmate") else plain._cap(who)
                lines += [f"**{clock(e['ts'], tz)} · {who}**", "", t, ""]
        lines += ["", "## Follow-ups", ""]
        fault = rca.get("fault")
        follow = {
            "memory_leak": "Ask the team to find what keeps using more memory, and add an alert when memory climbs.",
            "bad_deploy": "Test new releases on a small share of traffic first, with automatic undo.",
            "db_pool_exhaustion": "Check why database connections are not being given back, and alert before they run out.",
            "cpu_spike": "Find what is using the CPU, and add capacity automatically when it gets busy.",
            "dependency_timeout": "Make calls to other services give up sooner and pause when the other side is down.",
            "crash": "Find why it crashed, and make sure it restarts on its own.",
            "error_burst": "Look at the failing requests and add tests for them.",
            "latency": "Find the slow requests and alert when pages get slow.",
        }.get(fault or "", "Review how this kind of problem is spotted and handled.")
        lines.append(f"- {follow}")
        if rca.get("similar_incidents"):
            lines.append(f"- This has happened before ({len(rca['similar_incidents'])} similar past incident(s)); "
                         "consider a permanent fix.")
        return "\n".join(lines) + "\n"
