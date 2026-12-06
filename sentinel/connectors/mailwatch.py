"""Gmail watch: "tell me about every new mail" as a real, checkable background job (no LLM loop).

    ArcMate: `sentinelctl gmail watch start` -> POST /api/connectors/gmail/watch (agent gateway)
        -> needs Gmail connected (else 409, nothing is created) -> baseline: the mail that is already there is
           returned once (the first pass) and marked seen -> a row in mail_watches
    loop() every TICK_S: each due watch runs its Gmail search; every message it has not seen yet becomes one
        "New mail" card in that ArcMate's ArcNave chat (cards only: no model call, no reply, no write to Gmail)
    `sentinelctl gmail watch status|stop` -> the real state, so an ArcMate only says "I'm watching" when a row exists.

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

TICK_S = float(os.environ.get("SENTINEL_MAIL_WATCH_TICK_S", "30"))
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
"""
_lock = threading.RLock()
_TID = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _ensure(db) -> None:
    if not getattr(db, "_mailwatch_schema", False):
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.x(stmt)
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
    out["running"] = r.get("status") == "active"
    return out


def _rows(db, where: str = "", args: tuple = ()) -> list[dict]:
    _ensure(db)
    return [dict(r) for r in db.q("SELECT * FROM mail_watches" + (f" WHERE {where}" if where else "") +
                                  " ORDER BY id", args)]


def say_status(ws: list[dict]) -> str:
    on = [w for w in ws if w.get("running")]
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
    every = max(MIN_EVERY_S, min(float(every_s or DEFAULT_EVERY_S), 24 * 3600.0))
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


def status(db, teammate: str | None = None) -> dict:
    ws = [_public(r) for r in (_rows(db, "teammate=?", (teammate,)) if teammate else _rows(db))]
    return {"watches": ws, "running": any(w["running"] for w in ws), "say": say_status(ws)}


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
        with _lock:
            db.x("UPDATE mail_watches SET last_check=?, last_error=NULL, last_new=?, notified=?, seen_json=? "
                 "WHERE id=?", (now, len(new), int(r.get("notified") or 0) + len(new), json.dumps(seen), r["id"]))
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
