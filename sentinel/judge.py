"""Judge path: scoped SENTINEL_JUDGE_TOKEN, chaos catalog (faults, expected owner ArcMate + fix), custom-fault
validation and an in-process injection registry (ids, expiry, owner) for the ArcNave "Break something" panel."""
from __future__ import annotations

import hmac
import os
import threading
import time
import uuid
from typing import Any

from .topology import TOPOLOGY

SERVICES = ["gateway", "orders", "payments", "inventory", "dbproxy"]

# Judge scope (route families). Everything else that needs auth is admin-only.
JUDGE_SCOPES = ["chaos", "chat", "ask", "onboarding", "approvals", "uploads"]

FAULTS: list[dict[str, Any]] = [
    {"id": "cpu_spike", "label": "CPU spike", "description": "A hot loop pins the service's CPU near 100%; requests "
     "queue and latency climbs on it and its callers.", "expected_fix": "restart (scale out if it persists)",
     "signals": ["cpu", "latency"], "persists": False},
    {"id": "memory_leak", "label": "Memory leak", "description": "The service allocates and never frees memory; RSS "
     "grows steadily until GC pauses and OOM.", "expected_fix": "restart (memory is only released on restart)",
     "signals": ["memory"], "persists": False},
    {"id": "latency", "label": "Latency", "description": "Every request on the service gets 300-900 ms slower; "
     "callers' p95 rises with it.", "expected_fix": "restart (scale out if load-related)",
     "signals": ["latency"], "persists": False},
    {"id": "error_burst", "label": "Error burst", "description": "About half the requests fail with HTTP 500 "
     "(unhandled exception); callers see upstream errors.", "expected_fix": "restart (rollback if a deploy is recent)",
     "signals": ["errors"], "persists": False},
    {"id": "crash", "label": "Crash", "description": "The process segfaults and exits; it stays down until "
     "restarted and its callers get connection refused.", "expected_fix": "restart",
     "signals": ["availability"], "persists": True},
    {"id": "bad_deploy", "label": "Bad deploy", "description": "A new version with a bug is deployed; a share of "
     "requests raise errors and its health goes degraded.", "expected_fix": "rollback to the previous version",
     "signals": ["deploy", "errors"], "persists": True},
    {"id": "db_pool_exhaustion", "label": "DB pool exhaustion", "description": "Long-running transactions hold every "
     "connection in the dbproxy pool; payments and its callers time out. Always lands on dbproxy.",
     "expected_fix": "restart dbproxy (critical: stateful tier, needs human approval)",
     "signals": ["pool", "latency"], "persists": False, "target": "dbproxy"},
    {"id": "dependency_timeout", "label": "Dependency timeout", "description": "Calls from the service to its "
     "downstream dependency hang until timeout; it and its callers return 504.",
     "expected_fix": "restart; isolate (open the circuit) if the dependency stays slow",
     "signals": ["latency", "errors"], "persists": False},
]
FAULT_IDS = [f["id"] for f in FAULTS]
DURATIONS = [60, 300, 900]
CUSTOM_LIMITS = {"error_rate": (0.0, 1.0), "latency_ms": (0.0, 5000.0), "rss_growth_mb_s": (0.0, 20.0)}
MAX_DURATION_S = 900.0
MAX_COMPOUND = 5


# ------------------------------------------------------------------------------------------ auth
def _tok(request) -> str:
    got = request.headers.get("x-sentinel-token") or request.query_params.get("token") or ""
    if not got:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    return got


def role_of(request) -> str:
    """admin | judge | anonymous (anonymous == no token or a wrong one)."""
    got = _tok(request).encode()
    admin = os.environ.get("SENTINEL_ADMIN_TOKEN", "")
    judge = os.environ.get("SENTINEL_JUDGE_TOKEN", "")
    if admin and got and hmac.compare_digest(got, admin.encode()):
        return "admin"
    if judge and got and hmac.compare_digest(got, judge.encode()):
        return "judge"
    return "anonymous"


def auth_required() -> bool:
    return bool(os.environ.get("SENTINEL_ADMIN_TOKEN"))


def whoami(request) -> dict:
    r = role_of(request)
    if r == "anonymous" and not auth_required():
        r = "admin"  # open dev mode: no admin token configured
    return {"role": r, "auth_required": auth_required(),
            "judge_enabled": bool(os.environ.get("SENTINEL_JUDGE_TOKEN")),
            "scopes": ["*"] if r == "admin" else (JUDGE_SCOPES if r == "judge" else [])}


# ------------------------------------------------------------------------------------------ catalog
def fault(fid: str) -> dict | None:
    return next((f for f in FAULTS if f["id"] == fid), None)


def target_of(svc: str, fid: str) -> str:
    f = fault(fid) or {}
    return f.get("target") or svc


def _ref(t: dict | None) -> dict | None:
    return {"id": t["id"], "slug": t["slug"], "name": t["name"]} if t else None


def expected(fleet, svc: str, fid: str) -> dict:
    """Expected owner ArcMate / consults / fix for injecting ``fid`` on ``svc`` (live from the fleet registry)."""
    f = fault(fid) or {"signals": [], "expected_fix": "investigate from evidence (unknown fault)"}
    tgt = target_of(svc, fid)
    owner, consults = (fleet.preview(tgt, set(f["signals"]), [tgt] + sorted(TOPOLOGY.upstream(tgt)))
                       if fleet else (None, []))
    return {"target": tgt, "expected_owner": _ref(owner), "expected_consults": [_ref(c) for c in consults],
            "expected_fix": f["expected_fix"]}


def catalog(fleet) -> dict:
    svcs = []
    for s in SERVICES:
        owner, _ = fleet.preview(s, set(), [s]) if fleet else (None, [])
        svcs.append({"id": s, "name": s, "owner_arcmate": owner["slug"] if owner else None,
                     "owner_name": owner["name"] if owner else None, "owner_id": owner["id"] if owner else None,
                     "deps": TOPOLOGY.deps(s)})
    faults = [{k: v for k, v in f.items() if k != "signals"} | {
        "name": f["label"], "default_duration_s": 300, "signals": f["signals"],
        "target_rule": f"always lands on {f['target']}" if f.get("target") else "lands on the chosen service"}
        for f in FAULTS]
    return {"services": svcs, "service_ids": list(SERVICES), "faults": faults, "durations": DURATIONS,
            "matrix": {s: {f: expected(fleet, s, f) for f in FAULT_IDS} for s in SERVICES},
            "custom": {"error_rate": {"min": 0, "max": 100, "unit": "%"},
                       "latency_ms": {"min": 0, "max": 5000, "unit": "ms"},
                       "memory_mb_per_min": {"min": 0, "max": 500, "unit": "MB/min"},
                       "log_line": {"max_len": 300},
                       "fields": {"log_line": "str (<=300 chars), logged as ERROR",
                                  "error_rate": "0..1 fraction of requests failing with 500 (percent on /inject)",
                                  "latency_ms": "0..5000 extra latency per request",
                                  "rss_growth_mb_s": "0..20 MB/s memory growth (memory_mb_per_min on /inject)"},
                       "duration_s": "default 120, max 900"},
            "compound_max": MAX_COMPOUND}


def validate_custom(c: Any, percent: bool = False) -> dict:
    """Normalise a judge custom fault. ``percent``: error_rate given as 0-100 and memory as MB/min (UI shape)."""
    if not isinstance(c, dict):
        raise ValueError("custom must be an object")
    out: dict[str, Any] = {"log_line": str(c.get("log_line") or "")[:300]}
    try:
        er = float(c.get("error_rate") or 0)
        if percent:
            if not 0 <= er <= 100:
                raise ValueError("error_rate must be 0-100 (%)")
            er /= 100.0
        lat = float(c.get("latency_ms") or 0)
        if "memory_mb_per_min" in c:
            rss = float(c.get("memory_mb_per_min") or 0) / 60.0
        else:
            rss = float(c.get("rss_growth_mb_s") or 0)
    except (TypeError, ValueError) as e:
        raise ValueError(f"bad custom value: {e}")
    for k, v in (("error_rate", er), ("latency_ms", lat), ("rss_growth_mb_s", rss)):
        lo, hi = CUSTOM_LIMITS[k]
        if not lo <= v <= hi + 1e-9:
            raise ValueError(f"{k} out of range [{lo}, {hi}]")
    out.update(error_rate=round(er, 4), latency_ms=lat, rss_growth_mb_s=round(rss, 4))
    if not (out["log_line"] or er or lat or rss):
        raise ValueError("custom fault needs at least one of log_line, error_rate, latency_ms, rss_growth_mb_s")
    return out


def normalise(item: dict, percent: bool = False) -> dict:
    """One injection request -> {svc, fault, duration_s, custom?}. Accepts svc|service."""
    if not isinstance(item, dict):
        raise ValueError("injection must be an object")
    svc = item.get("svc") or item.get("service")
    if svc not in SERVICES:
        raise ValueError(f"unknown svc {svc!r}; expected one of {SERVICES}")
    fid = item.get("fault") or ("custom" if item.get("custom") else None)
    dur = item.get("duration_s")
    try:
        dur = float(dur) if dur else (120.0 if fid == "custom" else 300.0)
    except (TypeError, ValueError):
        raise ValueError("duration_s must be a number")
    if not 5 <= dur <= MAX_DURATION_S:
        raise ValueError(f"duration_s must be between 5 and {MAX_DURATION_S:.0f}")
    if fid == "custom":
        return {"svc": svc, "fault": "custom", "duration_s": dur,
                "custom": validate_custom(item.get("custom") or {}, percent)}
    if fid not in FAULT_IDS:
        raise ValueError(f"unknown fault {fid!r}; expected one of {FAULT_IDS} or custom")
    return {"svc": svc, "fault": fid, "duration_s": dur}


# ------------------------------------------------------------------------------------------ registry
class Injections:
    """In-process record of judge injections (ids for the UI; ground truth stays in the chaos service)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}

    def add(self, req: dict, res: dict, exp: dict) -> dict:
        now = time.time()
        persists = (fault(req["fault"]) or {}).get("persists", False)
        tgt = res.get("svc") or exp.get("target") or req["svc"]
        owner = exp.get("expected_owner") or {}
        it = {"id": f"inj-{uuid.uuid4().hex[:8]}", "service": tgt, "svc": tgt, "requested_svc": req["svc"],
              "fault": req["fault"], "duration_s": req["duration_s"], "custom": req.get("custom"),
              "started_at": now, "expires_at": None if persists else now + req["duration_s"],
              "owner_arcmate": owner.get("slug"), "owner_name": owner.get("name"), "expected_owner": owner or None,
              "expected_consults": exp.get("expected_consults") or [], "expected_fix": exp.get("expected_fix"),
              "ok": bool(res.get("ok", True)), "detail": res.get("detail")}
        it["expires_ts"] = it["expires_at"]
        with self._lock:
            self.items[it["id"]] = it
        return it

    def active(self) -> list[dict]:
        now = time.time()
        with self._lock:
            return [i for i in self.items.values() if i["ok"] and (i["expires_at"] is None or i["expires_at"] > now)
                    and not i.get("cleared")]

    def get(self, iid: str) -> dict | None:
        return self.items.get(iid)

    def clear(self, svc: str | None = None) -> int:
        n = 0
        with self._lock:
            for i in self.items.values():
                if not i.get("cleared") and (svc in (None, "all") or i["service"] == svc):
                    i["cleared"] = True
                    n += 1
        return n


INJECTIONS = Injections()
