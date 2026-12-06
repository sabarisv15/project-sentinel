"""incident-<N>-trajectory.md: the full, timestamped story of one incident, attached to the owner ArcMate's final reply.

Every step comes from Sentinel's own records (timeline + actions + RCA), never from model text alone: spotted, owner,
helpers asked and their replies, RCA with evidence refs, the policy decision and its reasons, approval (if any), the
action, verification samples and the result, then a short Incident report section with the download link.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import plain

LABEL = {
    "detected": "Spotted", "assigned": "Owner", "delegated": "Helpers asked", "escalation": "Helpers asked",
    "spawn": "Helper started", "helper_done": "Helper finished", "consult": "Helper asked",
    "consult_reply": "Helper replied", "finding": "Finding", "rca": "Root cause (RCA)", "next_cause": "Next cause",
    "rediagnosed": "Re-diagnosed", "action_proposed": "Policy decision", "approved": "Approval",
    "rejected": "Rejected", "approval_timeout": "Approval timed out", "executing": "Action",
    "action_executed": "Action", "action_failed": "Action failed", "verified": "Verification",
    "verification_failed": "Verification", "auto_revert": "Auto-revert", "resolved": "Result",
    "reporting": "Result", "report": "ArcMate notes", "replanned": "Re-planned", "fallback": "Fallback",
}


def _utc(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if ts else "-"


def _one(x: Any, n: int = 240) -> str:
    s = x if isinstance(x, str) else json.dumps(x, default=str, sort_keys=True)
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _evidence(ev: Any, n: int = 8) -> list[str]:
    """Evidence refs / verification samples as short bullet lines (no secrets: Sentinel evidence is metrics/logs)."""
    out: list[str] = []
    if isinstance(ev, dict):
        ev = [ev] if any(k in ev for k in ("ref", "text", "metric", "name")) else [{"text": f"{k}: {_one(v, 120)}"}
                                                                                    for k, v in ev.items()]
    for e in (ev or [])[:n] if isinstance(ev, list) else []:
        if isinstance(e, dict):
            ref = f"[{e['ref']}] " if e.get("ref") else ""
            txt = e.get("text") or e.get("detail") or (
                f"{e.get('svc', '')} {e.get('name', e.get('metric', ''))}={e.get('value')}".strip())
            out.append(f"{ref}{_one(txt)}")
        else:
            out.append(_one(e))
    return out


def _decision(a: dict) -> str:
    p = a.get("params") or {}
    if p.get("approval_required"):
        return "needs a person's OK"
    st = str(a.get("status") or "")
    if st == "blocked":
        return "blocked by the safety rules"
    if st == "proposed":
        return "suggestion only (not run)"
    return "safe to run automatically" if a.get("approved_by") else st


def _action_lines(a: dict) -> list[str]:
    p = a.get("params") or {}
    who = plain._approver(a)
    lines = [f"- **#{a.get('id')} {a.get('kind')} on {a.get('svc')}**: {plain._past(a.get('kind'), a.get('svc'))} "
             f"(status: {a.get('status')}, risk: {a.get('risk')})",
             f"  - Policy decision: {_decision(a)}" + (f" ({p['approval_reason']})" if p.get("approval_reason") else "")]
    for r in (p.get("reasons") or [])[:6]:
        lines.append(f"  - Reason: {_one(r, 200)}")
    lines.append(f"  - Approved by: {who + ' (person)' if who else 'nobody needed (safe, auto)' if a.get('approved_by') else '-'}")
    ver = (a.get("result") or {}).get("verification") if isinstance(a.get("result"), dict) else None
    if isinstance(ver, dict):
        lines.append(f"  - Verification: {'passed' if ver.get('ok') else 'failed'}"
                     + (f" ({_one(ver.get('detail'), 200)})" if ver.get("detail") else ""))
        for c in _evidence(ver.get("checks"), 6):
            lines.append(f"    - sample: {c}")
    return lines


def build(db, iid: int, final_reply: str | None = None) -> str:
    inc = db.get_incident(int(iid))
    if not inc:
        raise KeyError(iid)
    f = plain.facts(db, iid)
    opened = inc.get("opened_ts") or 0
    rca = inc.get("rca") or {}
    acts = db.list_actions(int(iid)) or []
    by_id = {str(a.get("id")): a for a in acts}
    out = [f"# Incident {iid} trajectory: {inc.get('title') or ''}".rstrip(), ""]
    if final_reply:
        out += [f"> {final_reply}", ""]
    out += ["| | |", "|---|---|",
            f"| Opened | {_utc(opened)} |",
            f"| Closed | {_utc(inc.get('closed_ts'))} |",
            f"| Time to fix | {plain.dur_words(f.get('duration_s')) if f.get('duration_s') is not None else 'still open'} |",
            f"| Severity | {inc.get('severity') or '-'} |",
            f"| Services | {', '.join(inc.get('services') or []) or '-'} |",
            f"| What broke | {f.get('what_broke', '-')} |",
            f"| What was done | {f.get('what_i_did', '-')} |",
            f"| Approved by | {f.get('approved_by') or ('auto (safe, no approval needed)' if f.get('action') else '-')} |",
            f"| Result | {'resolved, healthy again' if f.get('resolved') else inc.get('status') or '-'} |", "",
            "## Timeline", ""]
    for e in db.timeline(int(iid)):
        ts, kind = e.get("ts") or 0, str(e.get("kind") or "")
        rel = plain.mmss(ts - opened) if opened and ts >= opened else "--:--"
        label = LABEL.get(kind, kind.replace("_", " ").capitalize())
        out.append(f"- `{_utc(ts)}` (+{rel}) **{label}** ({e.get('actor') or '-'}): {_one(e.get('text'), 600)}")
        ev = e.get("evidence")
        if kind in ("rca", "next_cause", "rediagnosed", "finding"):
            out += [f"  - evidence: {x}" for x in _evidence(ev)]
        elif kind in ("verified", "verification_failed"):
            out += [f"  - sample: {x}" for x in _evidence(ev)]
        elif kind.startswith("action") and isinstance(ev, dict) and str(ev.get("action_id")) in by_id:
            a = by_id[str(ev["action_id"])]
            p = a.get("params") or {}
            if kind == "action_proposed":
                out.append(f"  - policy: {_decision(a)} (risk {a.get('risk')})"
                           + (f": {p['approval_reason']}" if p.get("approval_reason") else ""))
                out += [f"  - reason: {_one(r, 200)}" for r in (p.get("reasons") or [])[:6]]
    if rca:
        out += ["", "## Root cause", "",
                f"{plain.svc_name(rca.get('root_cause_service'))}: {plain.FAULT_PLAIN.get(str(rca.get('fault')), rca.get('fault') or '-')}"
                + (f" (confidence {rca['confidence']})" if rca.get("confidence") is not None else "")]
        if rca.get("summary"):
            out.append(f"\n{_one(rca['summary'], 800)}")
        out += [f"- evidence: {x}" for x in _evidence(rca.get("evidence"))]
    if acts:
        out += ["", "## Actions, policy and approval", ""]
        for a in acts:
            out += _action_lines(a)
    out += ["", "## Incident report", "",
            f"The full technical report (root cause, evidence, actions, verification, follow-ups): "
            f"[incident-INC-{iid}-report.md]({f.get('report_url') or f'/api/incidents/{iid}/report.md'})", ""]
    return "\n".join(out)


def file_name(iid: int) -> str:
    return f"incident-{int(iid)}-trajectory.md"


def write(db, iid: int, teammate_id: str | int | None, final_reply: str | None = None) -> dict | None:
    """Write the trajectory into the owner ArcMate's workspace (its Files tab) and return the attachment record."""
    from .arcnave import arcmate_home
    try:
        md = build(db, iid, final_reply)
    except Exception:
        return None
    name = file_name(iid)
    rel = f"incidents/{name}"
    att = {"name": name, "mime": "text/markdown", "size": len(md.encode()),
           "download_url": f"/api/incidents/{int(iid)}/trajectory.md"}
    aid = str(teammate_id) if teammate_id is not None else ""
    if re.fullmatch(r"[A-Za-z0-9_]{1,40}", aid):
        try:
            p = Path(arcmate_home()) / "workspaces" / f"tm-{aid}" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md, encoding="utf-8")
            att |= {"path": rel, "url": f"/v1/teammates/{aid}/files/{rel}"}
        except OSError:
            pass
    att.setdefault("url", att["download_url"])
    return att
