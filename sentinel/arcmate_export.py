"""Logical backup of the ArcMate teammates, taken through the live harness API.

Why: belt-and-braces. A file-level copy of ``arcmate.sqlite`` (SQLite backup API) is only as good as the file at
that path; if it ever differs from what the process answering on ARCMATE_URL serves (a replaced or unlinked file,
a second home, a stuck transaction), the snapshot would silently lose ArcMates. (Rev 00042's "New Helper" turned
out to be a user delete in the UI, not such a loss: its tombstone is in the snapshot.)

So every snapshot also asks the process users actually talk to, ``GET /v1/teammates`` plus each
teammate's session and messages, and writes ``<SENTINEL_VAR>/arcmate_export.json`` into the tarball.
On restore, before the harness starts, ``reconcile()`` inserts any exported teammate, session or message
the restored ``arcmate.sqlite`` lacks. Tombstoned (deleted) teammates are never brought back.

``diagnose()`` reports every running ``arcmate serve`` process and any open ``arcmate.sqlite*`` file
descriptor that is deleted or points to a different inode than the path. That is the evidence that was
missing for 00042.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SESSION_PREFIX = "tm-"  # harness/src/arcmate/teammates/mod.rs SESSION_PREFIX
EXPORT_NAME = "arcmate_export.json"


def _log(msg: str) -> None:
    print(f"[statesync] {msg}", flush=True)


def harness_url() -> str:
    return os.environ.get("ARCMATE_URL", "http://127.0.0.1:47970").rstrip("/")


def _get(url: str, timeout: float) -> Any:
    req = urllib.request.Request(url, headers={"accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (loopback harness)
        return json.loads(r.read().decode() or "null")


def fetch(base: str | None = None, timeout: float = 3.0) -> dict[str, Any] | None:
    """Teammates + sessions + messages from the live harness, or None if it doesn't answer."""
    base = (base or harness_url()).rstrip("/")
    try:
        lst = _get(f"{base}/v1/teammates", timeout)
    except Exception:
        return None
    # no timestamp in here: the export is part of the snapshot's content hash ("unchanged" must stay unchanged)
    out: dict[str, Any] = {"url": base, "deleted": list(lst.get("deleted") or []), "teammates": []}
    for s in lst.get("teammates") or []:
        tid = str(s.get("id") or "")
        if not tid:
            continue
        q = urllib.parse.quote(tid, safe="")
        try:
            t = _get(f"{base}/v1/teammates/{q}", timeout).get("teammate")
        except Exception:
            t = None
        if not isinstance(t, dict):
            continue
        sid = SESSION_PREFIX + tid
        qs = urllib.parse.quote(sid, safe="")
        try:
            msgs = _get(f"{base}/v1/sessions/{qs}/messages", timeout)
        except Exception:
            msgs = []
        try:
            sess = (_get(f"{base}/v1/sessions/{qs}", timeout) or {}).get("session")
        except Exception:
            sess = None
        out["teammates"].append({"teammate": t, "session": sess if isinstance(sess, dict) else None,
                                 "messages": msgs if isinstance(msgs, list) else []})
    return out


def disk_ids(db: Path) -> set[str] | None:
    """Teammate ids in an arcmate.sqlite on disk (read-only), None if unreadable."""
    if not db.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            return {r[0] for r in c.execute("SELECT id FROM teammates")}
        finally:
            c.close()
    except sqlite3.Error:
        return None


def write_export(var: Path, home: Path, base: str | None = None) -> dict[str, Any]:
    """Refresh ``var/arcmate_export.json`` from the live harness; compare it with the file on disk.

    A harness that doesn't answer leaves the previous export in place (never replace it with nothing)."""
    exp = fetch(base)
    info: dict[str, Any] = {"live": exp is not None}
    if exp is None:
        return info
    live = {t["teammate"].get("id") for t in exp["teammates"]}
    on_disk = disk_ids(home / "arcmate.sqlite")
    info.update(teammates=len(live), messages=sum(len(t["messages"]) for t in exp["teammates"]))
    if on_disk is not None:
        missing = sorted(i for i in live - on_disk if i)
        info["missing_on_disk"] = missing
        if missing:
            _log(f"WARNING: the live harness serves teammates missing from {home / 'arcmate.sqlite'}: "
                 f"{missing}; the export keeps them ({diagnose(home)})")
    path = var / EXPORT_NAME
    body = json.dumps(exp, separators=(",", ":"), sort_keys=True)
    try:
        if path.read_text() == body:
            return info  # same content: leave the file (and the snapshot hash) alone
    except OSError:
        pass
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(body)
    os.replace(tmp, path)
    return info


def _cols(c: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def reconcile(var: Path, home: Path) -> dict[str, Any]:
    """Put exported teammates/sessions/messages the restored DB lacks back into it.

    Runs before the harness starts, so nobody else holds the DB. Only adds; never changes or deletes."""
    path = var / EXPORT_NAME
    db = home / "arcmate.sqlite"
    if not path.exists() or not db.exists():
        return {"teammates": [], "messages": 0}
    try:
        exp = json.loads(path.read_text())
    except Exception as e:
        _log(f"arcmate export unreadable ({e}); not reconciling")
        return {"teammates": [], "messages": 0}
    return merge(exp, db)


def merge(exp: dict[str, Any], db: Path, revive: tuple[str, ...] = ()) -> dict[str, Any]:
    """Add the export's teammates/sessions/messages that ``db`` lacks (only adds). Tombstoned ids are skipped unless
    listed in ``revive`` (then their tombstone is removed, as POST /v1/teammates with restore: true does).
    The harness must not be running on ``db``."""
    res: dict[str, Any] = {"teammates": [], "messages": 0}
    c = sqlite3.connect(str(db), timeout=10)
    try:
        if not _cols(c, "teammates"):
            return res  # schema not there yet (harness never ran); nothing to merge into
        dead = {r[0] for r in c.execute("SELECT id FROM teammate_tombstones")} if _cols(c, "teammate_tombstones") \
            else set()
        dead |= set(exp.get("deleted") or [])
        for tid in revive:
            if _cols(c, "teammate_tombstones"):
                c.execute("DELETE FROM teammate_tombstones WHERE id=?", (tid,))
            dead.discard(tid)
        if revive:
            c.commit()
        have = {r[0] for r in c.execute("SELECT id FROM teammates")}
        mcols = _cols(c, "messages")
        has_fts = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone())
        has_sessions = bool(_cols(c, "sessions"))
        with c:
            for e in exp.get("teammates") or []:
                t = e.get("teammate") or {}
                tid = str(t.get("id") or "")
                if not tid or tid in dead:
                    continue
                now = time.time()
                if tid not in have:
                    c.execute("INSERT INTO teammates(id,workspace,profile,created,updated) VALUES(?,?,?,?,?)",
                              (tid, t.get("workspace") or "", json.dumps(t), t.get("created") or now,
                               t.get("updated") or now))
                    res["teammates"].append(tid)
                sid = SESSION_PREFIX + tid
                s = e.get("session") or {}
                if has_sessions:
                    c.execute("INSERT OR IGNORE INTO sessions(id,title,project,model,created,updated) "
                              "VALUES(?,?,?,?,?,?)", (sid, s.get("title") or "", s.get("project") or "",
                                                      s.get("model") or "", s.get("created") or now,
                                                      s.get("updated") or now))
                if not mcols:
                    continue
                seen = {(r[0], r[1], r[2], round(float(r[3] or 0), 3)) for r in
                        c.execute("SELECT role,kind,text,ts FROM messages WHERE session=?", (sid,))}
                for m in e.get("messages") or []:
                    key = (m.get("role") or "", m.get("kind") or "", m.get("text") or "",
                           round(float(m.get("ts") or 0), 3))
                    if key in seen:
                        continue
                    row = {"session": sid, "role": key[0], "kind": key[1], "text": key[2],
                           "files": json.dumps(m.get("files") or []), "ts": m.get("ts") or now,
                           "status": m.get("status") or ""}
                    row = {k: v for k, v in row.items() if k in mcols}
                    cur = c.execute(f"INSERT INTO messages({','.join(row)}) VALUES({','.join('?' * len(row))})",
                                    tuple(row.values()))
                    if has_fts:
                        c.execute("INSERT INTO messages_fts(text,session,role,mid) VALUES(?,?,?,?)",
                                  (key[2], sid, key[0], cur.lastrowid))
                    seen.add(key)
                    res["messages"] += 1
    except sqlite3.Error as e:
        _log(f"arcmate reconcile failed ({e}); the restored DB is unchanged")
        return {"error": str(e), "teammates": [], "messages": 0}
    finally:
        c.close()
    if res["teammates"] or res["messages"]:
        _log(f"reconciled arcmate.sqlite from the live-harness export: +{len(res['teammates'])} teammate(s) "
             f"{res['teammates']}, +{res['messages']} message(s)")
    return res


def diagnose(home: Path, proc: Path = Path("/proc")) -> dict[str, Any]:
    """Running `arcmate serve` processes and their arcmate.sqlite* fds (deleted / other inode)."""
    out: dict[str, Any] = {"serve_pids": [], "stale_fds": []}
    if not proc.is_dir():
        return out
    db = home / "arcmate.sqlite"
    try:
        ino = db.stat().st_ino
    except OSError:
        ino = None
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"arcmate" not in argv or b"serve" not in argv:
            continue
        out["serve_pids"].append(int(p.name))
        try:
            fds = list((p / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                tgt = os.readlink(fd)
            except OSError:
                continue
            if "arcmate.sqlite" not in tgt:
                continue
            bad = tgt.endswith(" (deleted)")
            if not bad and tgt == str(db) and ino is not None:
                try:
                    bad = fd.stat().st_ino != ino
                except OSError:
                    pass
            if bad:
                out["stale_fds"].append(f"{p.name}:{tgt}")
    return out
