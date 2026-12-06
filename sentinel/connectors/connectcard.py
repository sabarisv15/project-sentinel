"""Sign-in cards in an ArcMate's chat: the ArcMate asks, a PERSON signs in.

    ArcMate: `sentinelctl connector card gmail [--account a@b.com]` -> POST /api/connectors/card (agent gateway)
        -> a row in connect_cards + one chat event in that ArcMate's chat:
           data.step = "connect_card", data.connector {id, title, provider, state, account_hint, icon},
           data.action {label: "Sign in with Google", connect_url: <public OAuth start URL (+login_hint)>, open: popup}
           (link = connect_url too, so an older UI still shows a working link)
    person presses Sign in -> the normal OAuth start/callback (humans only, never an ArcMate)
    callback succeeded -> on_connected(): every pending card for that provider is replaced in place by a
        "Gmail connected as X" card, and its ArcMate gets an internal note to carry on with the pending task.

Already connected -> no card; the ArcMate is told so (it should just carry on).
"""
from __future__ import annotations

import re
import threading
import time
import urllib.parse
from typing import Any, Callable

from .base import ConnectorError

SCHEMA = """
CREATE TABLE IF NOT EXISTS connect_cards(id INTEGER PRIMARY KEY AUTOINCREMENT, teammate TEXT, connector TEXT,
  provider TEXT, account_hint TEXT, task TEXT, status TEXT, created REAL, done_ts REAL, account TEXT);
"""
TTL_S = 24 * 3600.0
_lock = threading.RLock()
_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
_GH_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,38})$")
_TID = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")

INFO = {"gmail": ("Gmail", "google", "Sign in with Google", "gmail"),
        "drive": ("Google Drive", "google", "Sign in with Google", "google-drive"),
        "github": ("GitHub", "github", "Sign in with GitHub", "github")}
ALIASES = {"email": "gmail", "google_drive": "drive", "google-drive": "drive", "gdrive": "drive"}


def norm(name: str) -> str:
    n = str(name or "").strip().lower()
    n = ALIASES.get(n, n)
    if n not in INFO:
        raise ConnectorError("connector must be gmail, drive or github", 422)
    return n


def _ensure(db) -> None:
    if not getattr(db, "_connect_card_schema", False):
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                db.x(stmt)
        db._connect_card_schema = True


def hint(connector: str, account: str | None) -> str:
    a = str(account or "").strip()
    if not a:
        return ""
    ok = _EMAIL.match(a) if INFO[connector][1] == "google" else _GH_LOGIN.match(a)
    if not ok:
        raise ConnectorError("account must be an email address (Google) or a GitHub login", 422)
    return a


def connect_url(connector: str, account_hint: str = "", base: str = "") -> str:
    """The same OAuth start the Connectors page uses; login_hint (Google) / login (GitHub) pre-fills the account."""
    if INFO[connector][1] == "google":
        q = {"connector": connector} | ({"login_hint": account_hint} if account_hint else {})
        return f"{base}/api/connectors/google/start?{urllib.parse.urlencode(q)}"
    q = {"login_hint": account_hint} if account_hint else {}
    return f"{base}/api/connectors/github/start" + (f"?{urllib.parse.urlencode(q)}" if q else "")


def card_event(row: dict, state: str = "not_connected", account: str = "", base: str = "") -> dict:
    cid = row["connector"]
    title, provider, label, icon = INFO[cid]
    url = connect_url(cid, row.get("account_hint") or "", base)
    conn = {"id": cid, "title": title, "provider": provider, "state": state,
            "account_hint": row.get("account_hint") or None, "account": account or None, "icon": icon}
    if state == "connected":
        return {"kind": "resolved", "title": f"{title} connected as {account}" if account else f"{title} connected",
                "body": "Signed in. I'm carrying on with what you asked.", "severity": "ok", "source": "sentinel",
                "data": {"step": "connect_card", "card_id": f"connect-card-{row['id']}", "connector": conn},
                "dedupe_key": f"connect-card-{row['id']}", "replace": True}
    who = f" as {row['account_hint']}" if row.get("account_hint") else ""
    return {"kind": "info", "title": f"Sign in to {title}"[:200],
            "body": f"Press {label}{who} to let me use {title}. You sign in with {"GitHub" if provider == "github" else "Google"} yourself; "
                    "no password or code goes into this chat.",
            "severity": "info", "source": "sentinel", "link": url,
            "data": {"step": "connect_card", "card_id": f"connect-card-{row['id']}", "connector": conn,
                     "action": {"label": label, "connect_url": url, "open": "popup"}},
            "dedupe_key": f"connect-card-{row['id']}"}


def _rows(db, where: str = "", args: tuple = ()) -> list[dict]:
    _ensure(db)
    return [dict(r) for r in db.q("SELECT * FROM connect_cards" + (f" WHERE {where}" if where else "") +
                                  " ORDER BY id", args)]


def post_card(db, teammate: str, connector: str, account: str | None = None, task: str = "",
              status_fn: Callable[[str], dict] | None = None, post_fn: Callable[[str, dict], Any] | None = None,
              base: str = "", now: float | None = None) -> dict:
    tid = str(teammate or "").strip()
    if not _TID.match(tid):
        raise ConnectorError("teammate must be the ArcMate's id (sentinelctl fills it in from the chat)", 422)
    cid = norm(connector)
    ah = hint(cid, account)
    title, provider, label, _ = INFO[cid]
    st = (status_fn or _status)(cid)
    if st.get("connected"):
        acct = st.get("account") or ""
        return {"posted": False, "connected": True, "account": acct or None,
                "say": f"{title} is already connected" + (f" as {acct}" if acct else "") + ", so no sign-in is needed."}
    now = time.time() if now is None else now
    with _lock:
        _ensure(db)
        for old in _rows(db, "teammate=? AND provider=? AND status='pending'", (tid, provider)):
            db.x("UPDATE connect_cards SET status='replaced', done_ts=? WHERE id=?", (now, old["id"]))
        db.x("INSERT INTO connect_cards(teammate, connector, provider, account_hint, task, status, created) "
             "VALUES(?,?,?,?,?,'pending',?)", (tid, cid, provider, ah, str(task or "")[:500], now))
        row = _rows(db, "teammate=? AND status='pending' AND provider=?", (tid, provider))[-1]
    ev = card_event(row, base=base)
    code, _ = _call(post_fn or _post, tid, ev)
    posted = code in (200, 201) or code is None
    note = ""
    if ah and provider == "google":
        note = (f" Google only lets {ah} in if that account is a test user of the app (otherwise it shows "
                "\"access blocked\").")
    return {"posted": posted, "connected": False, "card_id": f"connect-card-{row['id']}", "connect_url":
            ev["data"]["action"]["connect_url"], "connector": cid,
            "say": (f"I've put a {label} card in this chat" + (f" for {ah}" if ah else "") +
                    f". Press it and sign in; I'll carry on as soon as {title} is connected." if posted else
                    f"I couldn't post the sign-in card just now; please try again in a moment.") + (note if posted else "")}


def on_connected(db, provider: str, account: str = "", post_fn=None, message_fn=None, now: float | None = None) -> int:
    """After a successful OAuth callback: mark that provider's pending cards done, show "<X> connected as <acct>"
    in place of each, and nudge each ArcMate to resume. Returns the number of cards handled."""
    now = time.time() if now is None else now
    with _lock:
        rows = [r for r in _rows(db, "provider=? AND status='pending'", (provider,))
                if now - float(r.get("created") or 0) <= TTL_S]
        for r in rows:
            db.x("UPDATE connect_cards SET status='done', done_ts=?, account=? WHERE id=?", (now, account[:120], r["id"]))
    for r in rows:
        title = INFO[r["connector"]][0]
        _call(post_fn or _post, r["teammate"], card_event(r, "connected", account))
        note = (f"<sentinel_context>{title} is now connected as {account or 'the signed-in account'} (the person "
                "used your sign-in card). Run `sentinelctl connector ok " + r["connector"] + "` to confirm, then carry "
                "on with the user's pending request" + (f" ({r['task']})" if r.get("task") else "") +
                " without asking again.</sentinel_context>")
        _call(message_fn or _message, r["teammate"], note)
    return len(rows)


def _call(fn, *a):
    try:
        out = fn(*a)
        return out if isinstance(out, tuple) else (None, out)
    except Exception as e:
        return 0, str(e)


def _status(cid: str) -> dict:
    from . import status as cstatus
    return cstatus(cid)


def _post(teammate: str, ev: dict):
    from .. import arcnave
    return arcnave.post_event(arcnave.arc_id(teammate), ev)


def _message(teammate: str, text: str):
    from .. import arcnave
    return arcnave._am("POST", f"/v1/teammates/{arcnave.arc_id(teammate)}/messages",
                       {"text": text, "visibility": "internal"}, timeout=8)
