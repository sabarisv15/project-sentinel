"""Gmail watch: "tell me about every new mail" as a real, checkable background job (no LLM loop).

    ArcMate: `sentinelctl gmail watch start --every 1` -> POST /api/connectors/gmail/watch (agent gateway)
        -> needs Gmail connected (else 409) -> a PROPOSAL + a "Confirm & create" card in the ArcMate's chat
    person presses Confirm & create -> POST /api/connectors/gmail/watch/proposals/{id}/confirm (people only)
        -> baseline: the mail already there is the first pass (summarised on the "Mail watch running" card) and is
           marked seen -> a row in mail_watches.  "Not now" -> .../decline, nothing is created.
    loop() every TICK_S: each due watch runs its Gmail search; every message it has not seen yet becomes one
        "New mail" card in that ArcMate's ArcNave chat (cards only: no model call, no reply, no write to Gmail)
    GET /api/connectors/gmail/watch?teammate=  -> cadence, last/next check, new since start, last N mails, pending
        proposals: what the dashboard polls and what `sentinelctl gmail watch status` reports.

Mail text is untrusted data: it is shown to the user on a card and never fed to a model from here.
"""
from __future__ import annotations

import email.utils
import json
import os
import re
import threading
import time
from typing import Any, Callable

from .base import ConnectorError

TICK_S = float(os.environ.get("SENTINEL_MAIL_WATCH_TICK_S", "15"))
MIN_EVERY_S = float(os.environ.get("SENTINEL_MAIL_WATCH_MIN_S", "60"))
DEFAULT_EVERY_S = 300.0
MAX_ACTIVE = int(os.environ.get("SENTINEL_MAIL_WATCH_MAX", "10"))
DEFAULT_QUERY = "is:unread in:inbox"
CARDS_PER_PASS = 5
SEEN_KEEP = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_watches(id INTEGER PRIMARY KEY AUTOINCREMENT, teammate TEXT, teammate_name TEXT,
  query TEXT, every_s REAL, status TEXT, created REAL, last_check REAL, last_new INTEGER, notified INTEGER,
  last_error TEXT, seen_json TEXT);
CREATE TABLE IF NOT EXISTS mail_watch_proposals(id INTEGER PRIMARY KEY AUTOINCREMENT, teammate TEXT, teammate_name TEXT,
  query TEXT, every_s REAL, status TEXT, created REAL, decided_by TEXT, decided_ts REAL, watch_id INTEGER);
"""
RECENT_KEEP = 20
PROPOSAL_TTL_S = 24 * 3600.0
_lock = threading.RLock()
_TID = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _ensure(db) -> None:
    if not getattr(db, "_mailwatch_schema", False):
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.x(stmt)
        cols = {r["name"] for r in db.q("PRAGMA table_info(mail_watches)")}
        if "recent_json" not in cols:  # watches made by the first release (#111) have no activity list yet
            db.x("ALTER TABLE mail_watches ADD COLUMN recent_json TEXT")
        db._mailwatch_schema = True


def _mins(s: float) -> str:
    m = max(1, round(float(s) / 60))
    return "minute" if m == 1 else f"{m} minutes"


def sender(v: Any) -> str:
    """'Asha Rao <asha@x.com>' -> 'Asha Rao'; a bare address stays as it is."""
    name, addr = email.utils.parseaddr(str(v or ""))
    return (name or addr or str(v or "someone")).strip()[:80] or "someone"


def brief(m: dict) -> dict:
    return {"id": m.get("id"), "from": sender(m.get("from")), "subject": (m.get("subject") or "(no subject)")[:160],
            "date": m.get("date"), "snippet": re.sub(r"\s+", " ", str(m.get("snippet") or "")).strip()[:200]}


def _public(r: dict) -> dict:
    out = {k: r.get(k) for k in ("id", "teammate", "teammate_name", "query", "every_s", "status", "created",
                                 "last_check", "last_new", "notified", "last_error")}
    out["watch_id"] = f"mail-watch-{r['id']}"
    out["every"] = _mins(r.get("every_s") or DEFAULT_EVERY_S)
    out["every_min"] = round(float(r.get("every_s") or DEFAULT_EVERY_S) / 60, 2)
    out["running"] = r.get("status") == "active"
    out["new_since_start"] = int(r.get("notified") or 0)
    lc = r.get("last_check")
    out["next_check"] = (float(lc) + float(r.get("every_s") or DEFAULT_EVERY_S)) if lc and out["running"] else None
    out["recent"] = list(reversed(json.loads(r.get("recent_json") or "[]")))  # newest first
    return out


def _rows(db, where: str = "", args: tuple = ()) -> list[dict]:
    _ensure(db)
    return [dict(r) for r in db.q("SELECT * FROM mail_watches" + (f" WHERE {where}" if where else "") +
                                  " ORDER BY id", args)]


def say_status(ws: list[dict], pending: list[dict] | None = None) -> str:
    on = [w for w in ws if w.get("running")]
    if not on and pending:
        return (f"Nothing is running yet: the card to check every {pending[-1]['every']} is waiting for "
                "Confirm & create.")
    if not on:
        return "No mail watch is running for you right now."
    w = on[0]
    return (f"The mail watch is running: I check {w['query']} every {w['every']} and post each new mail here"
            + (f" ({w['notified']} so far)." if w.get("notified") else "."))


def start(db, teammate: str, teammate_name: str = "", query: str = "", every_s: float | None = None,
          search_fn: Callable[[str, int], list[dict]] | None = None, connected_fn: Callable[[], dict] | None = None,
          now: float | None = None) -> dict:
    """Create (or refresh) the watch for this ArcMate + query. Gmail must be connected: no row is written otherwise,
    so 'watching' is never claimed while the mailbox is out of reach."""
    tid = str(teammate or "").strip()
    if not _TID.match(tid):
        raise ConnectorError("teammate must be the ArcMate's id (sentinelctl fills it in from the chat)", 422)
    q = re.sub(r"\s+", " ", str(query or DEFAULT_QUERY)).strip()[:200] or DEFAULT_QUERY
    every = max(MIN_EVERY_S, min(float(every_s or DEFAULT_EVERY_S), 24 * 3600.0))  # seconds
    st = (connected_fn or _gmail_status)()
    if not st.get("connected"):
        raise ConnectorError("Gmail is not connected, so no watch was started. A person has to press Sign in with "
                             "Google on the Connectors page first.", 409)
    msgs = [brief(m) for m in (search_fn or _search)(q, 20)]  # first pass; also proves the query works
    now = time.time() if now is None else now
    with _lock:
        _ensure(db)
        same = _rows(db, "teammate=? AND query=?", (tid, q))
        if not same and len(_rows(db, "status='active'")) >= MAX_ACTIVE:
            raise ConnectorError(f"too many mail watches are running (max {MAX_ACTIVE}); stop one first", 429)
        seen = json.dumps([m["id"] for m in msgs if m.get("id")][-SEEN_KEEP:])
        if same:
            old = set(json.loads(same[0].get("seen_json") or "[]"))
            seen = json.dumps((list(old) + [m["id"] for m in msgs if m.get("id") and m["id"] not in old])[-SEEN_KEEP:])
            db.x("UPDATE mail_watches SET every_s=?, status='active', last_check=?, last_error=NULL, seen_json=?, "
                 "teammate_name=? WHERE id=?", (every, now, seen, teammate_name[:80], same[0]["id"]))
            wid = same[0]["id"]
        else:
            db.x("INSERT INTO mail_watches(teammate, teammate_name, query, every_s, status, created, last_check, "
                 "last_new, notified, last_error, seen_json) VALUES(?,?,?,?,'active',?,?,0,0,NULL,?)",
                 (tid, teammate_name[:80], q, every, now, now, seen))
            wid = _rows(db, "teammate=? AND query=?", (tid, q))[0]["id"]
        w = _public(_rows(db, "id=?", (wid,))[0])
    acct = st.get("account") or ""
    return {"watch": w, "account": acct, "first_pass": {"query": q, "count": len(msgs), "messages": msgs[:10]},
            "say": f"The mail watch is running on {acct or 'your Gmail'}: I check {q} every {w['every']} and post "
                   "each new mail in this chat."}


def status(db, teammate: str | None = None, items: int = RECENT_KEEP) -> dict:
    """What the dashboard polls and the ArcMate reports: cadence, last/next check, new mail since start, last N."""
    ws = [_public(r) for r in (_rows(db, "teammate=?", (teammate,)) if teammate else _rows(db))]
    for w in ws:
        w["recent"] = w["recent"][:max(0, int(items))]
    pend = [_pub_prop(p) for p in _props(db, "status='pending'" + (" AND teammate=?" if teammate else ""),
                                          (teammate,) if teammate else ())]
    return {"watches": ws, "running": any(w["running"] for w in ws), "pending": pend, "say": say_status(ws, pend)}


# ---- proposals: the ArcMate proposes, the person presses "Confirm & create" on the card, only then a watch exists
def _props(db, where: str = "", args: tuple = ()) -> list[dict]:
    _ensure(db)
    return [dict(r) for r in db.q("SELECT * FROM mail_watch_proposals" + (f" WHERE {where}" if where else "") +
                                  " ORDER BY id", args)]


def _pub_prop(p: dict) -> dict:
    return {"id": p["id"], "proposal_id": f"mail-watch-proposal-{p['id']}", "teammate": p["teammate"],
            "query": p["query"], "every_min": round(float(p["every_s"]) / 60, 2), "every": _mins(p["every_s"]),
            "status": p["status"], "created": p["created"], "decided_by": p.get("decided_by"),
            "watch_id": f"mail-watch-{p['watch_id']}" if p.get("watch_id") else None,
            "confirm_url": f"/api/connectors/gmail/watch/proposals/{p['id']}/confirm",
            "decline_url": f"/api/connectors/gmail/watch/proposals/{p['id']}/decline"}


def cadence(every_min: Any) -> tuple[float, str]:
    """User's cadence in minutes -> seconds, clamped to [MIN_EVERY_S, 1 day]; a note when it was raised."""
    try:
        want = float(every_min) * 60 if every_min not in (None, "") else DEFAULT_EVERY_S
    except (TypeError, ValueError):
        raise ConnectorError("every must be a number of minutes", 422)
    got = max(MIN_EVERY_S, min(want, 24 * 3600.0))
    note = f"The fastest I can check is every {_mins(MIN_EVERY_S)}, so I set that." if want < MIN_EVERY_S else ""
    return got, note


def proposal_card(p: dict, account: str = "") -> dict:
    pp = _pub_prop(p)
    q = p["query"] if p["query"] != DEFAULT_QUERY else "new mail in your inbox"
    return {"kind": "approval", "title": f"Confirm: check Gmail every {pp['every']}"[:200],
            "body": f"I'll check {q}" + (f" on {account}" if account else "") + f" every {pp['every']} and post each "
                    "new mail in this chat. Nothing runs until you press Confirm & create.",
            "severity": "info", "source": "sentinel",
            "data": {"step": "schedule_proposal", "connector": "gmail", "proposal_id": pp["proposal_id"],
                     "schedule": {"kind": "watch", "what": "gmail", "query": p["query"], "every_min": pp["every_min"],
                                  "label": f"Every {pp['every']}"}},
            "dedupe_key": f"mail-watch-proposal-{p['id']}",
            "approval": {"action_id": pp["proposal_id"], "approve_url": pp["confirm_url"],
                         "decline_url": pp["decline_url"], "approve_label": "Confirm & create",
                         "decline_label": "Not now"}}


def propose(db, teammate: str, teammate_name: str = "", query: str = "", every_min: Any = None,
            connected_fn: Callable[[], dict] | None = None, post_fn: Callable[[str, dict], Any] | None = None,
            now: float | None = None) -> dict:
    tid = str(teammate or "").strip()
    if not _TID.match(tid):
        raise ConnectorError("teammate must be the ArcMate's id (sentinelctl fills it in from the chat)", 422)
    q = re.sub(r"\s+", " ", str(query or DEFAULT_QUERY)).strip()[:200] or DEFAULT_QUERY
    every, note = cadence(every_min)
    st = (connected_fn or _gmail_status)()
    if not st.get("connected"):
        raise ConnectorError("Gmail is not connected, so nothing was proposed. A person has to press Sign in with "
                             "Google on the Connectors page first.", 409)
    now = time.time() if now is None else now
    with _lock:
        _ensure(db)
        for old in _props(db, "teammate=? AND status='pending'", (tid,)):  # one open proposal per mate
            db.x("UPDATE mail_watch_proposals SET status='replaced', decided_ts=? WHERE id=?", (now, old["id"]))
        db.x("INSERT INTO mail_watch_proposals(teammate, teammate_name, query, every_s, status, created) "
             "VALUES(?,?,?,?,'pending',?)", (tid, teammate_name[:80], q, every, now))
        p = _props(db, "teammate=? AND status='pending'", (tid,))[-1]
    posted = True
    try:
        (post_fn or _post)(tid, proposal_card(p, st.get("account") or ""))
    except Exception:
        posted = False
    pp = _pub_prop(p)
    return {"proposal": pp, "card_posted": posted, "account": st.get("account"), "note": note or None,
            "say": ((note + " ") if note else "") + f"I've put a card in this chat: press Confirm & create and I'll "
                   f"check your inbox every {pp['every']}. Nothing is running until you do."}


def decide(db, pid: int, confirm: bool, by: str = "operator", search_fn=None, connected_fn=None, post_fn=None,
           now: float | None = None) -> dict:
    now = time.time() if now is None else now
    with _lock:
        ps = _props(db, "id=?", (int(pid),))
        if not ps:
            raise ConnectorError("no such mail watch proposal", 404)
        p = ps[0]
        if p["status"] != "pending":
            raise ConnectorError(f"this proposal is already {p['status']}", 409)
        if now - float(p["created"] or 0) > PROPOSAL_TTL_S:
            db.x("UPDATE mail_watch_proposals SET status='expired', decided_ts=? WHERE id=?", (now, p["id"]))
            raise ConnectorError("this proposal expired; ask the ArcMate again", 410)
        if not confirm:
            db.x("UPDATE mail_watch_proposals SET status='declined', decided_by=?, decided_ts=? WHERE id=?",
                 (str(by)[:80], now, p["id"]))
            out = {"proposal": _pub_prop(_props(db, "id=?", (p["id"],))[0]), "say": "OK, no mail watch was created."}
            ev = {"kind": "info", "title": "Mail watch not created", "severity": "info", "source": "sentinel",
                  "body": "You chose Not now, so I am not watching the inbox.",
                  "data": {"step": "schedule_declined", "connector": "gmail", "proposal_id": f"mail-watch-proposal-{p['id']}"},
                  "dedupe_key": f"mail-watch-proposal-{p['id']}-declined"}
        else:
            r = start(db, p["teammate"], p.get("teammate_name") or "", p["query"], p["every_s"], search_fn=search_fn,
                      connected_fn=connected_fn, now=now)
            db.x("UPDATE mail_watch_proposals SET status='confirmed', decided_by=?, decided_ts=?, watch_id=? WHERE id=?",
                 (str(by)[:80], now, r["watch"]["id"], p["id"]))
            fp = r["first_pass"]
            lines = [f"- {m['from']}: {m['subject']}" for m in fp["messages"][:5]]
            body = (f"Watching {r['account'] or 'your Gmail'}: I check every {r['watch']['every']} and post each new "
                    "mail here. " + (f"{fp['count']} unread right now:\n" + "\n".join(lines) if fp["count"]
                                     else "No unread mail right now."))
            out = dict(r, proposal=_pub_prop(_props(db, "id=?", (p["id"],))[0]))
            ev = {"kind": "resolved", "title": f"Mail watch running: every {r['watch']['every']}"[:200],
                  "severity": "ok", "source": "sentinel", "body": body[:900],
                  "data": {"step": "schedule_created", "connector": "gmail", "watch_id": r["watch"]["watch_id"],
                           "proposal_id": f"mail-watch-proposal-{p['id']}", "every_min": r["watch"]["every_min"]},
                  "dedupe_key": f"mail-watch-proposal-{p['id']}-confirmed"}
    try:
        (post_fn or _post)(p["teammate"], ev)
    except Exception:
        pass
    return out


def stop(db, teammate: str | None = None, wid: int | None = None) -> dict:
    with _lock:
        rows = _rows(db, "id=?", (int(wid),)) if wid else _rows(db, "teammate=? AND status='active'", (teammate,))
        if teammate:
            rows = [r for r in rows if r["teammate"] == teammate]
        for r in rows:
            db.x("UPDATE mail_watches SET status='stopped' WHERE id=?", (r["id"],))
    return {"stopped": [f"mail-watch-{r['id']}" for r in rows],
            "say": "The mail watch is stopped." if rows else "There was no mail watch running."}


def card(w: dict, m: dict) -> dict:
    b = brief(m)
    return {"kind": "info", "title": f"New mail from {b['from']}: {b['subject']}"[:200],
            "body": (b["snippet"] or b["subject"])[:300], "severity": "info", "source": "gmail",
            "data": {"step": "mail", "connector": "gmail", "message_id": b["id"], "watch_id": f"mail-watch-{w['id']}"},
            "dedupe_key": f"mail-watch-{w['id']}-{b['id']}"}


def more_card(w: dict, n: int) -> dict:
    return {"kind": "info", "title": f"{n} more new mails", "severity": "info", "source": "gmail",
            "body": f"{n} more new mails arrived; ask me to summarise them.",
            "data": {"step": "mail", "connector": "gmail", "watch_id": f"mail-watch-{w['id']}"},
            "dedupe_key": f"mail-watch-{w['id']}-more-{int(time.time())}"}


def tick(db, post_fn: Callable[[str, dict], Any], search_fn: Callable[[str, int], list[dict]] | None = None,
         now: float | None = None) -> int:
    """One pass over the due watches; returns how many cards were posted."""
    now = time.time() if now is None else now
    posted = 0
    for r in _rows(db, "status='active'"):
        if now - float(r.get("last_check") or 0) < float(r.get("every_s") or DEFAULT_EVERY_S):
            continue
        seen = list(json.loads(r.get("seen_json") or "[]"))
        try:
            msgs = (search_fn or _search)(r["query"], 20)
        except Exception as e:
            err = str(getattr(e, "detail", "") or e)[:200]
            with _lock:
                db.x("UPDATE mail_watches SET last_check=?, last_error=? WHERE id=?", (now, err, r["id"]))
            if not r.get("last_error"):  # tell the user once, not every pass
                try:
                    post_fn(r["teammate"], {"kind": "info", "severity": "warning", "source": "gmail",
                                            "title": "Mail watch can't reach Gmail",
                                            "body": "I can't read the inbox right now (Gmail may have been signed "
                                                    "out). I'll keep trying and post new mail once it works again.",
                                            "data": {"step": "mail", "connector": "gmail",
                                                     "watch_id": f"mail-watch-{r['id']}"},
                                            "dedupe_key": f"mail-watch-{r['id']}-error-{int(now // 3600)}"})
                except Exception:
                    pass
            continue
        new = [m for m in msgs if m.get("id") and m["id"] not in seen]
        new.reverse()  # Gmail lists newest first; post oldest first
        for m in new[:CARDS_PER_PASS]:
            try:
                post_fn(r["teammate"], card(r, m))
                posted += 1
            except Exception:
                pass
        if len(new) > CARDS_PER_PASS:
            try:
                post_fn(r["teammate"], more_card(r, len(new) - CARDS_PER_PASS))
                posted += 1
            except Exception:
                pass
        seen = (seen + [m["id"] for m in new])[-SEEN_KEEP:]
        recent = (json.loads(r.get("recent_json") or "[]") + [dict(brief(m), seen_ts=now) for m in new])[-RECENT_KEEP:]
        with _lock:
            db.x("UPDATE mail_watches SET last_check=?, last_error=NULL, last_new=?, notified=?, seen_json=?, "
                 "recent_json=? WHERE id=?", (now, len(new), int(r.get("notified") or 0) + len(new), json.dumps(seen),
                                             json.dumps(recent), r["id"]))
    return posted


def _search(q: str, limit: int) -> list[dict]:
    from . import get
    return (get("gmail").read("search", {"q": q, "limit": limit}) or {}).get("messages") or []


def _gmail_status() -> dict:
    from . import status as cstatus
    return cstatus("gmail")


def _post(teammate: str, ev: dict) -> Any:
    from .. import arcnave
    return arcnave.post_event(arcnave.arc_id(teammate), ev)


def loop(stop_ev: threading.Event, db, post_fn=None) -> None:
    while not stop_ev.wait(TICK_S):
        try:
            tick(db, post_fn or _post)
        except Exception as e:  # never kill the loop
            print(f"[mailwatch] tick failed: {type(e).__name__}", flush=True)
