"""Approval gate for connector writes (GitHub issue/comment, Gmail send, Drive upload).

    ArcMate (sentinelctl, via the agent gateway) -> propose(): validate + preview (+ Gmail draft) -> pending_approval
        -> an Approve/Decline card in the ArcMate's ArcNave chat (incident owner, or the asking ArcMate, or the
           workspace feed) and an audit entry + incident timeline note
    human Approve (POST /api/connectors/actions/{id}/approve) -> execute() once -> succeeded | failed
    human Decline / expiry / kill switch -> rejected | expired | blocked (Gmail draft deleted)

A write NEVER runs without a pending action that a human approved: there is no auto-approve path, whatever the
Sentinel mode is. Agents cannot approve (the gateway never forwards approve/reject; the API also refuses requests
carrying the agent identity). Approval re-checks everything (allowlists, kill switch, expiry) at execution time.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

from . import get
from .base import ConnectorError, redact

TTL_S = float(os.environ.get("SENTINEL_CONNECTOR_APPROVAL_TTL_S", str(24 * 3600)))
RATE_N = int(os.environ.get("SENTINEL_CONNECTOR_WRITES_PER_10MIN", "10"))
FINAL = ("succeeded", "failed", "rejected", "expired", "blocked")

SCHEMA = """
CREATE TABLE IF NOT EXISTS connector_actions(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, connector TEXT, op TEXT,
  params_json TEXT, preview_json TEXT, status TEXT, requested_by TEXT, teammate_id TEXT, incident_id TEXT,
  reason TEXT, decided_by TEXT, decided_ts REAL, result_json TEXT);
"""
_lock = threading.RLock()
# card poster: (action, phase) -> None. Installed by the API (ArcNave mirror); tests capture calls.
CARD_HOOKS: list[Callable[[dict, str], None]] = []


def _ensure(db) -> None:
    if not getattr(db, "_connector_schema", False):
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.x(stmt)
        db._connector_schema = True


def _row(r: dict) -> dict:
    out = dict(r)
    out["params"] = json.loads(out.pop("params_json") or "{}")
    out["preview"] = json.loads(out.pop("preview_json") or "{}")
    out["result"] = json.loads(out.pop("result_json") or "null")
    out["action_id"] = f"conn-{out['id']}"
    out["approve_url"] = f"/api/connectors/actions/{out['id']}/approve"
    out["decline_url"] = f"/api/connectors/actions/{out['id']}/reject"
    return out


def public(a: dict) -> dict:
    """What the API/UI may show: the preview, never raw params (a report body can be large)."""
    return {k: v for k, v in a.items() if k != "params"}


def get_action(db, aid: int) -> dict | None:
    _ensure(db)
    rows = db.q("SELECT * FROM connector_actions WHERE id=?", (int(aid),))
    return _row(rows[0]) if rows else None


def list_actions(db, status: str | None = None, limit: int = 100) -> list[dict]:
    _ensure(db)
    sql, args = "SELECT * FROM connector_actions", []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    return [_row(r) for r in db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, int(limit)))]


def _update(db, aid: int, **f: Any) -> None:
    cols, args = [], []
    for k, v in f.items():
        if k in ("result",):
            k, v = "result_json", json.dumps(v, default=str)
        cols.append(f"{k}=?")
        args.append(v)
    db.x(f"UPDATE connector_actions SET {', '.join(cols)} WHERE id=?", (*args, int(aid)))


def _audit(safe, kind: str, actor: str, text: str, **extra) -> None:
    try:
        if safe is not None:
            safe.record(kind, actor, redact(text), **extra)
    except Exception:
        pass


def _note(db, incident_id, actor: str, text: str) -> None:
    if incident_id in (None, ""):
        return
    try:
        if db.get_incident(int(incident_id)) is not None:
            db.add_timeline(int(incident_id), actor, "connector", redact(text)[:2000])
    except Exception:
        pass


def _cards(a: dict, phase: str) -> None:
    for h in list(CARD_HOOKS):
        try:
            h(a, phase)
        except Exception:
            pass


def propose(db, connector: str, op: str, params: dict | None, requested_by: str = "arcmate", reason: str = "",
            incident_id: Any = None, teammate_id: Any = None, safe=None) -> dict:
    """Validate a write and queue it for a human. Raises ConnectorError (incl. NotAllowed / NotConnected)."""
    _ensure(db)
    c = get(connector)
    if safe is not None and getattr(safe, "killswitch", False):
        raise ConnectorError("kill switch engaged: no connector writes", 423)
    with _lock:
        n = db.q("SELECT COUNT(*) n FROM connector_actions WHERE ts>=?", (time.time() - 600,))[0]["n"]
        if n >= RATE_N:
            raise ConnectorError(f"rate limit: at most {RATE_N} connector writes proposed per 10 minutes", 429)
        norm, preview = c.prepare(op, dict(params or {}))
        aid = db.x("INSERT INTO connector_actions(ts, connector, op, params_json, preview_json, status, requested_by,"
                   " teammate_id, incident_id, reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (time.time(), c.name, op, json.dumps(norm, default=str), json.dumps(preview, default=str),
                    "pending_approval", str(requested_by)[:80], None if teammate_id in (None, "") else str(teammate_id),
                    None if incident_id in (None, "") else str(incident_id), str(reason or "")[:500]))
    a = get_action(db, aid)
    _audit(safe, "connector_propose", requested_by, f"conn-{aid} {c.name}.{op}: {preview.get('summary')}",
           connector=c.name)
    _note(db, incident_id, requested_by, f"Asked for approval: {preview.get('summary')} (conn-{aid})")
    _cards(a, "approval")
    return {"action_id": a["action_id"], "id": aid, "status": a["status"], "connector": c.name, "op": op,
            "preview": preview, "approval_required": True,
            "detail": "waiting for a human to approve in ArcNave; nothing has been sent or written yet"}


def approve(db, aid: int, by: str, safe=None) -> dict:
    _ensure(db)
    with _lock:
        a = get_action(db, aid)
        if a is None:
            raise KeyError(aid)
        if a["status"] != "pending_approval":
            raise ValueError(f"connector action is {a['status']}")
        if time.time() - a["ts"] > TTL_S:
            _update(db, aid, status="expired", decided_ts=time.time(), result={"ok": False, "detail": "expired"})
            get(a["connector"]).discard(a["op"], a["params"])
            raise ValueError("connector action expired; ask the ArcMate to propose it again")
        if safe is not None and getattr(safe, "killswitch", False):
            raise PermissionError("kill switch engaged")
        _update(db, aid, status="executing", decided_by=str(by)[:80], decided_ts=time.time())
    _audit(safe, "connector_approve", by, f"conn-{aid} {a['connector']}.{a['op']}", connector=a["connector"])
    try:
        res = get(a["connector"]).execute(a["op"], a["params"])
    except ConnectorError as e:
        res = {"ok": False, "detail": str(e)}
    except Exception as e:  # pragma: no cover
        res = {"ok": False, "detail": redact(f"{type(e).__name__}: {e}")[:500]}
    _update(db, aid, status="succeeded" if res.get("ok") else "failed", result=res)
    a = get_action(db, aid)
    _audit(safe, "connector_execute", by, f"conn-{aid} {a['connector']}.{a['op']} ok={res.get('ok')}: "
                                          f"{res.get('detail')}", connector=a["connector"])
    _note(db, a.get("incident_id"), f"human:{by}",
          f"{'Done' if res.get('ok') else 'Failed'}: {a['preview'].get('summary')} - {res.get('detail')}")
    _cards(a, "result")
    return public(a)


def reject(db, aid: int, by: str, reason: str = "", safe=None) -> dict:
    _ensure(db)
    with _lock:
        a = get_action(db, aid)
        if a is None:
            raise KeyError(aid)
        if a["status"] != "pending_approval":
            raise ValueError(f"connector action is {a['status']}")
        _update(db, aid, status="rejected", decided_by=str(by)[:80], decided_ts=time.time(),
                result={"ok": False, "detail": reason or "declined"})
    get(a["connector"]).discard(a["op"], a["params"])
    a = get_action(db, aid)
    _audit(safe, "connector_reject", by, f"conn-{aid} {a['connector']}.{a['op']}: {reason}", connector=a["connector"])
    _note(db, a.get("incident_id"), f"human:{by}", f"Declined: {a['preview'].get('summary')}")
    _cards(a, "result")
    return public(a)


# ------------------------------------------------------------------------------------------ ArcNave cards
def arcnave_card(a: dict) -> dict:
    """An approval card event for the arc-harness teammates events API (same shape as remediation approvals)."""
    pv = a.get("preview") or {}
    lines = [pv.get("summary") or f"{a['connector']} {a['op']}"]
    for k in ("repo", "to", "cc", "subject", "title", "name", "number", "labels", "attachment"):
        if pv.get(k):
            v = pv[k]
            lines.append(f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}")
    if pv.get("body"):
        lines.append("\n" + str(pv["body"]))
    ev = {"kind": "approval", "title": f"Your OK needed: {pv.get('summary') or a['op']}"[:200],
          "body": f"I'd like to {str(pv.get('summary') or a['op'])[0].lower()}{str(pv.get('summary') or a['op'])[1:]}."
                  " ArcNave's safety rules need your OK first; nothing is sent until you approve.",
          "severity": "warning", "source": "sentinel",
          "data": {"step": "approval", "connector": a["connector"], "full": "\n".join(lines)[:19000]},
          "dedupe_key": f"connector-approval-{a['id']}",
          "approval": {"action_id": a["action_id"], "approve_url": a["approve_url"], "decline_url": a["decline_url"],
                       "approve_label": "Approve", "decline_label": "Decline"}}
    if a.get("incident_id"):
        ev["incident_id"] = f"INC-{a['incident_id']}"
    return ev


def result_card(a: dict) -> dict:
    r = a.get("result") or {}
    ok = a["status"] == "succeeded"
    pv = a.get("preview") or {}
    title = {"succeeded": "Done", "failed": "Could not finish", "rejected": "Declined", "expired": "Expired"}.get(
        a["status"], a["status"])
    body = f"{title}: {pv.get('summary') or a['op']}." + (f" {r.get('url')}" if ok and r.get("url") else "") + (
        "" if ok or a["status"] == "rejected" else f" {r.get('detail', '')}")
    ev = {"kind": "resolved" if ok else "info", "title": f"{title}: {pv.get('summary') or a['op']}"[:200],
          "body": body[:480], "severity": "ok" if ok else "info", "source": "sentinel",
          "data": {"step": "connector", "connector": a["connector"]},
          "dedupe_key": f"connector-result-{a['id']}"}
    if a.get("incident_id"):
        ev["incident_id"] = f"INC-{a['incident_id']}"
    return ev


def install_arcnave(db) -> None:
    """Post connector approval/result cards to the right ArcMate chat (async; never blocks the API)."""
    from .. import arcnave
    if not arcnave.enabled():
        return

    def target(a: dict):
        if a.get("incident_id"):
            try:
                rows = db.q("SELECT teammate_id FROM incident_assignments WHERE incident_id=? AND role='owner' "
                            "ORDER BY ts DESC LIMIT 1", (int(a["incident_id"]),))
                if rows:
                    return rows[0]["teammate_id"]
            except Exception:
                pass
        return a.get("teammate_id")

    def hook(a: dict, phase: str) -> None:
        ev = arcnave_card(a) if phase == "approval" else result_card(a)
        tid = target(a)

        def run():
            try:
                if tid in (None, ""):
                    arcnave.post_unowned(ev)
                else:
                    arcnave.post_event(arcnave.arc_id(tid), ev)
            except Exception:
                pass
        threading.Thread(target=run, name="connector-card", daemon=True).start()

    if not any(getattr(h, "_connector_arcnave", False) for h in CARD_HOOKS):
        hook._connector_arcnave = True  # type: ignore[attr-defined]
        CARD_HOOKS.append(hook)
