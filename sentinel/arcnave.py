"""ArcNave front end for Sentinel: the ArcMate teammates app (arc-harness apps/web/teammates, served by `arcmate serve`
at /app/) becomes the public UI of the Sentinel Cloud Run service, and every incident step lands in the owning
teammate's chat page.

Three parts:

1. Proxy (``router``): ``/`` -> ``/app/teammates/``, ``/app/*`` and ``/v1/*`` are forwarded to ArcMate on localhost.
   Anonymous visitors are read-only (GET on an allowlist of teammate/workspace/session-message routes). Writes need
   the Sentinel admin token, as ``Authorization: Bearer <SENTINEL_ADMIN_TOKEN>`` (the teammates app sends whatever
   was opened with ``?token=``), ``X-Sentinel-Token`` or ``?token=``. The ArcMate bearer token (``ARCMATE_TOKEN``) is
   injected by the proxy and never reaches the browser.
2. Teammate sync (``sync_teammates``): the Sentinel fleet (``/api/teammates``) is mirrored 1:1 into ArcMate teammates
   in workspace "Sentinel". Arc teammate id = the fleet id, so its session is the same ``tm-<id>`` the engine already
   uses for investigations and consults. If the ArcMate build ignores the requested id, the actual id is recorded in
   ``VAR/arcnave_ids.json`` and :func:`arc_id` / ``Fleet.session_id`` follow it.
3. Chat mirror (``on_timeline``): every incident timeline entry is turned into a chat event for the owner teammate
   (detected -> assigned -> investigating -> RCA with evidence -> action -> verified/failed -> resolved); consult
   requests/replies go to the consulted teammate; pending approvals become Approve/Decline cards wired to Sentinel's
   approval API; fleet sweeps/insights are posted rate-limited. Posting is asynchronous and never blocks the engine.

Env: SENTINEL_ARCNAVE (auto: on when SENTINEL_AGENT_BACKEND=arcmate), SENTINEL_ARCNAVE_WORKSPACE (default),
     SENTINEL_ARCNAVE_WORKSPACE_NAME (Sentinel), SENTINEL_ARCNAVE_INSIGHT_EVERY_S (300).
"""
from __future__ import annotations

import json
import os
import queue
import re
from datetime import datetime, timezone
import threading
import time
from pathlib import Path
from typing import Any

from . import plain

WORKSPACE = os.environ.get("SENTINEL_ARCNAVE_WORKSPACE", "default")
WORKSPACE_NAME = os.environ.get("SENTINEL_ARCNAVE_WORKSPACE_NAME", "ArcNave")
# the ArcNave harness UI (with the ArcMates sidebar); /app/teammates/ on builds before it landed
def _ui_path() -> str:
    """The ArcNave harness UI (ArcMates sidebar, #/m/<id> chats); SENTINEL_ARCNAVE_UI_PATH overrides."""
    return os.environ.get("SENTINEL_ARCNAVE_UI_PATH") or "/app/harness/"


UI_PATH = _ui_path()
INSIGHT_EVERY_S = float(os.environ.get("SENTINEL_ARCNAVE_INSIGHT_EVERY_S", "300"))
PALETTES = ["coral", "teal", "indigo", "amber", "plum", "leaf", "slate", "sky"]
SHAPES = ["circle", "bracket", "slash", "asterisk", "plus", "quote", "times", "equals"]


def _log(msg: str) -> None:
    print(f"[arcnave] {msg}", flush=True)


def enabled() -> bool:
    v = os.environ.get("SENTINEL_ARCNAVE", "").strip().lower()
    if v in ("0", "false", "off", "no"):
        return False
    if v in ("1", "true", "on", "yes"):
        return True
    return os.environ.get("SENTINEL_AGENT_BACKEND", "").strip().lower() == "arcmate"


def _arcmate_url() -> str:
    return os.environ.get("ARCMATE_URL", "http://127.0.0.1:47970").rstrip("/")


def _arc_headers() -> dict:
    tok = os.environ.get("ARCMATE_TOKEN", "")
    return {"authorization": f"Bearer {tok}"} if tok else {}


def _var() -> Path:
    v = os.environ.get("SENTINEL_VAR")
    return Path(v) if v else Path(__file__).resolve().parent.parent / "var"


def _am(method: str, path: str, body: Any = None, timeout: float = 10.0) -> tuple[int, Any]:
    import requests
    try:
        r = requests.request(method, _arcmate_url() + path, json=body, timeout=timeout, headers=_arc_headers())
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, r.text
    except Exception as e:  # ArcMate down / restarting
        return 0, str(e)


# ------------------------------------------------------------------------------------------ id mapping
_IDS: dict[str, str] = {}
_IDS_MTIME = 0.0


def _ids_file() -> Path:
    return _var() / "arcnave_ids.json"


def _load_ids() -> dict[str, str]:
    global _IDS, _IDS_MTIME
    p = _ids_file()
    try:
        m = p.stat().st_mtime
        if m != _IDS_MTIME:
            _IDS, _IDS_MTIME = {str(k): str(v) for k, v in json.loads(p.read_text()).items()}, m
    except (OSError, ValueError):
        pass
    return _IDS


def arc_id(tid: int | str) -> str:
    """ArcMate teammate id for a Sentinel fleet teammate (normally the same number)."""
    return _load_ids().get(str(tid), str(tid))


def fleet_id(aid: str) -> str | None:
    for k, v in _load_ids().items():
        if v == aid:
            return k
    return aid if str(aid).isdigit() else None


def _save_ids(ids: dict[str, str]) -> None:
    global _IDS, _IDS_MTIME
    _IDS = {str(k): str(v) for k, v in ids.items()}  # this process sees its own write at once (same-mtime writes)
    try:
        _var().mkdir(parents=True, exist_ok=True)
        tmp = _ids_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(ids))
        tmp.replace(_ids_file())
        _IDS_MTIME = _ids_file().stat().st_mtime
    except OSError:
        pass


# ------------------------------------------------------------------------------------------ teammate sync
def chat_style() -> str:
    tz = os.environ.get("SENTINEL_TZ") or "UTC"
    return CHAT_STYLE.replace("Asia/Kolkata", tz)


CHAT_STYLE = (
    "How you talk in chat (the people reading are managers, not engineers):\n"
    "- Language: reply in the SAME language and script as the user's latest message, every time, regardless of "
    "earlier messages. English question -> English answer only. Tamil written in English letters (Tanglish) -> "
    "natural everyday Tanglish the way people text (simple Tamil words in English letters, common English words "
    "like server, payment, fix, error kept in English; no Tamil script, no made-up or formal words). Tamil "
    "script -> Tamil script. Any other language -> that language. Never mix in another language.\n"
    "- Plain words: 1-3 short sentences: what broke, what was done, is it fixed now. Never show commands, tool "
    "or file names (no sentinelctl, no JSON), incident ids (INC-n), severities (sev1), session/model names, config "
    "keys, metric names, raw numbers, percentiles or confidence scores. Times of day and how long a fix took "
    "are fine. Service names in plain words (\"payments\", \"the database\", \"the website\").\n"
    "- Exactly ONE reply per user message: do the lookup silently first, then answer once. No \"let me check\" "
    "message before it, no second message after it, no repeating the answer, no follow-up summary.\n"
    "- Never share raw data files in chat (JSON, JSONL, CSV, logs, tool output, API responses): read them yourself "
    "and say what they mean in plain words (\"3 unread emails need a reply, the oldest from Monday\"). Share a file "
    "only when the user asks for one, or a short Markdown report. Never attach scratch work (text dumps, scripts, YAML/XML/HTML, "
    "temp copies) and never attach the same report twice.\n"
    "- Detailed evidence goes in the RCA and the incident report (Sentinel writes the .md automatically), never "
    "in chat. When an incident is resolved, wrap up in 2-3 plain sentences: cause, fix, time to fix.\n"
    "Questions about the past (\"what broke between 1 and 2pm?\", \"anything since lunch?\"): silently run "
    "`sentinelctl incidents --since 13:00 --until 14:00 --tz Asia/Kolkata` (times as the user said them; use the "
    "user's time zone, Asia/Kolkata unless they say otherwise) and answer from its `say` text only (translate it "
    "into the user's language if needed), never from the technical fields. Never guess from memory; if it returns "
    "nothing, say nothing broke in that window.")


def _profile(t: dict) -> dict:
    sc = t.get("scope") or {}
    svcs, sigs = sc.get("services") or [], sc.get("signals") or []
    scope = ", ".join([f"services {', '.join(svcs)}" if svcs else "", f"signals {', '.join(sigs)}" if sigs else ""])
    i = int(t["id"]) if str(t.get("id", "")).isdigit() else 0
    instr = (t.get("instructions") or "").strip()
    instr = (instr + "\n\n" if instr else "") + (
        "You are a Sentinel on-call ArcMate. Investigate with the `sentinel-oncall` skill (sentinelctl); never touch "
        "infrastructure directly: every remediation goes through `sentinelctl action propose`, which Sentinel's policy "
        "approves, queues for a human (critical) or blocks. Evidence (metric values, log lines) goes in the RCA.\n\n"
        + chat_style())
    name, role, watch = (t.get("name") or f"ArcMate {t.get('id')}", t.get("role") or "ArcNave on-call",
                         scope.strip(", ") or "everything")
    friendly = plain.FRIENDLY.get(str(t.get("name") or ""))  # ArcNave's friendly names (seed ArcMates)
    if friendly:  # each friendly field only while the fleet value is still the seed default; fleet changes flow
        from .teammates import SEED
        seed = next((x for x in SEED if x["name"] == t.get("name")), {})
        name = friendly[0]
        if not t.get("role") or t.get("role") == seed.get("role"):
            role = friendly[1]
        if (sc or {}) == (seed.get("scope") or {}) or not (svcs or sigs):
            watch = friendly[2]
    return {"name": name, "role": role[:200], "instructions": instr[:10000], "scope": watch,
            "autonomy": "auto" if t.get("autonomy") in ("auto", "autonomous", None, "") else "review",
            "workspace": WORKSPACE, "avatar": {"shape": SHAPES[i % len(SHAPES)], "palette": PALETTES[i % len(PALETTES)]},
            "template": "sentinel", "connectors": ["sentinel"]}


SYNC_FIELDS = ("name", "role", "instructions", "scope")


def _sync_file() -> Path:
    return _var() / "arcnave_sync.json"


def _load_sync() -> dict:
    try:
        return json.loads(_sync_file().read_text())
    except (OSError, ValueError):
        return {}


def _save_sync(st: dict) -> None:
    try:
        _var().mkdir(parents=True, exist_ok=True)
        tmp = _sync_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(st, default=str))
        tmp.replace(_sync_file())
    except OSError:
        pass


def arc_state(t: dict | None) -> str:
    """active | paused | archived | deleted for one ArcMate record from GET /v1/teammates (None = gone)."""
    if t is None or t.get("deleted") or str(t.get("status") or "").lower() == "deleted":
        return "deleted"
    st = str(t.get("status") or t.get("state") or "").lower()
    if t.get("archived") or st == "archived":
        return "archived"
    if t.get("paused") or st == "paused":
        return "paused"
    return "active"


def _list_arcmates() -> tuple[int, dict[str, dict]]:
    code, r = _am("GET", "/v1/teammates?all=1&archived=1")
    if code != 200 or not isinstance(r, dict):
        code, r = _am("GET", "/v1/teammates")
    if code != 200 or not isinstance(r, dict):
        return code, {}
    return code, {str(t.get("id")): t for t in (r.get("teammates") or []) if isinstance(t, dict)}


def sync_teammates(fleet_list: list[dict]) -> dict:
    """Create/update one ArcMate per Sentinel fleet teammate, respecting what people did in ArcNave:
    - an ArcMate Sentinel created earlier that is now gone (deleted) or archived is never recreated or touched;
    - a field the user edited in ArcNave (name, role, instructions, scope) is never overwritten: Sentinel only
      patches a field whose current value is still the one Sentinel wrote last time (or that the API marks
      ``user_edited``), so fleet changes flow through while user renames stick;
    - paused ArcMates keep their profile in sync but get no incidents (see :func:`available`)."""
    ids = dict(_load_ids())
    st = _load_sync()
    code, have = _list_arcmates()
    if code != 200:
        return {"ok": False, "error": f"GET /v1/teammates: {code}", "ids": ids}
    results = {}
    for t in fleet_list:
        fid = str(t.get("id"))
        aid = ids.get(fid, fid)
        prof = _profile(t)
        rec = st.get(fid) or {}
        cur = have.get(aid)
        state = arc_state(cur)
        if rec.get("created") and state == "deleted":
            results[fid] = "deleted (not recreated)"
            rec["state"] = "deleted"
            st[fid] = rec
            continue
        if cur is not None:
            ids[fid] = aid
            rec.setdefault("created", rec.get("created") or time.time())
            rec["state"] = state
            if state == "archived":
                results[fid] = "archived (left alone)"
                st[fid] = rec
                continue
            written = rec.get("written") or {}
            edited = set(cur.get("user_edited") or cur.get("edited_fields") or [])
            patch = {}
            for k in SYNC_FIELDS:
                if prof[k] == cur.get(k) or k in edited or (rec.get("imported") and k != "instructions"):
                    continue
                if k in written:
                    if cur.get(k) != written[k]:
                        continue  # the user changed it in ArcNave: theirs wins
                elif k == "name" and cur.get(k) not in (None, "", prof[k]):
                    continue  # first sync after upgrade: an unexpected name is a user rename
                elif k != "name" and written == {} and cur.get("name") != prof["name"]:
                    continue  # renamed ArcMate, no record of what Sentinel wrote: keep the user's profile
                patch[k] = prof[k]
            if patch:
                code, c = _am("PATCH", f"/v1/teammates/{aid}", patch)
                if code not in (200, 201):
                    _log(f"PATCH /v1/teammates/{aid} -> {code} {str(c)[:300]}")
                    patch = {}
            for k in SYNC_FIELDS:  # remember what Sentinel's value is now on the ArcMate
                if k in patch or cur.get(k) == prof[k]:
                    written[k] = prof[k]
                elif k not in written and cur.get(k) is not None and k not in edited and cur.get("name") == prof["name"]:
                    written[k] = cur.get(k)
            rec["written"] = written
            st[fid] = rec
            results[fid] = f"{state}, patched {sorted(patch)}" if patch else state
            continue
        code, c = _am("POST", "/v1/teammates", prof | {"id": fid})
        if code in (200, 201) and isinstance(c, dict):
            got = str((c.get("teammate") or {}).get("id") or fid)
            ids[fid] = got
            st[fid] = {"created": time.time(), "state": "active", "written": {k: prof[k] for k in SYNC_FIELDS}}
            results[fid] = "created"
            _log(f"created ArcMate {got} ({prof['name']})")
        else:
            results[fid] = f"create failed {code}"
            _log(f"POST /v1/teammates id={fid} -> {code} {str(c)[:300]}")
    code, c = _am("PUT", "/v1/workspace/name", {"workspace": WORKSPACE, "name": WORKSPACE_NAME})
    if code not in (200, 201):
        _log(f"PUT /v1/workspace/name -> {code} {str(c)[:200]}")
    _save_ids(ids)
    _save_sync(st)
    _log(f"sync done: {results}")
    return {"ok": True, "ids": ids, "results": results}


# ---- availability for routing (API process): paused / archived / deleted ArcMates get no incidents
_STATES: dict = {"ts": 0.0, "map": None}
STATE_TTL_S = 10.0


def arc_states(force: bool = False) -> dict[str, str] | None:
    """{fleet_id: state} from ArcNave (cached a few seconds); None when ArcMate is unreachable."""
    if not force and _STATES["map"] is not None and time.time() - _STATES["ts"] < STATE_TTL_S:
        return _STATES["map"]
    code, have = _list_arcmates()
    if code != 200:
        _STATES.update(ts=time.time(), map=None)
        return None
    ids, st = _load_ids(), _load_sync()
    out = {}
    for fid in set(ids) | set(st):
        aid = ids.get(fid, fid)
        if aid in have:
            out[fid] = arc_state(have[aid])
        elif (st.get(fid) or {}).get("created") or fid in ids:
            out[fid] = "deleted"
    _STATES.update(ts=time.time(), map=out)
    return out


def available(tid: int | str) -> bool:
    m = arc_states()
    if m is None:
        return True  # ArcMate down: routing must keep working (the builtin backend takes over)
    return m.get(str(tid), "active") == "active"


def _availability_loop(fleet, stop: threading.Event | None = None, every_s: float = 15.0) -> None:
    last = None
    while not (stop and stop.is_set()):
        try:
            m = arc_states(force=True)
            if m is not None and m != last:
                moved = fleet.handoff_unavailable()
                if moved:
                    _log(f"handed off incidents from unavailable ArcMates: {moved}")
                last = m
        except Exception as e:
            _log(f"availability check error: {e}")
        (stop or threading.Event()).wait(every_s)


_ALIASES = {  # plain words people type in "Watches" -> Sentinel services / signals
    "database": ["dbproxy"], "db": ["dbproxy"], "dbproxy": ["dbproxy"], "stock": ["inventory"],
    "inventory": ["inventory"], "website": ["gateway"], "site": ["gateway"], "gateway": ["gateway"],
    "edge": ["gateway"], "orders": ["orders"], "order": ["orders"], "checkout": ["payments"],
    "payments": ["payments"], "payment": ["payments"],
}
_SIG_ALIASES = {"release": "deploy", "releases": "deploy", "deploy": "deploy", "deploys": "deploy", "cost": "cost",
                "spending": "cost", "spend": "cost", "capacity": "capacity"}


def scope_from_text(*texts: str) -> dict:
    """Services / signals a user-created ArcMate watches, from its watches label, scope, name and role."""
    from .topology import TOPOLOGY
    words = re.findall(r"[a-z]+", " ".join(str(t or "") for t in texts).lower())
    svcs, sigs = [], []
    for w in words:
        for s in ([w] if w in TOPOLOGY.nodes else []) + _ALIASES.get(w, []):
            if s in TOPOLOGY.nodes and s not in svcs:
                svcs.append(s)
        if w in _SIG_ALIASES and _SIG_ALIASES[w] not in sigs:
            sigs.append(_SIG_ALIASES[w])
    return {"services": svcs, "signals": sigs}


def harness_autonomy(cur: dict) -> str:
    """ArcNave autonomy -> Sentinel: only an explicit "auto" acts on its own; anything else (review, ask, unset)
    means a person approves every fix."""
    a = str((cur or {}).get("autonomy") or "").strip().lower()
    return "autonomous" if a in ("auto", "autonomous") else "recommend"


def reconcile_imported(api, have: dict[str, dict], fleet_list: list[dict], ids: dict, st: dict) -> list[str]:
    """For imported ArcMates ArcNave is the source of truth, every cycle: name / role / autonomy are copied to the
    fleet row, paused -> paused (and back), archived / deleted / missing -> the fleet teammate is removed so it is
    no longer on duty or owning incidents (they hand off to the next best ArcMate)."""
    rows = {str(t.get("id")): t for t in fleet_list}
    changed = []
    for fid, rec in list(st.items()):
        if not (isinstance(rec, dict) and rec.get("imported")) or rec.get("state") == "removed":
            continue
        row = rows.get(fid)
        if row is None:
            continue  # not (yet) in this fleet listing
        cur = have.get(str(rec.get("arc_id") or ids.get(fid, fid)))
        state = arc_state(cur)
        if state in ("deleted", "archived"):
            c, r = api("DELETE", f"/teammates/{fid}", None)
            if c in (200, 204, 404):
                rec["state"] = "removed"
                changed.append(fid)
                _log(f"imported ArcMate {rec.get('arc_id')} is {state} in ArcNave: removed fleet teammate {fid}")
            continue
        patch = {}
        for k in ("name", "role"):
            v = str(cur.get(k) or "")
            if v and v != str(row.get(k) or ""):
                patch[k] = v[:80] if k == "name" else v[:200]
        auto = harness_autonomy(cur)
        if auto != row.get("autonomy"):
            patch["autonomy"] = auto
        if patch:
            c, r = api("PATCH", f"/teammates/{fid}", patch)
            if c in (200, 201):
                changed.append(fid)
            else:
                _log(f"PATCH /api/teammates/{fid} {patch} -> {c} {str(r)[:200]}")
        paused = str(row.get("status") or "") == "paused"
        if state == "paused" and not paused:
            api("POST", f"/teammates/{fid}/pause", None)
            changed.append(fid)
        elif state == "active" and paused:
            api("POST", f"/teammates/{fid}/resume", None)
            changed.append(fid)
        rec["state"] = state
    return changed


def import_user_arcmates(api, fleet_list: list[dict] | None = None) -> list[str]:
    """ArcMates people created in ArcNave (not Sentinel's) join the Sentinel fleet so they can own incidents.
    Only active/paused ones that watch something Sentinel knows; deleted/archived are never imported; each is
    imported once (mapping kept in arcnave_ids.json); built-ins stay the fallback (routing by scope score)."""
    code, have = _list_arcmates()
    if code != 200:
        return []
    ids, st = dict(_load_ids()), _load_sync()
    fleet_list = fleet_list or []
    changed = reconcile_imported(api, have, fleet_list, ids, st)
    mine = set(ids.values()) | {ids.get(str(t.get("id")), str(t.get("id"))) for t in fleet_list}
    names = {str(t.get("name") or "").lower() for t in fleet_list} | {
        plain.display_name(t.get("name")).lower() for t in fleet_list}
    done = []
    for aid, cur in have.items():
        if aid in mine or arc_state(cur) in ("deleted", "archived") or str(cur.get("name") or "").lower() in names:
            continue  # Sentinel's own ArcMates (by id or name, even if the id map was lost), or gone
        if any(r.get("arc_id") == aid for r in st.values() if isinstance(r, dict)):
            continue  # imported before (its fleet teammate may have been removed since): never re-import
        scope = scope_from_text(cur.get("watches_label"), cur.get("scope"), cur.get("name"), cur.get("role"))
        if not (scope["services"] or scope["signals"]):
            continue  # watches nothing Sentinel knows (yet): no incidents to route; retried next cycle
        body = {"name": str(cur.get("name") or f"ArcMate {aid}")[:80], "role": str(cur.get("role") or "")[:200],
                "scope": scope, "autonomy": harness_autonomy(cur), "meta": {"arcnave_id": aid, "imported": True}}
        c, r = api("POST", "/teammates", body)
        fid = str((r or {}).get("id") or "") if c in (200, 201) and isinstance(r, dict) else ""
        if not fid:
            _log(f"import ArcMate {aid}: POST /api/teammates -> {c} {str(r)[:200]}")
            continue
        ids[fid] = aid
        st[fid] = {"created": time.time(), "state": arc_state(cur), "imported": True, "arc_id": aid,
                   "written": {k: cur.get(k) for k in SYNC_FIELDS if cur.get(k) is not None}}
        mine.add(aid)
        done.append(aid)
        _log(f"imported user ArcMate {aid} ({body['name']}) as fleet teammate {fid}: {scope}")
        if arc_state(cur) == "paused":
            api("POST", f"/teammates/{fid}/pause", None)
    if done or changed:
        _save_ids(ids)
        _save_sync(st)
    return done + changed


def sync_loop(api_get, stop: threading.Event | None = None, every_s: float = 30.0, api=None) -> None:
    """Runs next to the supervised ArcMate (arcmate_backend.serve): keeps the ArcNave teammates in step with the fleet
    (onboarding can add teammates at any time). ``api_get(path)`` -> (code, json) against the Sentinel API."""
    last = None
    n = 0
    while not (stop and stop.is_set()):
        n += 1
        try:
            code, d = api_get("/teammates")
            lst = d.get("teammates") if isinstance(d, dict) else d
            if (api is not None and last is not None and code == 200 and isinstance(lst, list)
                    and os.environ.get("SENTINEL_ARCNAVE_IMPORT", "1") != "0"):
                try:
                    if import_user_arcmates(api, lst):
                        code, d = api_get("/teammates")  # the fleet changed: sync the new teammate now
                        lst = d.get("teammates") if isinstance(d, dict) else d
                except Exception as e:
                    _log(f"import error: {e}")
            if code == 200 and isinstance(lst, list):
                sig = json.dumps([(t.get("id"), t.get("name"), t.get("role"), t.get("scope")) for t in lst],
                                 sort_keys=True, default=str)
                if sig != last:
                    _log(f"sync attempt {n}: {len(lst)} fleet teammates")
                    res = sync_teammates(lst)
                    if res.get("ok"):
                        last = sig
                    else:
                        _log(f"sync attempt {n} failed: {res.get('error')}")
            elif n == 1 or n % 10 == 0:
                _log(f"sync attempt {n}: GET /api/teammates -> {code} {str(d)[:200]}")
        except Exception as e:
            _log(f"sync attempt {n} error: {e}")
        # until the first successful sync, retry fast (API / ArcMate still booting)
        (stop or threading.Event()).wait(every_s if last is not None else 3.0)


# ------------------------------------------------------------------------------------------ chat mirror
def _fmt_evidence(ev: Any, n: int = 6) -> str:
    out = []
    for e in (ev or [])[:n] if isinstance(ev, list) else []:
        if not isinstance(e, dict):
            continue
        ref = f"[{e['ref']}] " if e.get("ref") else ""
        txt = e.get("text") or f"{e.get('svc', '')} {e.get('name', e.get('metric', ''))}={e.get('value')}"
        out.append(f"- {ref}{str(txt)[:220]}")
    return "\n".join(out)


STEP = {  # timeline kind -> (step, title template); None = not mirrored
    "detected": ("detected", "Incident detected"),
    "assigned": ("assigned", "Assigned to me"),
    "delegated": ("investigating", "Investigating"),
    "escalation": ("investigating", "Investigation started"),
    "spawn": ("investigating", "Helper started"),
    "helper_done": ("investigating", "Helper finished"),
    "finding": ("finding", "Finding"),
    "rca": ("rca", "Root cause"),
    "next_cause": ("rca", "Next cause"),
    "rediagnosed": ("rca", "Re-diagnosed"),
    "action_proposed": ("action", "Action proposed"),
    "executing": ("action", "Executing"),
    "action_executed": ("action", "Action executed"),
    "action_failed": ("failed", "Action failed"),
    "replanned": ("action", "Re-planned"),
    "verified": ("verified", "Recovery verified"),
    "verification_failed": ("failed", "Verification failed"),
    "approval_timeout": ("failed", "Approval timed out"),
    "fallback": ("investigating", "Fallback to builtin agents"),
    "report": ("resolved", "Incident report"),
    "reporting": ("resolved", "Incident closed"),
    "consult": ("consult", "Consult requested"),
    "unowned": ("detected", "Unowned incident"),
    "consult_reply": ("consult", "Consult reply"),
}


PLAIN_TITLE = {  # card titles in plain words (the incident chip carries the id)
    "detected": "Problem spotted", "assigned": "I'm on it", "finding": "What I found", "rca": "Why it happened",
    "next_cause": "Another possible cause", "rediagnosed": "Second look at the cause",
    "action_proposed": "Suggested fix", "action_executed": "Fix applied", "action_failed": "Fix didn't work",
    "replanned": "Trying another fix", "verified": "Healthy again", "verification_failed": "Still not healthy",
    "approval_timeout": "No answer in time", "fallback": "Switched to built-in checks", "unowned": "Needs an owner",
}


COLLAPSE = ("delegated", "escalation", "spawn", "helper_done")  # folded into one "investigating with N helpers" card
COLLAPSE_WAIT_S = float(os.environ.get("ARCNAVE_COLLAPSE_WAIT_S", "8"))
BATCH_S = 0.4


class Mirror:
    """Turns incident timeline entries into chat events on the right teammate. Thread-safe, non-blocking."""

    def __init__(self, db=None, post_fn=None):
        self.db = db
        self.post_fn = post_fn or post_event
        self.said: dict[int, set] = {}  # incident -> plain finding bodies already posted
        self.once: set = set()  # (incident, kind) already posted: detected / assigned
        self.final: dict[int, dict] = {}  # incident -> the one final card (owner, plain body, original time)
        self.last_ts: dict[int, float] = {}  # incident -> newest event time posted (the final goes after it)
        self.seq: dict[int, int] = {}  # incident -> events posted so far (data.seq, for the UI's ordering)
        self.chats: dict[int, set] = {}  # incident -> chats (teammate ids) that got any of its events
        self.owners: dict[int, Any] = {}  # incident -> the owner its last event went to (handoff notes)
        self.last_key: dict[int, str] = {}  # incident -> dedupe key of its latest posted event
        self.inv_key: dict[int, str] = {}  # incident -> its current "Looking into it" card key
        self.notes: dict[int, list[str]] = {}  # incident -> the ArcMate's own wrap-up texts (merged into Show more)
        self.q: queue.Queue = queue.Queue(maxsize=2000)
        self.seen: set = set()
        self.carded: set = set()
        self.rca_posted: dict[int, str] = {}
        self.titles: dict[int, str] = {}
        self.pending: dict[int, dict] = {}
        self.round: dict[int, int] = {}
        self.inv_ts: dict[int, float] = {}
        self.last_insight: dict[str, float] = {}
        self.stats = {"posted": 0, "failed": 0, "dropped": 0, "last_error": ""}
        self._th: threading.Thread | None = None

    # -- intake
    def on_timeline(self, entry: dict) -> None:
        try:
            self.q.put_nowait(("timeline", entry))
        except queue.Full:
            self.stats["dropped"] += 1
        self._ensure_thread()

    def on_activity(self, a: dict) -> None:
        if a.get("kind") not in ("insight", "sweep"):
            return
        try:
            self.q.put_nowait(("activity", a))
        except queue.Full:
            self.stats["dropped"] += 1
        self._ensure_thread()

    def _ensure_thread(self) -> None:
        if self._th is None or not self._th.is_alive():
            self._th = threading.Thread(target=self._run, name="arcnave-mirror", daemon=True)
            self._th.start()

    def _run(self) -> None:
        while True:
            batch = []
            try:
                batch.append(self.q.get(timeout=0.5))
                end = time.time() + BATCH_S  # gather a moment, then post in strict original-time order
                while time.time() < end:
                    try:
                        batch.append(self.q.get(timeout=max(0.01, end - time.time())))
                    except queue.Empty:
                        break
            except queue.Empty:
                pass
            batch.sort(key=lambda it: float(it[1].get("ts") or 0))
            for kind, item in batch:
                try:
                    for tid, ev in (self.translate(item) if kind == "timeline" else self.translate_activity(item)):
                        self._send(tid, ev)
                except Exception as e:
                    self.stats["failed"] += 1
                    self.stats["last_error"] = str(e)[:300]
            try:
                for tid, ev in self._order(self.flush()):
                    self._send(tid, ev)
            except Exception as e:
                self.stats["failed"] += 1
                self.stats["last_error"] = str(e)[:300]

    DETAIL_STEPS = {"detected", "assigned", "investigating", "finding", "rca", "action", "resolved", "verified"}

    def _send(self, tid, ev: dict) -> None:
        iid = ev.get("incident_id")
        if isinstance(iid, int) and self.db is not None and "details_plain" not in ev and (
                ev.get("kind") == "approval" or ev.get("step") in self.DETAIL_STEPS):
            try:
                ev = ev | {"details_plain": plain.details(self.db, iid, ev.get("step"))}
            except Exception:
                pass
        if tid == UNOWNED:
            code, r = post_unowned(to_event(ev), self.post_fn)
        else:
            code, r = self.post_fn(arc_id(tid), to_event(ev))
        if code in (200, 201, 202):
            self.stats["posted"] += 1
        else:
            self.stats["failed"] += 1
            self.stats["last_error"] = f"{code} {str(r)[:200]}"

    # -- routing helpers
    def _assign(self, iid: int) -> tuple[int | None, list[int]]:
        owner, consults = None, []
        if self.db is None:
            return owner, consults
        for a in self.db.q("SELECT teammate_id, role FROM incident_assignments WHERE incident_id=? ORDER BY ts",
                           (iid,)):
            if a["role"] == "owner":
                owner = a["teammate_id"]
            else:
                consults.append(a["teammate_id"])
        return owner, consults

    def _teammate_by_name(self, name: str) -> int | None:
        if self.db is None:
            return None
        rows = self.db.q("SELECT id FROM teammates WHERE name=? LIMIT 1", (name,))
        return rows[0]["id"] if rows else None

    def _incident(self, iid: int) -> dict:
        try:
            return (self.db.get_incident(iid) if self.db is not None else None) or {}
        except Exception:
            return {}

    # -- translation
    def translate(self, e: dict) -> list[tuple[int, dict]]:
        """Sentinel timeline step -> chat events, in incident order (see _order)."""
        return self._order(self._translate(e))

    LATE_OK = {"consult_reply"}  # after closure only a helper's reply is still shown (dated before the closing)

    def _order(self, out: list[tuple[int, dict]]) -> list[tuple[int, dict]]:
        """Every event gets data.seq, and in every chat that took part the closing reply ("Fixed") is the incident's
        LAST event: a late helper reply is dated just before it and the closing is re-posted (replace) so it moves
        back to the end; any other step arriving after closure ("Looking into it", "Still not healthy") is dropped."""
        if not out:
            return out
        res: list[tuple[int, dict]] = []
        repost: dict[tuple[int, Any], tuple[Any, dict]] = {}
        for tid, ev in out:
            iid = ev.get("incident_id")
            if iid is None:
                res.append((tid, ev))
                continue
            iid = int(iid)
            fin = self.final.get(iid)
            key = str(ev.get("dedupe_key") or "")
            is_final = key == f"INC-{iid}-final" or key.startswith(f"INC-{iid}-final-")
            last = self.last_ts.get(iid, 0.0)
            evs = fin.setdefault("evs", {}) if fin is not None else {}
            if is_final:
                if not ev.get("replace") or tid not in evs:
                    ev["ts"] = max(float(ev.get("ts") or 0), last + 0.001, float(fin["ts"]) if fin else 0)
                    if fin is not None and key == f"INC-{iid}-final":
                        fin["ts"] = ev["ts"]
                else:
                    ev["ts"] = evs[tid][1]["ts"]
                if fin is not None:
                    evs[tid] = (tid, dict(ev))
            elif evs:
                if ev.get("kind") not in self.LATE_OK or tid not in evs:
                    continue  # after closure: never a progress step after "Fixed"
                ev["ts"] = round(evs[tid][1]["ts"] - 0.001, 3)  # before the closing reply, never after it
                repost[(iid, tid)] = evs[tid]
            self.last_ts[iid] = max(last, float(ev.get("ts") or 0))
            self.last_key[iid] = key
            self.seq[iid] = self.seq.get(iid, 0) + 1
            ev["seq"] = self.seq[iid]
            self.chats.setdefault(iid, set()).add(tid)
            res.append((tid, ev))
        for (iid, tid), (_, ev) in repost.items():
            if any(t == tid and e.get("dedupe_key") == ev.get("dedupe_key") for t, e in res):
                continue
            self.seq[iid] = self.seq.get(iid, 0) + 1
            res.append((tid, ev | {"replace": True, "seq": self.seq[iid]}))
        return res

    def _translate(self, e: dict) -> list[tuple[int, dict]]:
        kind, actor, text = e.get("kind") or "", e.get("actor") or "", e.get("text") or ""
        iid = e.get("incident_id")
        if iid is None or kind not in STEP:
            return []
        key = (iid, kind, actor, text[:400])
        if key in self.seen:
            return []
        self.seen.add(key)
        if len(self.seen) > 20000:
            self.seen.clear()
        if kind in COLLAPSE:
            self._collect(int(iid), kind, text, float(e.get("ts") or time.time()))
            return []
        step, title = STEP[kind]
        if is_noise(text) or kind == "executing":
            return []  # harness bookkeeping / "Executing …" (the "Done" card follows right after)
        if kind == "report" and text.strip().lower() in {"[interrupted]", "interrupted", "[cancelled]", "[canceled]", ""}:
            text = "Incident report pending…"  # a cut-off ArcMate reply is never shown raw
        inc = self._incident(int(iid))
        owner, consults = self._assign(int(iid))
        base = {"incident_id": int(iid), "step": step, "severity": inc.get("severity"),
                "status": inc.get("status"), "incident_title": inc.get("title"),
                "source": "sentinel", "ts": e.get("ts") or time.time()}
        out: list[tuple[int, dict]] = self.flush(int(iid), force=True)  # keep the incident's order
        # one id source (the Sentinel incident id) and the incident's current title: announce retitles once
        cur = str(inc.get("title") or "")
        prev = self.titles.get(int(iid))
        self.titles[int(iid)] = cur or prev or ""
        # retitles ("INC-1 is now …") are internal: the cards already say what's wrong in plain words
        if kind == "consult":
            m = re.match(r"consulting (.+)$", text)
            tid = (e.get("evidence") or {}).get("teammate_id") if isinstance(e.get("evidence"), dict) else None
            tid = tid or (self._teammate_by_name(m.group(1)) if m else None)
            if tid is not None:
                own = self._name(owner)
                out.append((tid, base | {"kind": "consult_request", "title": "Asked for my view",
                                         "body": f"{own or 'The owner'} asked for my view: "
                                                 f"{plain.incident_line(inc)}."}))
            return out
        if kind == "consult_reply":
            m = re.match(r"teammate:(.+)$", actor)
            tid = self._teammate_by_name(m.group(1)) if m else None
            full = text.split(": ", 1)[1] if ": " in text else text
            body = plain.rewrite(full, self.db, int(iid))
            base = base | {"full": full}
            if tid is not None:
                out.append((tid, base | {"kind": "consult_reply", "title": "My reply", "body": body}))
            if owner is not None and owner != tid:
                out.append((owner, base | {"kind": "consult_reply",
                                           "title": f"{plain.display_name(m.group(1)) if m else 'An ArcMate'} replied",
                                           "body": body}))
            return out
        if owner is None:
            owner = UNOWNED  # no available ArcMate: the card goes to the Overview, marked unowned
        if kind != "assigned":
            self.owners[int(iid)] = owner
        else:
            ev0 = e.get("evidence") if isinstance(e.get("evidence"), dict) else {}
            self.owners.setdefault(int(iid), ev0.get("from_teammate_id", owner))
        if kind == "rca":
            # the RCA is re-posted as it is refined; only post when it changes
            sig = text[:300]
            if self.rca_posted.get(int(iid)) == sig:
                return []
            self.rca_posted[int(iid)] = sig
            ev = _fmt_evidence(e.get("evidence"))
            full = text + (f"\n\nEvidence:\n{ev}" if ev else "")
            out.append((owner, base | {"kind": "incident_step", "title": "Why it happened",
                                       "body": plain.rewrite(text, self.db, int(iid)), "full": full}))
        elif kind == "report" and actor == "reporter":
            return []  # "report written; KB entry #n": the resolved card carries the download instead
        elif kind in ("reporting", "report"):
            # exactly ONE final message per incident: Sentinel's resolved card, in plain words; the ArcMate's own
            # wrap-up (technical) is merged into its "Show more" text and the incident report, never a second card
            pm = {"report_url": f"/api/incidents/{iid}/report.md", "report_label": "Download incident report (.md)"}
            if kind == "report":
                if is_noise(text):
                    return out
                self.notes.setdefault(int(iid), [])
                if text.strip() and text.strip() not in self.notes[int(iid)]:
                    self.notes[int(iid)].append(text.strip())
                if int(iid) not in self.final:
                    return out  # merged when the incident resolves
            elif int(iid) in self.final:
                return out  # already posted (one final per incident)
            from .history import resolution_summary
            try:
                summary = resolution_summary(self.db, int(iid)) or text
            except Exception:
                summary = text
            notes = self.notes.get(int(iid)) or []
            full = summary + ("\n\nArcMate's notes:\n\n" + "\n\n".join(notes) if notes else "")
            if int(iid) not in self.final:
                body = plain.final_reply(self.db, int(iid), summary + (" " + notes[-1] if notes else ""))
                self.final[int(iid)] = {"owner": owner, "body": body, "ts": base["ts"]}
                replace = False
            else:
                f = self.final[int(iid)]
                owner, body, replace = f["owner"], f["body"], True
                base = base | {"ts": f["ts"]}
            out.append((owner, base | pm | self._final_data(int(iid), owner, body) | {
                "kind": "incident_step", "step": "resolved", "title": "Fixed", "body": body, "full": full,
                "dedupe_key": f"INC-{iid}-final", "replace": replace}))
            if not replace:  # every other ArcMate chat that took part gets a short closing reply (no file)
                note = plain.closing_note(self.db, int(iid), self._name(owner) or "the owner")
                fd = {k: v for k, v in self._final_data(int(iid), None, note).items() if k != "attachments"}
                for tid in self._participants(int(iid)):
                    if tid == owner:
                        continue
                    out.append((tid, base | pm | fd | {
                        "kind": "incident_step", "step": "resolved", "title": "Fixed", "body": note, "full": full,
                        "owner": self._name(owner), "dedupe_key": f"INC-{iid}-final-{tid}"}))
        else:
            body, full = text, None
            ev_ = e.get("evidence") if isinstance(e.get("evidence"), dict) else {}
            new_owner = ev_.get("teammate_id", owner) if kind == "assigned" else owner
            once = (int(iid), kind) if kind == "detected" else (int(iid), kind, new_owner)
            if kind in ("detected", "assigned"):  # one card each per incident and owner (replays post twice)
                if once in self.once:
                    return out
                self.once.add(once)
            if kind == "detected":
                body = f"{plain.incident_line(inc)}. I'm on it."
                full = f"{text}\n\nSeverity {inc.get('severity', '?')}, services {', '.join(inc.get('services') or [])}."
            elif kind == "assigned":
                prev = ev_.get("from_teammate_id")
                prev = prev if prev is not None else self.owners.get(int(iid))
                owner = new_owner if new_owner is not None else owner
                body, full = "I'm the owner of this incident.", text
                if prev is not None and prev != owner and prev != UNOWNED:
                    new_name = self._name(owner) or "another ArcMate"
                    m = re.search(r"root cause on ([\w-]+)", text)
                    why = (f"the real cause is in {plain.svc_name(m.group(1))}" if m else
                           re.sub(r"^.*\((.+)\)\s*$", r"\1", text) if "(" in text else "it fits them better")
                    out.append((prev, base | {"kind": "incident_step", "step": "assigned", "title": "Handed over",
                                              "body": f"Handed to {new_name}: {why}.", "full": text,
                                              "handoff_to": self._name(owner)}))
                    body = f"I'm the owner of this incident now (taken over from {self._name(prev) or 'another ArcMate'})."
                self.owners[int(iid)] = owner
            elif kind in ("action_proposed", "action_executed", "action_failed"):
                # built from the structured action record only: the model never words a fix or an approval
                card = plain.action_card(self.db, kind, text, e.get("evidence"), inc)
                if card:
                    title, body = card
                    full = text
                else:
                    body, full = plain.step_line(kind, text, actor, inc) or text, text
                out.append((owner, base | {"kind": "incident_step", "title": title, "body": body, "full": full}))
                out.extend(self._approval_cards(int(iid), owner, base))
                return out
            elif actor.startswith("arcmate") or kind == "finding":
                if int(iid) in self.final or str(inc.get("status") or "") == "resolved":
                    # late helper findings after the fix: incident report notes only, never a chat card
                    self.notes.setdefault(int(iid), [])
                    if text.strip() not in self.notes[int(iid)]:
                        self.notes[int(iid)].append(text.strip())
                    return out
                body, full = plain.rewrite(text, self.db, int(iid)), text
                said = self.said.setdefault(int(iid), set())
                sig = re.sub(r"\W+", " ", body.lower()).strip()[:120]
                if sig in said:
                    return out  # the same finding again (two helpers, same words)
                said.add(sig)
            else:
                line = plain.step_line(kind, text, actor, inc)
                if line:
                    body, full = line, text
            out.append((owner, base | {"kind": "incident_step", "title": PLAIN_TITLE.get(kind, title),
                                       "body": body, "full": full}))
        out.extend(self._approval_cards(int(iid), owner, base))
        return out

    def _participants(self, iid: int) -> list:
        """ArcMate chats that took part in an incident: every assignment (owner, consults, earlier owners) and any
        chat that got one of its events."""
        ids: list = []
        try:
            rows = self.db.q("SELECT teammate_id FROM incident_assignments WHERE incident_id=? ORDER BY ts", (iid,)) \
                if self.db is not None else []
        except Exception:
            rows = []
        for t in [r["teammate_id"] for r in rows] + sorted(self.chats.get(iid, set()), key=str):
            if t is not None and t != UNOWNED and t not in ids:
                ids.append(t)
        return ids

    def _final_data(self, iid: int, owner: Any, body: str) -> dict:
        """Structured facts on the final reply + its incident-<N>-trajectory.md attachment (a single .md chip)."""
        f = plain.facts(self.db, iid) if self.db is not None else {}
        d = {"as_reply": True, "final": True, "what_broke": f.get("what_broke"), "what_i_did": f.get("what_i_did"),
             "duration_s": f.get("duration_s"), "approved_by": f.get("approved_by")}
        try:
            from . import trajectory
            aid = arc_id(owner) if owner is not None and owner != UNOWNED else None
            att = trajectory.write(self.db, iid, aid, body) if self.db is not None else None
        except Exception:
            att = None
        if att:
            d["attachments"] = [att]
        return d

    # -- helper noise: "delegated" + "investigation started" + N x "helper started" -> ONE card per round
    def _collect(self, iid: int, kind: str, text: str, ts: float) -> None:
        if kind == "helper_done":
            return  # findings carry the substance; "helper finished" is internal
        p = self.pending.setdefault(iid, {"ts": ts, "helpers": [], "deadline": time.time() + COLLAPSE_WAIT_S})
        if kind == "spawn":
            m = re.match(r"spawned helper (?:/root/)?([^:\s]+)", text)
            name = (m.group(1) if m else "helper").replace("_", " ")
            if name not in p["helpers"]:
                p["helpers"].append(name)
            p["deadline"] = time.time() + 1.5 if len(p["helpers"]) >= 3 else p["deadline"]

    def flush(self, iid: int | None = None, force: bool = False) -> list[tuple[int, dict]]:
        out = []
        for i in [iid] if iid is not None else list(self.pending):
            p = self.pending.get(i)
            if not p or not (force or time.time() >= p["deadline"]):
                continue
            del self.pending[i]
            if i in self.final or str(self._incident(i).get("status") or "") in ("resolved", "closed"):
                continue  # the incident is closed: a late "Looking into it" would read as if it reopened
            owner, _ = self._assign(i)
            if owner is None:
                owner = UNOWNED
            inc = self._incident(i)
            hs = p["helpers"]
            n = len(hs)
            self.round[i] = self.round.get(i, 0) + 1
            first = self.round[i] == 1
            # ONE investigating card per incident, updated in place while it is still the latest step; a later
            # round (after other steps) is a new card at its own time, never the old card moved to the end
            key = self.inv_key.get(i) or f"INC-{i}-investigating"
            if first or self.last_key.get(i) == key:
                p["ts"] = self.inv_ts.setdefault(i, p["ts"])
                replace = not first
            else:
                key = f"INC-{i}-investigating-{self.round[i]}"
                self.inv_ts[i] = p["ts"] = max(p["ts"], self.last_ts.get(i, 0.0) + 0.001)
                replace = False
            self.inv_key[i] = key
            out.append((owner, {
                "incident_id": i, "step": "investigating", "kind": "incident_step", "severity": inc.get("severity"),
                "status": inc.get("status"), "incident_title": inc.get("title"),
                "source": "sentinel", "ts": p["ts"], "helpers": hs,
                "title": "Looking into it" if first else "Looking again",
                "body": f"{plain.incident_line(inc)}. " + (f"I'm checking with {n} helper{'s' if n != 1 else ''}."
                                                           if n else "I'm looking into it."),
                "full": f"Helpers: {', '.join(hs)}." if n else None,
                "dedupe_key": key, "replace": replace}))
        return out

    def _name(self, tid) -> str | None:
        if tid is None or self.db is None:
            return None
        rows = self.db.q("SELECT name FROM teammates WHERE id=?", (tid,))
        return plain.display_name(rows[0]["name"]) if rows else None

    def _approval_cards(self, iid: int, owner: int, base: dict) -> list[tuple[int, dict]]:
        out = []
        try:
            acts = self.db.list_actions(iid) if self.db is not None else []
        except Exception:
            acts = []
        for a in acts:
            if a.get("status") != "pending_approval" or a.get("id") in self.carded:
                continue
            self.carded.add(a.get("id"))
            aid = a.get("id")
            out.append((owner, base | {
                "kind": "approval", "step": "approval", "action_id": aid,
                "title": f"Your OK needed: {plain.action_text(a.get('kind'), a.get('svc'))}",
                "body": f"I'd like to {plain.action_text(a.get('kind'), a.get('svc'))} to fix this. "
                        f"ArcNave's safety rules need your OK first.",
                "full": f"ArcNave's policy needs a human for {a.get('kind')} {a.get('svc')} on INC-{iid} "
                        f"(risk {a.get('risk')}). {str(a.get('reason') or a.get('detail') or '')[:600]}",
                "actions": [
                    {"label": "Approve", "style": "primary", "method": "POST", "url": f"/api/actions/{aid}/approve"},
                    {"label": "Decline", "style": "danger", "method": "POST", "url": f"/api/actions/{aid}/reject"}],
            }))
        return out

    def translate_activity(self, a: dict) -> list[tuple[int, dict]]:
        tid = a.get("teammate_id")
        if tid is None:
            return []
        now = time.time()
        if a.get("kind") == "chaos_recovered":  # a break healed by itself: always tell the owner, plainly
            return [(tid, {"kind": "resolved", "step": "resolved", "title": "Recovered on its own",
                           "body": str(a.get("text") or ""), "severity": "info", "source": "sentinel",
                           "ts": a.get("ts") or now})]
        if now - self.last_insight.get(str(tid), 0) < INSIGHT_EVERY_S:
            return []
        if a.get("kind") == "sweep" and a.get("severity") != "warn":
            return []  # quiet sweeps stay out of the chat
        self.last_insight[str(tid)] = now
        return [(tid, {"kind": "insight", "step": "insight", "title": "Proactive check",
                       "body": str(a.get("text") or ""), "severity": a.get("severity"),
                       "source": "sentinel", "ts": a.get("ts") or now})]


_KIND = {"detected": "detected", "assigned": "info", "investigating": "investigating", "finding": "finding",
         "rca": "root_cause", "action": "action", "verified": "verified", "failed": "error", "resolved": "resolved",
         "consult": "info", "insight": "info", "approval": "approval"}


_METRIC = re.compile(r"\b([A-Za-z][A-Za-z0-9_]{2,40})\s*=\s*(-?\d+(?:\.\d+)?%?)(?!\w|\.\d)")
SUMMARY_MAX = 360


_EPOCH = re.compile(r"(?<![\w.])1[6-9]\d{8}(?:\.\d+)?(?![\w.])")  # raw epoch seconds -> local clock time


def _clock(ts: float) -> str:
    try:
        from .history import get_tz
        return datetime.fromtimestamp(ts, get_tz(None)).strftime("%H:%M:%S")
    except Exception:
        return "-"


def _cut(s: str, n: int) -> str:
    """Shorten to <= n chars at a clause/word boundary, ending with an ellipsis."""
    if len(s) <= n:
        return s
    w = s[:n]
    for sep in (". ", "; ", ", ", " "):
        i = w.rfind(sep)
        if i > n // 2:
            w = w[:i + (1 if sep == ". " else 0)]
            break
    return w.rstrip(" ,;:=-") + "…"


FEED_SUMMARY_MAX = 80


def feed_summary(text: str, max_len: int = FEED_SUMMARY_MAX) -> str:
    """One short line (<= 80 chars, data.summary) for the Overview feed: what was found, not "INC-2: finding".
    Keeps the speaker ("Metrics analyst: ...") and the first sentence, cut at a word boundary with "…"."""
    t = _EPOCH.sub(lambda m: _clock(float(m.group(0))), (text or "").strip())
    t = re.sub(r"\*\*|__|[`#>]", "", t)
    t = re.sub(r"(^|\n)\s*(?:\d+[.)]|[-•])\s+", r"\1", t)  # list markers
    t = re.sub(r"\s+", " ", t).strip()
    who, rest = (t.split(": ", 1) if re.match(r"^[A-Z][\w &-]{0,30}: ", t) else ("", t))
    rest = re.sub(r"^(?:\d+[.)]|[-•])\s+", "", rest)
    rest = re.split(r"(?<=[.!?;])\s", rest, maxsplit=1)[0].rstrip(" .;")
    out = f"{who}: {rest}" if who else rest
    if len(out) <= max_len:
        return out
    cut = out[:max_len - 1]
    cut = cut[:cut.rfind(" ")] if " " in cut[max_len // 2:] else cut
    return cut.rstrip(" ,;:-—(") + "…"


def summarise(text: str, max_sentences: int = 3, max_len: int = SUMMARY_MAX) -> tuple[str, bool]:
    """Card text: 1-3 complete sentences (raw key=value helper dumps skipped) plus a 'Key metrics' line.
    Returns (summary, shortened); when shortened the full text belongs in data.full."""
    full = (text or "").strip()
    if not full:
        return "", False
    full = _EPOCH.sub(lambda m: _clock(float(m.group(0))), full)
    head = re.split(r"\n\s*(?:Evidence|Details|Raw|Helper[^\n]*):\s*\n", full, maxsplit=1)[0]
    prose = re.sub(r"\s+", " ", head.replace("**", "")).strip()
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+", prose) if x.strip()]
    raw = lambda x: x.count("=") >= 2 or len(_METRIC.findall(x)) >= 3  # noqa: E731
    keep = []
    for x in sents:
        if not raw(x):
            keep.append(x)
            continue
        m = _METRIC.search(x)  # keep a prose lead-in ("Errors rose after the deploy: own_error_excess=...")
        lead = x[:m.start()].rstrip(" ,;:=-(") if m else ""
        if len(lead.split()) >= 4:
            keep.append(lead + ".")
    out: list[str] = []
    for x in keep:
        if len(out) >= max_sentences or (out and len(" ".join(out + [x])) > max_len):
            break
        out.append(x)
    summary = " ".join(out)
    if len(summary) > max_len:
        summary = _cut(summary, max_len)
    elif summary and summary[-1] not in ".!?…)\"'`":  # source itself stopped mid-sentence
        summary = summary.rstrip(" ,;:=-") + "…"
    metrics, seen = [], set()
    for k, v in _METRIC.findall(full):
        if k.lower() not in seen and not k.isdigit() and not re.search(r"(^|_)(ts|time|at)$", k.lower()):
            seen.add(k.lower())
            metrics.append(f"{k.replace('_', ' ')} {v}")
        if len(metrics) >= 4:
            break
    if metrics:
        summary = (summary + "\n\n" if summary else "") + "Key metrics: " + ", ".join(metrics)
    elif not summary:
        summary = _cut(prose, max_len)
    shortened = re.sub(r"\s+", " ", full) != re.sub(r"\s+", " ", summary)
    if shortened and out and not summary.split("\n\n")[0].endswith("…") and len(out) < len(sents):
        first, *rest = summary.split("\n\n", 1)
        summary = first + " …" + ("\n\n" + rest[0] if rest else "")
    return summary, shortened


_NOISE = plain.NOISE


def is_noise(text: str | None) -> bool:
    """Harness bookkeeping that never belongs in chat ("Delivered to Sentinel operator: ...", cut-off turns)."""
    return plain.is_noise(text)


def to_event(ev: dict) -> dict:
    """Mirror event -> arc-harness teammates events API (POST /v1/teammates/{id}/events)."""
    step = ev.get("step") or "info"
    kind = _KIND.get(step, "info")
    sev = {"verified": "ok", "resolved": "ok", "error": "critical", "approval": "critical"}.get(kind)
    if kind == "detected":
        sev = "critical" if ev.get("severity") == "sev1" else "warning"
    sev = sev or ("warning" if ev.get("severity") == "warn" else "info")
    iid = ev.get("incident_id")
    title = str(ev.get("title") or kind)[:200]
    full = str(ev.get("full") or ev.get("body") or "")[:19000]
    shown = str(ev.get("body") or "") if ev.get("full") else full  # plain text shown; the original is "Show more"
    body, shortened = (shown, False) if kind == "approval" else summarise(
        shown, 4 if kind == "resolved" else 3, 480 if kind == "resolved" else SUMMARY_MAX)
    shortened = shortened or (bool(ev.get("full")) and full.strip() != body.strip())
    out = {"kind": kind, "title": title, "body": body, "severity": sev, "source": "sentinel",
           "status": {"open": "open", "investigating": "investigating", "mitigating": "mitigated",
                      "resolved": "resolved"}.get(str(ev.get("status") or ""), str(ev.get("status") or "")) or None,
           "data": {k: ev[k] for k in ("step", "incident_title", "report_url", "report_label", "helpers",
                                     "details_plain")
                    if ev.get(k) is not None}}
    if ev.get("seq") is not None:
        out["data"]["seq"] = ev["seq"]  # per-incident order (the final reply always has the highest)
    if ev.get("final"):
        # the owner's closing reply: structured facts (approved_by is null when it ran automatically) and the
        # incident-<N>-trajectory.md file, shown as one .md chip on the message
        out["data"] |= {"incident_id": iid, "as_reply": True, "what_broke": ev.get("what_broke"),
                        "what_i_did": ev.get("what_i_did"), "duration_s": ev.get("duration_s"),
                        "approved_by": ev.get("approved_by"), "report_url": ev.get("report_url")}
        if ev.get("attachments"):
            out["data"]["attachments"] = ev["attachments"]
            out["attachments"] = ev["attachments"]
    ts = float(ev.get("ts") or time.time())  # the ORIGINAL Sentinel event time, not the mirror post time
    if kind != "approval":
        out["data"]["summary"] = feed_summary(str(ev.get("summary") or body or title))
    if ev.get("replace"):
        out["replace"] = True  # update the card in place (same dedupe_key), keeping its original time
    # the original Sentinel event time goes top-level only (the UI shows it in the card header, not as a field)
    out["created_at"] = datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")
    out["ts"] = round(ts, 3)
    if shortened:
        out["data"]["full"] = full  # "Open details" / "Show more" in the ArcNave card
    if iid is not None:
        out["incident_id"] = f"INC-{iid}"
    import hashlib
    # idempotency: one key per Sentinel event (incident, kind, original time, content) so a resync, a retry or an
    # instance restart never replays a card; a re-posted RCA (same text, new time) stays one card
    h = hashlib.sha1((title + full).encode()).hexdigest()[:12]
    when = "" if kind in ("root_cause", "approval") else f"{int(ts * 1000)}-"
    out["dedupe_key"] = ev.get("dedupe_key") or (f"INC-{iid}-{kind}-{when}{h}" if iid is not None
                                                  else f"{kind}-{when}{h}")
    if kind == "approval" and ev.get("action_id") is not None and not ev.get("dedupe_key"):
        out["dedupe_key"] = f"INC-{iid}-approval-{ev.get('action_id')}"
    if kind == "approval":
        aid = ev.get("action_id")
        acts = {a["label"]: a["url"] for a in ev.get("actions") or []}
        out["approval"] = {"action_id": str(aid), "approve_url": acts.get("Approve", f"/api/actions/{aid}/approve"),
                           "decline_url": acts.get("Decline", f"/api/actions/{aid}/reject"),
                           "approve_label": ev.get("approve_label") or "Approve",
                           "decline_label": ev.get("decline_label") or "Decline"}
    return {k: v for k, v in out.items() if v is not None}


UNOWNED = "unowned"


def post_unowned(ev: dict, post_fn=None) -> tuple[int, Any]:
    """An incident no available ArcMate owns: post it on the ArcNave Overview (workspace feed). Falls back to the
    first active ArcMate's chat with ``data.unowned = true`` when the workspace feed endpoint is not there."""
    ev = dict(ev, data=dict(ev.get("data") or {}, unowned=True))
    if not str(ev.get("title") or "").lower().startswith("unowned"):
        ev["title"] = ("Unowned: " + str(ev.get("title") or ""))[:200]
    code, r = _am("POST", "/v1/workspace/events", ev | {"workspace": WORKSPACE}, timeout=8)
    if code not in (404, 405, 501):
        return code, r
    m = arc_states() or {}
    ids = _load_ids()
    for fid in sorted(m, key=lambda x: (not str(x).isdigit(), int(x) if str(x).isdigit() else 0, x)):
        if m[fid] == "active":
            return (post_fn or post_event)(ids.get(fid, fid), ev)
    return code, r


def post_event(aid: str, ev: dict) -> tuple[int, Any]:
    """POST one chat event to the ArcMate teammate (arc-harness arc/teammates-ui: POST /v1/teammates/{id}/events)."""
    return _am("POST", f"/v1/teammates/{aid}/events", ev, timeout=8)


MIRROR: Mirror | None = None


def install(db, fleet=None) -> Mirror | None:
    """Hook the mirror into the brain DB timeline and the fleet activity feed (call once from the API process)."""
    global MIRROR
    if not enabled():
        return None
    if MIRROR is None:
        MIRROR = Mirror(db)
        hooks = getattr(db, "timeline_hooks", None)
        if hooks is not None:
            hooks.append(MIRROR.on_timeline)
        if fleet is not None and hasattr(fleet, "activity_hooks"):
            fleet.activity_hooks.append(MIRROR.on_activity)
        if fleet is not None and hasattr(fleet, "availability_fn"):
            fleet.availability_fn = available
            threading.Thread(target=_availability_loop, args=(fleet,), name="arcnave-availability",
                             daemon=True).start()
    return MIRROR



# ------------------------------------------------------------------------------------------ uploads
# Files attached in an ArcMate chat are written straight into that session's workdir (attachments/), which the bwrap
# sandbox mounts as the agent's working directory, so `pdftotext`, pandas/openpyxl, jq, rg, unzip... run on them in
# the sandbox. Cloud Run caps an HTTP/1 request at 32 MiB, so big files come in chunks (?offset=N).
MAX_FILE = int(os.environ.get("SENTINEL_UPLOAD_MAX_MB", "50")) << 20
MAX_SESSION = int(os.environ.get("SENTINEL_UPLOAD_SESSION_MB", "300")) << 20
_SID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def arcmate_home() -> Path:
    h = os.environ.get("ARCMATE_HOME")
    return Path(h) if h else _var() / "arcmate"


def upload_dir(sid: str) -> Path:
    if not _SID.match(sid or "") or "--" in sid:
        raise ValueError("session id: letters, digits, '-' or '_'")
    return arcmate_home() / "workspaces" / sid / "attachments"


def safe_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip().lstrip(".")
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base)[:120].strip()
    return base or "file"


def save_chunk(sid: str, name: str, data: bytes, offset: int = 0) -> dict:
    d = upload_dir(sid)
    d.mkdir(parents=True, exist_ok=True)
    fn = safe_name(name)
    p = d / fn
    cur = p.stat().st_size if p.exists() else 0
    if offset == 0:
        cur = 0
    elif offset != cur:
        raise ValueError(f"offset {offset} does not match the {cur} bytes already received")
    if offset + len(data) > MAX_FILE:
        raise OverflowError(f"file is over the {MAX_FILE >> 20} MB limit")
    used = sum(f.stat().st_size for f in d.iterdir() if f.is_file() and f.name != fn)
    if used + offset + len(data) > MAX_SESSION:
        raise OverflowError(f"this chat's attachments are over the {MAX_SESSION >> 20} MB limit")
    with open(p, "r+b" if offset else "wb") as f:
        f.seek(offset)
        f.write(data)
        f.truncate()
    size = p.stat().st_size
    return {"name": fn, "path": f"attachments/{fn}", "size": size, "mime": _mime(fn)}


def _mime(fn: str) -> str:
    import mimetypes
    return mimetypes.guess_type(fn)[0] or "application/octet-stream"


def attachment_note(refs: list[dict], sid: str) -> str:
    """Text appended to a chat message for files uploaded through /api/arcnave/upload."""
    lines = []
    for r in refs or []:
        fn = safe_name(str(r.get("name") or r.get("path") or ""))
        p = upload_dir(sid) / fn
        if p.is_file():
            lines.append(f"- attachments/{fn} ({_mime(fn)}, {p.stat().st_size} bytes)")
    if not lines:
        return ""
    return ("\n\nAttached files (in your working directory; analyse them in the sandbox with the tools there: "
            "pdftotext, python3 with pandas/openpyxl/pypdf/python-docx, jq, rg, unzip, gzip/zcat, file):\n"
            + "\n".join(lines))

# ------------------------------------------------------------------------------------------ proxy
# anonymous (read-only) GET routes; everything else needs the admin token
_PUBLIC_GET = [re.compile(p) for p in (
    r"^app/.*$", r"^app/?$",
    r"^v1/teammates(/templates)?$", r"^v1/teammates/[A-Za-z0-9_-]+(/activity|/messages|/events)?$",
    r"^v1/teammates/[A-Za-z0-9_-]+/files(/.*)?$",
    r"^v1/workspace/(dashboard|approvals)$",
    r"^v1/sessions/(work-)?tm-[A-Za-z0-9_-]+(/messages|/agents|/status|/events)?$",  # work-tm-: "Open details"
    r"^v1/health$", r"^livez$",
    r"^v1/connectors/forms/[A-Za-z0-9_-]{32,}$",
)]
# ArcMate's one-time credential forms (the unguessable id is the capability, as in ArcMate itself): the link shown in
# chat is on the public URL, so an anonymous visitor must be able to open AND submit it. GitHub / Gmail / Drive never
# use these forms (they sign in on the Connectors page), only third-party connectors do.
_PUBLIC_POST = [re.compile(r"^v1/connectors/forms/[A-Za-z0-9_-]{32,}$")]
_HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
        "proxy-authorization", "authorization", "cookie", "x-sentinel-token"}


def _is_admin(request) -> bool:
    want = os.environ.get("SENTINEL_ADMIN_TOKEN", "")
    if not want:
        return True  # local dev without a token: same rule as the Sentinel API
    from . import judge
    if judge.is_open(request):
        return True  # SENTINEL_OPEN=1: everyone gets full rights (only loose throttles apply)
    import hmac
    # judges (SENTINEL_JUDGE_TOKEN) may chat, upload and approve in the ArcMates app too
    wants = [w for w in (want, os.environ.get("SENTINEL_JUDGE_TOKEN", "")) if w]
    got = [request.headers.get("x-sentinel-token", ""), request.query_params.get("token", ""),
           request.cookies.get("sentinel_token", "")]
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        got.append(auth[7:].strip())
    return any(g and hmac.compare_digest(g, w) for g in got for w in wants)


from fastapi import APIRouter, Request  # noqa: E402  (module level: FastAPI resolves these annotations by name)
from fastapi.responses import JSONResponse, RedirectResponse, Response  # noqa: E402


def build_router():
    import httpx

    router = APIRouter()
    client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=3.0))

    async def forward(request: Request, path: str) -> Response:
        method = request.method.upper()
        admin = _is_admin(request)
        if not admin:
            allowed = any(p.match(path) for p in _PUBLIC_GET) if method in ("GET", "HEAD") else \
                method == "POST" and any(p.match(path) for p in _PUBLIC_POST)
            if not allowed:
                return JSONResponse({"error": "This action needs the admin token. Judges can do everything else.",
                                     "read_only": True}, status_code=403)
        q = [(k, v) for k, v in request.query_params.multi_items() if k != "token"]
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP} | _arc_headers()
        if method == "GET" and (path.endswith("/events") or "text/event-stream" in request.headers.get("accept", "")):
            # SSE (live chat): stream through unbuffered
            req = client.build_request(method, f"{_arcmate_url()}/{path}", params=q, headers=headers,
                                       timeout=httpx.Timeout(None, connect=3.0))
            try:
                up = await client.send(req, stream=True)
            except httpx.HTTPError as e:
                return JSONResponse({"error": f"ArcMate unavailable: {e}"}, status_code=502)
            from fastapi.responses import StreamingResponse
            from starlette.background import BackgroundTask
            hdr = {k: v for k, v in up.headers.items() if k.lower() not in _HOP | {"content-encoding"}}
            hdr["x-accel-buffering"] = "no"
            hdr["cache-control"] = "no-cache"
            return StreamingResponse(up.aiter_raw(), status_code=up.status_code, headers=hdr,
                                     background=BackgroundTask(up.aclose))
        body = await request.body() if method not in ("GET", "HEAD") else None
        if method == "POST" and re.match(r"^v1/teammates/[A-Za-z0-9_-]+/upload$", path):
            try:
                off = int(request.query_params.get("offset") or 0)
            except ValueError:
                off = 0
            if off + len(body or b"") > MAX_FILE:
                return JSONResponse({"error": f"file is over the {MAX_FILE >> 20} MB limit"}, status_code=413)
        m = re.match(r"^v1/sessions/([A-Za-z0-9_-]+)/messages$", path)
        if m and method == "POST" and body:
            try:
                b = json.loads(body)
                refs = b.pop("attachment_refs", None) or b.pop("uploads", None)
                if refs:
                    b["text"] = (b.get("text") or b.get("content") or "Please analyse the attached files.") \
                        + attachment_note(refs, m.group(1))
                    b.pop("content", None)
                    body = json.dumps(b).encode()
            except (ValueError, AttributeError):
                pass
        try:
            r = await client.request(method, f"{_arcmate_url()}/{path}", params=q, content=body, headers=headers)
        except httpx.HTTPError as e:
            return JSONResponse({"error": f"ArcMate unavailable: {e}"}, status_code=502)
        out = {k: v for k, v in r.headers.items() if k.lower() not in _HOP | {"content-encoding"}}
        if path.startswith("app/") and not admin:
            out["x-sentinel-read-only"] = "1"
        return Response(r.content, status_code=r.status_code, headers=out)

    @router.get("/", include_in_schema=False)
    async def root(request: Request):
        tok = request.query_params.get("token")
        return RedirectResponse(UI_PATH + (f"?token={tok}" if tok else ""), status_code=302)

    @router.api_route("/app/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def app_files(request: Request, path: str):
        return await forward(request, "app/" + path)

    @router.api_route("/v1/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                      include_in_schema=False)
    async def v1(request: Request, path: str):
        return await forward(request, "v1/" + path)

    @router.post("/api/arcnave/upload")
    async def upload(request: Request, session: str, name: str, offset: int = 0):
        """Raw file bytes (or one chunk of them at ``offset``) for a chat attachment. Admin only."""
        if not _is_admin(request):
            return JSONResponse({"error": "This action needs the admin token. Judges can do everything else."}, status_code=403)
        data = await request.body()
        try:
            return save_chunk(session, name, data, offset)
        except OverflowError as e:
            return JSONResponse({"error": str(e)}, status_code=413)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    @router.get("/api/arcnave/uploads")
    def uploads(session: str):
        try:
            d = upload_dir(session)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        files = sorted(d.iterdir()) if d.is_dir() else []
        return {"session": session, "files": [{"name": f.name, "path": f"attachments/{f.name}", "size": f.stat().st_size,
                                               "mime": _mime(f.name)} for f in files if f.is_file()],
                "max_file_mb": MAX_FILE >> 20, "max_session_mb": MAX_SESSION >> 20}

    @router.get("/api/arcnave/files")
    def files(session: str, path: str = ""):
        """Files in a chat's workdir: ``path`` empty -> listing (outputs the ArcMate created + attachments); otherwise
        the file itself as a download. Confined to the session workdir (no .., no symlinks out)."""
        from fastapi.responses import FileResponse
        try:
            root = upload_dir(session).parent.resolve()
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if not path:
            out = []
            if root.is_dir():
                for f in sorted(root.rglob("*")):
                    rel = f.relative_to(root).as_posix()
                    if f.is_file() and not any(part.startswith(".") for part in rel.split("/")) and len(out) < 500:
                        out.append({"path": rel, "size": f.stat().st_size, "mime": _mime(f.name),
                                    "modified": f.stat().st_mtime,
                                    "url": f"/api/arcnave/files?session={session}&path={rel}"})
            return {"session": session, "files": out}
        p = (root / path).resolve()
        if not str(p).startswith(str(root) + os.sep) or not p.is_file() or any(
                part.startswith(".") for part in p.relative_to(root).parts):
            return JSONResponse({"error": "no such file"}, status_code=404)
        return FileResponse(p, filename=p.name, media_type=_mime(p.name))

    @router.post("/api/arcnave/resync")
    async def resync(request: Request):
        """Admin: mirror the fleet into ArcMates now (normally done every 30 s by the ArcMate process)."""
        if not _is_admin(request):
            return JSONResponse({"error": "admin token required"}, status_code=401)
        import asyncio
        try:
            from .teammates import get_registry
            lst = get_registry().list()
        except Exception as e:
            return JSONResponse({"error": f"fleet unavailable: {e}"}, status_code=503)
        return await asyncio.to_thread(sync_teammates, lst)

    @router.get("/api/arcnave/status")
    def status():
        code, r = _am("GET", "/v1/teammates", timeout=3)
        return {"enabled": enabled(), "arcmate_url": _arcmate_url(), "teammates_api": code,
                "teammates": [t.get("id") for t in (r.get("teammates") or [])] if isinstance(r, dict) else [],
                "ids": _load_ids(), "mirror": (MIRROR.stats if MIRROR else None),
                "web_dir": os.environ.get("ARCMATE_WEB_DIR")}

    return router
