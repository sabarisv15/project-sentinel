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

Output is compact JSON on stdout (lists are truncated with --limit). Exit code 0 ok, 1 API error, 2 usage error.
Env: SENTINEL_API_URL (default http://127.0.0.1:8000), SENTINEL_API_TOKEN (optional bearer), SENTINEL_ACTOR.
"""
from __future__ import annotations

import argparse
import json
import os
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
    try:
        with opener.open(req, timeout=timeout) as r:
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

    a = p.parse_args(argv)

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


if __name__ == "__main__":
    sys.exit(main())
