#!/usr/bin/env python3
"""sentinelctl: the only interface ArcMate (or a human on-call) uses to touch Sentinel.

Every command is a thin HTTP call to the Sentinel API. Nothing here executes infrastructure actions directly:
`action propose` goes through Sentinel's policy / approval layer, which decides whether to auto-execute (low risk in
autonomous mode), wait for a human approval in the dashboard, or refuse.

    sentinelctl overview
    sentinelctl incidents --since 13:00 --until 14:00 --tz Asia/Kolkata   (what broke in a time window)
    sentinelctl context INC-1
    sentinelctl metrics payments --name pool_in_use --since 300
    sentinelctl logs payments --level error --since 300 --grep timeout
    sentinelctl topology
    sentinelctl kb search "pool exhaustion"
    sentinelctl rca submit INC-1 --file rca.json        (or JSON on stdin, or --json '{...}')
    sentinelctl action propose INC-1 --kind restart --svc payments --reason "pool leak; restart frees connections"
    sentinelctl action status 12
    sentinelctl actions                                  (catalog: kinds, params, bounds, risk, faults fixed)
    sentinelctl action propose INC-1 --kind resize_pool --svc dbproxy --params '{"size":16}' --reason "..."
    sentinelctl plan propose INC-1 --svc orders --steps '[{"kind":"set_config","params":{"key":"upstream_timeout_s","value":0.5}},
                                                        {"kind":"circuit_break","params":{"dep":"payments"}}]'
    sentinelctl verify INC-1 --svc payments
    sentinelctl note INC-1 "metrics analyst: pool_in_use pinned at 20/20 since 12:01:03"

Connectors (GitHub, Gmail, Google Drive). Reads run at once; every write only PROPOSES: it shows an Approve/Decline
card in ArcNave and runs only after a person approves (check with `sentinelctl connector status conn-7`).
    sentinelctl connectors                                  (which are Connected / Not connected - setup needed)
    sentinelctl connector ok gmail      (THE connection check: exit 0 connected / 1 not / 3 unknown; say it as `say`)
    sentinelctl connector card gmail [--account a@b.com]   (a Sign in card in your chat; a person signs in)
    sentinelctl gmail unread ; gmail watch start|status|stop [--every 1]   (start = Confirm & create card; then
                                                                             each new mail -> a card in your chat)
    sentinelctl github issues [--repo o/r] [--state open] ; github pulls ; github ci [--ref main]
    sentinelctl github file README.md [--repo o/r] [--ref main]
    sentinelctl github create-issue --title "..." --body "..." [--labels bug,incident] [--incident INC-1]
    sentinelctl github comment 42 --body "..." [--repo o/r]
    sentinelctl gmail search "from:alerts newer_than:1d" ; gmail read <message-id>
    sentinelctl gmail send --to oncall@example.com --subject "..." --body "..."   (a draft is created first;
                                                                                    allowlisted recipients only)
    sentinelctl drive search "postmortem" ; drive read <file-id>
    sentinelctl drive upload --name notes.md --file notes.md
    sentinelctl report email INC-1 --to oncall@example.com ; report upload INC-1   (incident report, approval only)

Output is compact JSON on stdout (lists are truncated with --limit). Exit code 0 ok, 1 API error, 2 usage error (connector ok: 3 = could not check).
Env: SENTINEL_API_URL (default http://127.0.0.1:8000), SENTINEL_API_TOKEN (optional bearer), SENTINEL_ACTOR.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ACTIONS = ("restart", "scale", "rollback", "isolate", "unisolate", "clear_cache", "set_config",
           "toggle_feature_flag", "resize_pool", "shed_load", "circuit_break", "drain", "clear_queue",
           "traffic_shift", "remediation_plan")


# Inside ArcMate's bubblewrap sandbox the only network path is the allowlist proxy, which reaches only Sentinel's agent
# gateway (sentinel/agents/arcmate_backend.py, :8010) -- never the full API, the services or the chaos injector.
IN_SANDBOX = os.path.isdir("/run/arcnave-proxy")


def _base() -> str:
    default = "http://127.0.0.1:%s" % os.environ.get("SENTINEL_AGENT_GATEWAY_PORT", "8010") if IN_SANDBOX else "http://127.0.0.1:%s" % (os.environ.get("SENTINEL_API_PORT") or os.environ.get("PORT") or "8000")
    return os.environ.get("SENTINEL_API_URL", default).rstrip("/")


def _req(method: str, path: str, params: dict | None = None, body: dict | None = None, timeout: float = 30.0):
    url = _base() + "/api" + path
    if params:
        q = {k: v for k, v in params.items() if v not in (None, "")}
        if q:
            url += "?" + urllib.parse.urlencode(q)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("content-type", "application/json")
    adm = os.environ.get("SENTINEL_ADMIN_TOKEN")
    if adm:
        req.add_header("X-Sentinel-Token", adm)
    tok = os.environ.get("SENTINEL_API_TOKEN")
    if tok:
        req.add_header("authorization", f"Bearer {tok}")
    # outside the sandbox never route localhost API calls through an egress proxy; inside it the proxy is the only way out
    # (explicit handler: the sandbox's NO_PROXY lists 127.0.0.1, which would make urllib bypass the proxy)
    px = os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY") or "http://127.0.0.1:3128"
    if IN_SANDBOX:
        for k in ("no_proxy", "NO_PROXY"):
            os.environ.pop(k, None)  # urllib consults no_proxy even for explicit proxies
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px} if IN_SANDBOX else {}))
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    try:
        try:
            r = opener.open(req, timeout=timeout)
        except urllib.error.URLError as e:
            # /run/arcnave-proxy also exists on the host when ArcMate runs unsandboxed (Cloud Run), where the daemon's
            # own sign-in checks have no proxy listening: go straight to the same gateway (it is the allowlist)
            if not (IN_SANDBOX and isinstance(e.reason, ConnectionRefusedError)):
                raise
            r = direct.open(req, timeout=max(0.5, timeout - (time.monotonic() - t0)))
        with r:
            raw = r.read().decode() or "null"
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"text": raw}
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:2000]
        raise SystemExit(_fail(f"HTTP {e.code} {method} {path}: {detail}"))
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise SystemExit(_fail(f"cannot reach Sentinel API at {_base()}: {e}"))


def _fail(msg: str) -> int:
    print(json.dumps({"error": msg}), file=sys.stderr)
    return 1


def _out(v, limit: int | None = None):
    if isinstance(v, list) and limit and len(v) > limit:
        v = v[-limit:] if v and isinstance(v[0], dict) and "ts" in v[0] else v[:limit]
    print(json.dumps(v, indent=None, separators=(",", ":"), default=str))


def _since(s) -> float | None:
    """--since accepts seconds-ago (300) or an absolute epoch ts."""
    if s is None:
        return None
    s = float(s)
    return time.time() - s if s < 10**8 else s


def _actor() -> str:
    return os.environ.get("SENTINEL_ACTOR", "arcmate")


def _load_json_arg(a) -> dict:
    if a.json:
        return json.loads(a.json)
    if a.file and a.file != "-":
        with open(a.file) as f:
            return json.load(f)
    return json.loads(sys.stdin.read())


def _summarize_series(pts: list) -> dict:
    vals = [p.get("value") for p in pts if isinstance(p, dict) and isinstance(p.get("value"), (int, float))]
    if not vals:
        return {"n": 0}
    return {"n": len(vals), "first": vals[0], "last": vals[-1], "min": min(vals), "max": max(vals),
            "mean": round(sum(vals) / len(vals), 4), "first_ts": pts[0].get("ts"), "last_ts": pts[-1].get("ts")}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sentinelctl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("overview", help="services, status, active incidents, mode")
    c = sub.add_parser("context", help="full incident context (anomalies, deps, deploys, kb matches)")
    c.add_argument("incident")
    c = sub.add_parser("incident", help="incident with rca, actions and timeline")
    c.add_argument("incident")
    c = sub.add_parser("incidents", help="list incidents; with --since/--until: what broke in a time window "
                                         "(plain-language summary + chaos tests)")
    c.add_argument("--status")
    c.add_argument("--since", help="13:00, 1pm, 2026-12-06 13:00, -2h ... (local to --tz)")
    c.add_argument("--until", help="same formats (default now)")
    c.add_argument("--tz", help="IANA time zone of the times, e.g. Asia/Kolkata (default: server SENTINEL_TZ or UTC)")
    c = sub.add_parser("metrics", help="metric series for a service")
    c.add_argument("svc")
    c.add_argument("--name", required=True, help="e.g. latency_p95_ms, error_rate, cpu, rss_mb, pool_in_use")
    c.add_argument("--since", default=600, help="seconds ago or epoch ts (default 600)")
    c.add_argument("--raw", action="store_true", help="print points instead of a summary")
    c.add_argument("--limit", type=int, default=60)
    c = sub.add_parser("logs", help="recent logs")
    c.add_argument("svc", nargs="?")
    c.add_argument("--level", help="info|warn|error")
    c.add_argument("--since", default=600)
    c.add_argument("--grep", help="substring filter")
    c.add_argument("--limit", type=int, default=50)
    sub.add_parser("topology", help="service dependency graph")
    c = sub.add_parser("kb", help="knowledge base (past incidents)")
    c.add_argument("op", choices=["search", "list"])
    c.add_argument("query", nargs="?", default="")
    c = sub.add_parser("rca", help="submit the root-cause analysis")
    c.add_argument("op", choices=["submit"])
    c.add_argument("incident")
    c.add_argument("--file", default="-")
    c.add_argument("--json")
    c = sub.add_parser("action", help="propose an action (policy decides) or check its status")
    c.add_argument("op", choices=["propose", "status"])
    c.add_argument("target", help="incident id for propose, action id for status")
    c.add_argument("--kind", choices=ACTIONS)
    c.add_argument("--svc")
    c.add_argument("--replicas", type=int)
    c.add_argument("--params", default="{}", help="extra JSON params")
    c.add_argument("--reason", default="")
    c.add_argument("--wait", type=float, default=0, help="seconds to wait for a final status (succeeded/failed/rejected/blocked)")
    sub.add_parser("actions", help="catalog of safe actions (params, bounds, risk, undo)")
    c = sub.add_parser("plan", help="propose a remediation plan: ordered primitives, each policy-checked, reverts on failure")
    c.add_argument("op", choices=["propose"])
    c.add_argument("target", help="incident id")
    c.add_argument("--svc", required=True, help="default service for steps without svc")
    c.add_argument("--steps", required=True, help='JSON list of {kind, svc?, params}')
    c.add_argument("--reason", default="")
    c.add_argument("--wait", type=float, default=0)
    c = sub.add_parser("verify", help="check whether the incident's services recovered (read-only)")
    c.add_argument("incident")
    c.add_argument("--svc")
    c.add_argument("--window", type=float, default=20)
    c = sub.add_parser("note", help="append a note to the incident timeline")
    c.add_argument("incident")
    c.add_argument("text")
    c.add_argument("--kind", default="note")

    _connector_parsers(sub)

    a = p.parse_args(argv)
    if a.cmd in ("connectors", "connector", "github", "gmail", "drive", "report"):
        return _connector_cmd(a)

    if a.cmd == "overview":
        _out(_req("GET", "/overview"))
    elif a.cmd == "context":
        _out(_req("GET", f"/incidents/{a.incident}/context"))
    elif a.cmd == "incident":
        _out(_req("GET", f"/incidents/{a.incident}"))
    elif a.cmd == "incidents":
        if a.since or a.until:
            _out(_req("GET", "/history", {"since": a.since or "-1h", "until": a.until or "now", "tz": a.tz}), 50)
        else:
            _out(_req("GET", "/incidents", {"status": a.status}), 30)
    elif a.cmd == "metrics":
        pts = _req("GET", "/metrics", {"svc": a.svc, "name": a.name, "since": _since(a.since)})
        if a.raw:
            _out(pts, a.limit)
        else:
            pts = pts if isinstance(pts, list) else []
            _out({"svc": a.svc, "name": a.name, "summary": _summarize_series(pts), "tail": pts[-8:]})
    elif a.cmd == "logs":
        _out(_req("GET", "/logs", {"svc": a.svc, "level": a.level, "since": _since(a.since), "q": a.grep, "limit": a.limit}), a.limit)
    elif a.cmd == "topology":
        _out(_req("GET", "/topology"))
    elif a.cmd == "kb":
        _out(_req("GET", "/kb", {"q": a.query if a.op == "search" else None}), 20)
    elif a.cmd == "rca":
        try:
            body = _load_json_arg(a)
        except (json.JSONDecodeError, OSError) as e:
            print(json.dumps({"error": f"rca must be JSON: {e}"}), file=sys.stderr)
            return 2
        missing = [k for k in ("root_cause_service", "fault", "confidence", "summary", "evidence") if k not in body]
        if missing:
            print(json.dumps({"error": f"rca missing keys: {missing}"}), file=sys.stderr)
            return 2
        body.setdefault("source", "arcmate")
        _out(_req("POST", f"/incidents/{a.incident}/rca", body=body))
    elif a.cmd == "action":
        if a.op == "status":
            _out(_req("GET", f"/actions/{a.target}"))
            return 0
        if not a.kind or not a.svc:
            print(json.dumps({"error": "action propose needs --kind and --svc"}), file=sys.stderr)
            return 2
        params = json.loads(a.params or "{}")
        if a.replicas is not None:
            params["replicas"] = a.replicas
        r = _req("POST", "/actions/propose", body={"incident_id": a.target, "kind": a.kind, "svc": a.svc,
                                                   "params": params, "reason": a.reason, "proposed_by": _actor()})
        aid = r.get("action_id") if isinstance(r, dict) else None
        end = time.time() + a.wait
        while aid and time.time() < end and str(r.get("status")) in ("pending_approval", "approved", "executing"):
            time.sleep(2)
            st = _req("GET", f"/actions/{aid}")
            r = {**r, **(st if isinstance(st, dict) else {})}
        _out(r)
    elif a.cmd == "actions":
        _out(_req("GET", "/actions/catalog"))
    elif a.cmd == "plan":
        try:
            steps = json.loads(a.steps)
        except json.JSONDecodeError as e:
            print(json.dumps({"error": f"--steps must be JSON: {e}"}), file=sys.stderr)
            return 2
        r = _req("POST", "/actions/propose", body={"incident_id": a.target, "kind": "remediation_plan", "svc": a.svc,
                                                   "params": {"steps": steps}, "reason": a.reason,
                                                   "proposed_by": _actor()})
        aid = r.get("action_id") if isinstance(r, dict) else None
        end = time.time() + a.wait
        while aid and time.time() < end and str(r.get("status")) in ("pending_approval", "approved", "executing"):
            time.sleep(2)
            st = _req("GET", f"/actions/{aid}")
            r = {**r, **(st if isinstance(st, dict) else {})}
        _out(r)
    elif a.cmd == "verify":
        _out(_req("POST", f"/incidents/{a.incident}/verify", body={"svc": a.svc, "window_s": a.window}, timeout=a.window + 30))
    elif a.cmd == "note":
        _out(_req("POST", f"/incidents/{a.incident}/timeline", body={"actor": _actor(), "kind": a.kind, "text": a.text}))
    return 0


def _iid(v) -> int | None:
    if v in (None, ""):
        return None
    return int(str(v).upper().removeprefix("INC-"))


def _connector_parsers(sub) -> None:
    def common(c, write: bool = False, repo: bool = True):
        if repo:
            c.add_argument("--repo", help="owner/repo (must be in GITHUB_REPOS; optional when only one)")
        if write:
            c.add_argument("--incident", help="incident id (INC-1 or 1): the card goes to its owner's chat")
            c.add_argument("--teammate", help="ArcMate (fleet) id whose chat gets the approval card")
            c.add_argument("--reason", default="")
        return c

    sub.add_parser("connectors", help="connector status: Connected only when configured and healthy")
    c = sub.add_parser("connector", help="status of a proposed connector write")
    c.add_argument("op", choices=["status", "list", "ok", "card"])
    c.add_argument("target", nargs="?", help="conn-7 or 7; for ok / card: github | gmail | drive (ok: exit 0 = connected)")
    c.add_argument("--account", help="card: the account the user named (email for Google, login for GitHub)")
    c.add_argument("--teammate", help="card: your ArcMate name or id (default: this chat's ArcMate)")
    c.add_argument("--task", default="", help="card: what to carry on with once signed in (one line)")

    gh = sub.add_parser("github", help="GitHub: issues, pulls, file, ci; create-issue/comment need approval")
    gs = gh.add_subparsers(dest="op", required=True)
    for n in ("issues", "pulls"):
        x = common(gs.add_parser(n))
        x.add_argument("--state", default="open", choices=["open", "closed", "all"])
        x.add_argument("--limit", type=int, default=20)
        if n == "issues":
            x.add_argument("--labels")
    x = common(gs.add_parser("file"))
    x.add_argument("path")
    x.add_argument("--ref")
    x = common(gs.add_parser("ci"))
    x.add_argument("--ref")
    x = common(gs.add_parser("create-issue"), True)
    x.add_argument("--title", required=True)
    x.add_argument("--body", default="")
    x.add_argument("--body-file")
    x.add_argument("--labels", default="")
    x = common(gs.add_parser("comment"), True)
    x.add_argument("number", type=int)
    x.add_argument("--body", default="")
    x.add_argument("--body-file")

    gm = sub.add_parser("gmail", help="Gmail: search, read; send needs approval + allowlisted recipients")
    gms = gm.add_subparsers(dest="op", required=True)
    x = gms.add_parser("search")
    x.add_argument("query", nargs="?", default="")
    x.add_argument("--limit", type=int, default=10)
    x = gms.add_parser("read")
    x.add_argument("id")
    x = gms.add_parser("unread", help="unread mail, sender names cleaned up, with a `say` line")
    x.add_argument("query", nargs="?", default="is:unread in:inbox")
    x.add_argument("--limit", type=int, default=10)
    x = gms.add_parser("watch", help="start (= propose: a Confirm & create card) | status | stop the background check "
                                     "that posts each new mail in your chat")
    x.add_argument("action", choices=["start", "status", "stop"])
    x.add_argument("--teammate", help="your ArcMate name or id (default: this chat's ArcMate)")
    x.add_argument("--query", default="", help="Gmail query to watch (default: is:unread in:inbox)")
    x.add_argument("--every", type=float, help="minutes between checks, as the user asked (default 5, min 1)")
    x.add_argument("--id", help="mail-watch-N to stop (default: all of yours)")
    x = common(gms.add_parser("reply"), True, repo=False)
    x.add_argument("id", help="message id to answer (the reply goes to its sender, in the same thread)")
    x.add_argument("--cc", default="")
    x.add_argument("--body", default="")
    x.add_argument("--body-file")
    x = common(gms.add_parser("send"), True, repo=False)
    x.add_argument("--to", required=True, help="comma-separated")
    x.add_argument("--cc", default="")
    x.add_argument("--subject", required=True)
    x.add_argument("--body", default="")
    x.add_argument("--body-file")

    dr = sub.add_parser("drive", help="Google Drive: search, read; upload needs approval")
    drs = dr.add_subparsers(dest="op", required=True)
    x = drs.add_parser("search")
    x.add_argument("query", nargs="?", default="")
    x.add_argument("--limit", type=int, default=10)
    x = drs.add_parser("read")
    x.add_argument("id")
    x = common(drs.add_parser("upload"), True, repo=False)
    x.add_argument("--name", required=True)
    x.add_argument("--file")
    x.add_argument("--content")
    x.add_argument("--folder")

    rp = sub.add_parser("report", help="email or upload an incident report (always via an approval card)")
    rp.add_argument("op", choices=["email", "upload"])
    rp.add_argument("incident")
    rp.add_argument("--to", default="")
    rp.add_argument("--cc", default="")
    rp.add_argument("--subject")
    rp.add_argument("--teammate")
    rp.add_argument("--reason", default="")


def _text_arg(a, key: str = "body") -> str:
    f = getattr(a, f"{key}_file", None) or (getattr(a, "file", None) if key == "content" else None)
    if f:
        with (sys.stdin if f == "-" else open(f)) as fh:
            return fh.read()
    return getattr(a, key, "") or ""


def _csv(v: str | None) -> list[str]:
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


TITLES = {"gmail": "Gmail", "drive": "Google Drive", "github": "GitHub"}
BUTTON = {"gmail": "Sign in with Google", "drive": "Sign in with Google", "github": "Sign in with GitHub"}


def _connector_ok(target) -> int:
    """The sign-in check (ArcMate's connector catalog runs it too) and the ONLY source for what an ArcMate says about
    a connection: exit 0 = connected, 1 = not connected, 3 = could not check. `say` is the sentence to use as is;
    `account` is copied from Sentinel, never retyped."""
    name = str(target or "").lower().removeprefix("google_")
    name = {"email": "gmail", "google-drive": "drive"}.get(name, name)
    title = TITLES.get(name, name or "?")
    try:
        st = _req("GET", f"/connectors/{name}", timeout=2.5)
    except SystemExit:
        print(json.dumps({"connector": name, "connected": None, "account": None, "state": "unknown",
                          "say": f"I couldn't check {title} just now; I'll try again in a moment."}))
        return 3
    ok = isinstance(st, dict) and st.get("connected") is True
    acct = (st.get("account") if isinstance(st, dict) else None) or None
    if ok:
        say = f"{title} is connected" + (f" as {acct}." if acct else ".")
    else:
        say = f"{title} is not connected yet."
    out = {"connector": name, "connected": ok, "account": acct if ok else None,
           "state": "connected" if ok else "not_connected", "say": say}
    if not ok:  # never "go to the Connectors page": put the sign-in card in the chat
        out["next"] = (f"sentinelctl connector card {name} --teammate \"<your name>\" [--account <the account the "
                       f"user named>] --task \"<what to do once connected>\"  (posts a {BUTTON.get(name, 'Sign in')} "
                       "card in this chat)")
    print(json.dumps(out))
    return 0 if ok else 1


_TM = re.compile(r"(?:^|/)tm-([A-Za-z0-9_.\-]{1,64})(?:/|$)")


def _me(v: str | None) -> str:
    """The ArcMate asking: --teammate (id or exact name), else ARCMATE_TEAMMATE_ID, else the tm-<id> workspace."""
    if v:
        return v
    if os.environ.get("ARCMATE_TEAMMATE_ID"):
        return os.environ["ARCMATE_TEAMMATE_ID"]
    for p in (os.getcwd(), os.path.realpath(os.getcwd())):
        m = _TM.search(p)
        if m:
            return m.group(1)
    return ""


def _gmail_unread(a) -> int:
    r = _req("POST", "/connectors/gmail/read", body={"op": "search", "params": {"q": a.query, "limit": a.limit}})
    msgs = ((r or {}).get("result") or {}).get("messages") or []
    out = []
    for m in msgs:
        frm = str(m.get("from") or "")
        mm = re.match(r'^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$', frm)
        out.append({"id": m.get("id"), "from": (mm.group(1) if mm else frm)[:80],
                    "subject": (m.get("subject") or "(no subject)")[:160], "date": m.get("date"),
                    "snippet": re.sub(r"\s+", " ", str(m.get("snippet") or ""))[:200]})
    n = len(out)
    say = "There is no unread mail." if not n else (
        f"{n}{'+' if n >= a.limit else ''} unread mail{'s' if n != 1 else ''}: summarise them from `messages`.")
    print(json.dumps({"query": a.query, "count": n, "messages": out, "say": say}, separators=(",", ":")))
    return 0


def _gmail_watch(a) -> int:
    me = _me(a.teammate)
    if a.action == "start":
        if not me:
            print(json.dumps({"error": "pass --teammate with your own ArcMate name"}), file=sys.stderr)
            return 2
        _out(_req("POST", "/connectors/gmail/watch", body={"teammate": me, "query": a.query, "every_min": a.every}))
    elif a.action == "stop":
        _out(_req("POST", "/connectors/gmail/watch/stop", body={"teammate": me, "id": a.id}))
    else:
        _out(_req("GET", "/connectors/gmail/watch", params={"teammate": me}))
    return 0


def _connector_cmd(a) -> int:
    if a.cmd == "connectors":
        _out(_req("GET", "/connectors"))
        return 0
    if a.cmd == "connector":
        if a.op == "ok":
            return _connector_ok(a.target)
        if a.op == "card":
            me = _me(a.teammate)
            if not a.target or not me:
                print(json.dumps({"error": "usage: connector card gmail|github|drive --teammate \"<your name>\""}),
                      file=sys.stderr)
                return 2
            _out(_req("POST", "/connectors/card", body={"teammate": me, "connector": a.target, "account": a.account,
                                                        "task": a.task}))
            return 0
        if a.op == "list" or not a.target:
            _out(_req("GET", "/connectors/actions"), 20)
        else:
            _out(_req("GET", f"/connectors/actions/{str(a.target).lower().removeprefix('conn-')}"))
        return 0
    if a.cmd == "report":
        body = {"incident_id": _iid(a.incident), "connector": "gmail" if a.op == "email" else "drive",
                "teammate_id": a.teammate, "reason": a.reason}
        if a.op == "email":
            if not a.to:
                print(json.dumps({"error": "report email needs --to"}), file=sys.stderr)
                return 2
            body |= {"to": _csv(a.to), "cc": _csv(a.cc), "subject": a.subject}
        _out(_req("POST", "/connectors/report", body=body))
        return 0
    if (a.cmd, a.op) == ("gmail", "watch"):
        return _gmail_watch(a)
    if (a.cmd, a.op) == ("gmail", "unread"):
        return _gmail_unread(a)
    reads = {("github", "issues"): lambda: {"repo": a.repo, "state": a.state, "limit": a.limit, "labels": a.labels},
             ("github", "pulls"): lambda: {"repo": a.repo, "state": a.state, "limit": a.limit},
             ("github", "file"): lambda: {"repo": a.repo, "path": a.path, "ref": a.ref},
             ("github", "ci"): lambda: {"repo": a.repo, "ref": a.ref},
             ("gmail", "search"): lambda: {"q": a.query, "limit": a.limit},
             ("gmail", "read"): lambda: {"id": a.id},
             ("drive", "search"): lambda: {"q": a.query, "limit": a.limit},
             ("drive", "read"): lambda: {"id": a.id}}
    key = (a.cmd, a.op)
    if key in reads:
        params = {k: v for k, v in reads[key]().items() if v not in (None, "")}
        _out(_req("POST", f"/connectors/{a.cmd}/read", body={"op": a.op, "params": params}))
        return 0
    writes = {("github", "create-issue"): ("create_issue", lambda: {"repo": a.repo, "title": a.title,
                                                                    "body": _text_arg(a), "labels": _csv(a.labels)}),
              ("github", "comment"): ("comment", lambda: {"repo": a.repo, "number": a.number, "body": _text_arg(a)}),
              ("gmail", "send"): ("send", lambda: {"to": _csv(a.to), "cc": _csv(a.cc), "subject": a.subject,
                                                   "body": _text_arg(a)}),
              ("gmail", "reply"): ("reply", lambda: {"message_id": a.id, "cc": _csv(a.cc), "body": _text_arg(a)}),
              ("drive", "upload"): ("upload_report", lambda: {"name": a.name, "content": _text_arg(a, "content"),
                                                              "folder_id": a.folder})}
    op, mk = writes[key]
    params = {k: v for k, v in mk().items() if v not in (None, "")}
    _out(_req("POST", f"/connectors/{a.cmd}/propose", body={
        "op": op, "params": params, "reason": a.reason, "incident_id": _iid(a.incident),
        "teammate_id": a.teammate or (None if a.incident else (_me(None) or None)),
        "requested_by": _actor()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
