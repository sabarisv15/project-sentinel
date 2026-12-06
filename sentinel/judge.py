"""Judge path: scoped SENTINEL_JUDGE_TOKEN, chaos catalog (faults, expected owner ArcMate + fix), custom-fault
validation and an in-process injection registry (ids, expiry, owner) for the ArcNave "Break something" panel."""
from __future__ import annotations

import hmac
import os
import re
import threading
import time
import uuid
from typing import Any

from .topology import TOPOLOGY
from . import plain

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
MAX_RANDOM_LIVE = int(os.environ.get("SENTINEL_CHAOS_RANDOM_LIVE", "2"))  # concurrent random breaks


# ------------------------------------------------------------------------------------------ auth
def _tok(request) -> str:
    got = request.headers.get("x-sentinel-token") or request.query_params.get("token") or ""
    if not got:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    return got


ADMIN_ONLY_MSG = "This action needs the admin token. Judges can do everything else."


def open_mode() -> bool:
    """SENTINEL_OPEN=1 (or SENTINEL_OPEN_JUDGE=1): anonymous visitors get full admin rights everywhere; only loose
    per-IP safety throttles apply (chaos at most 1 per 3 s)."""
    return any(os.environ.get(k, "").strip().lower() in ("1", "true", "yes", "on")
               for k in ("SENTINEL_OPEN", "SENTINEL_OPEN_JUDGE"))


def token_role(request) -> str:
    """Role from the presented token only: admin | judge | anonymous."""
    got = _tok(request).encode()
    admin = os.environ.get("SENTINEL_ADMIN_TOKEN", "")
    judge = os.environ.get("SENTINEL_JUDGE_TOKEN", "")
    if admin and got and hmac.compare_digest(got, admin.encode()):
        return "admin"
    if judge and got and hmac.compare_digest(got, judge.encode()):
        return "judge"
    return "anonymous"


_LOCAL_PEERS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


def from_front_end(request) -> bool:
    """True only for requests that came through the Cloud Run front end: X-Forwarded-For is present, the direct
    peer is not loopback / in-container (the API runs with --no-proxy-headers so the peer is the real socket
    peer), and the request carries no ArcMate agent identity. An ArcMate can never get the open grant."""
    h = request.headers
    if not (h.get("x-forwarded-for") or "").strip():
        return False
    if h.get("x-sentinel-agent") or h.get("x-arcmate-session") or h.get("x-arcmate-agent"):
        return False
    peer = getattr(getattr(request, "client", None), "host", None) or ""
    extra = {p.strip() for p in os.environ.get("SENTINEL_AGENT_GATEWAY_PEERS", "").split(",") if p.strip()}
    if peer in _LOCAL_PEERS or peer in extra or peer.startswith("127.") or peer.startswith("::ffff:127."):
        return False
    return True


def role_of(request) -> str:
    """admin | judge | anonymous. With SENTINEL_OPEN=1 an anonymous browser request through the front end is admin."""
    r = token_role(request)
    return "admin" if r == "anonymous" and is_open(request) else r


def is_open(request) -> bool:
    """Anonymous front-end caller with admin rights via SENTINEL_OPEN (gets the loose safety throttles)."""
    return open_mode() and token_role(request) == "anonymous" and from_front_end(request)


def client_ip(request) -> str:
    xff = request.headers.get("x-forwarded-for") or ""
    if xff.strip():
        return xff.split(",")[0].strip()
    return getattr(getattr(request, "client", None), "host", None) or "unknown"


# loose per-IP safety throttles for anonymous (open-mode) calls; a normal user never hits them
LIMITS: dict[str, list[tuple[int, float]]] = {"chaos": [(1, 3.0)]}


class RateLimited(Exception):
    def __init__(self, msg: str, retry_after: float):
        super().__init__(msg)
        self.retry_after = max(1, int(retry_after + 0.999))


class Limiter:
    def __init__(self):
        self._lock = threading.Lock()
        self.hits: dict[tuple[str, str], list[float]] = {}

    def reset(self) -> None:
        with self._lock:
            self.hits.clear()

    def check(self, ip: str, cat: str, now: float | None = None) -> None:
        rules = LIMITS.get(cat) or []
        if not rules:
            return
        now = now or time.time()
        with self._lock:
            h = [t for t in self.hits.get((ip, cat), []) if now - t < max(w for _, w in rules)]
            for n, w in rules:
                recent = [t for t in h if now - t < w]
                if len(recent) >= n:
                    wait = w - (now - min(recent))
                    raise RateLimited(f"One break at a time: try again in {int(wait + 0.999)} s.", wait)
            h.append(now)
            self.hits[(ip, cat)] = h


LIMITER = Limiter()


def auth_required() -> bool:
    return bool(os.environ.get("SENTINEL_ADMIN_TOKEN"))


def whoami(request) -> dict:
    r = role_of(request)
    if r == "anonymous" and not auth_required():
        r = "admin"  # open dev mode: no admin token configured
    return {"role": r, "auth_required": auth_required() and not is_open(request), "open": is_open(request),
            "via": "token" if token_role(request) != "anonymous" else ("open" if is_open(request) else "none"),
            "read_only": r == "anonymous",
            "judge_enabled": bool(os.environ.get("SENTINEL_JUDGE_TOKEN")) or open_mode(),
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
                     "owner_name": plain.display_name(owner["name"]) if owner else None, "owner_id": owner["id"] if owner else None,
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
              "started_at": now, "expires_at": now + (HARD_EXPIRY_S if persists else min(req["duration_s"], HARD_EXPIRY_S)),
              "owner_arcmate": owner.get("slug"), "owner_name": plain.display_name(owner.get("name")) if owner.get("name") else None, "expected_owner": owner or None,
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

    def clear_id(self, iid: str) -> None:
        with self._lock:
            if iid in self.items:
                self.items[iid]["cleared"] = True

    def clear(self, svc: str | None = None) -> int:
        n = 0
        with self._lock:
            for i in self.items.values():
                if not i.get("cleared") and (svc in (None, "all") or i["service"] == svc):
                    i["cleared"] = True
                    n += 1
        return n


INJECTIONS = Injections()


# ------------------------------------------------------------------------------------------ random break
def services_for(fid: str) -> list[str]:
    """Services a fault can sensibly be injected on (db pool always lands on dbproxy; a dependency timeout
    needs a service that has a downstream dependency)."""
    if fid == "db_pool_exhaustion":
        return ["dbproxy"]
    if fid == "dependency_timeout":
        return [s for s in SERVICES if TOPOLOGY.deps(s)]
    return list(SERVICES)


def _approval_svcs() -> set[str]:
    """Services where any fix is critical (stateful or protected tier): the fix waits for a human OK."""
    try:
        from .safeguards import load_policy
        pol = load_policy() or {}
    except Exception:
        pol = {}
    return {s for s in SERVICES if TOPOLOGY.is_stateful(s)} | set(pol.get("stateful_services") or []) | \
        set(pol.get("protected_services") or [])


class RandomBreaker:
    """Non-repetitive random faults: a shuffled bag of all 8 faults (every fault before any repeat), a random
    valid service, never the previous (fault, svc) pair; sometimes a compound pair or a custom fault.

    Self-healing comes first: every fault in a round lands on a service the ArcMate may fix on its own, and the
    one fault whose fix needs a human OK (a restart on the stateful database tier) is always the last pick of the
    round, on its own (no compound, no custom in that slot)."""

    LOG_LINES = ["upstream TLS handshake failed: certificate expired", "cache stampede: 4k misses/s on hot key",
                 "feature flag service returned malformed payload", "disk quota exceeded writing audit log",
                 "clock skew detected: token not yet valid", "thread pool saturated: 64/64 workers busy",
                 "serialization error: unexpected field 'qty_v2'", "rate limiter misconfigured: burst=0"]

    def __init__(self, rnd=None, p_compound: float = 0.15, p_custom: float = 0.15, approval_svcs=None):
        import random
        self.rnd = rnd or random.Random()
        self.approval_svcs = set(_approval_svcs() if approval_svcs is None else approval_svcs)
        self.p_compound, self.p_custom = p_compound, p_custom
        self.bag: list[str] = []
        self.last: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def needs_approval(self, fid: str) -> bool:
        """True when the fault can only land on an approval-tier service (its fix needs a human OK)."""
        return bool(services_for(fid)) and all(s in self.approval_svcs for s in services_for(fid))

    def _refill(self) -> None:
        auto = [f for f in FAULT_IDS if not self.needs_approval(f)]
        gated = [f for f in FAULT_IDS if self.needs_approval(f)]
        self.rnd.shuffle(auto)
        self.rnd.shuffle(gated)
        self.bag = gated + auto  # pop() takes from the end: self-healing faults first, approval faults last

    def _last_slot(self) -> bool:
        """The round is down to its approval-gated fault(s)."""
        return bool(self.bag) and all(self.needs_approval(f) for f in self.bag)

    def _next_fault(self) -> str:
        if not self.bag:
            self._refill()
        return self.bag.pop()

    def _one(self, avoid_pairs: set, avoid_svcs: set) -> dict:
        fid = self._next_fault()
        if not self.needs_approval(fid):  # self-healing slot: keep it off the approval tier
            avoid_svcs = set(avoid_svcs) | self.approval_svcs
        svcs = [s for s in services_for(fid) if (fid, s) not in avoid_pairs and s not in avoid_svcs] or \
            [s for s in services_for(fid) if (fid, s) not in avoid_pairs and s not in self.approval_svcs] or \
            [s for s in services_for(fid) if (fid, s) not in avoid_pairs] or services_for(fid)
        return {"svc": self.rnd.choice(svcs), "fault": fid, "duration_s": float(self.rnd.choice([120, 180, 300]))}

    def _custom(self, avoid_svcs: set) -> dict:
        r = self.rnd
        c = {"log_line": r.choice(self.LOG_LINES), "error_rate": round(r.uniform(0.15, 0.6), 2),
             "latency_ms": float(r.choice([0, 300, 600, 1200])), "rss_growth_mb_s": float(r.choice([0, 0, 1, 3]))}
        svcs = [s for s in SERVICES if s not in avoid_svcs and s not in self.approval_svcs
                and ("custom", s) not in self.last] or [s for s in SERVICES if s not in self.approval_svcs] or \
            list(SERVICES)
        return {"svc": r.choice(svcs), "fault": "custom", "duration_s": 120.0, "custom": c}

    def pick(self, busy: set[str] | None = None) -> list[dict]:
        """-> 1 or 2 normalised injections. ``busy``: services with a live fault (avoided when possible)."""
        with self._lock:
            busy = set(busy or ())
            if not self.bag:
                self._refill()
            x = self.rnd.random()
            if self._last_slot():  # the approval fault closes the round, alone
                out = [self._one(self.last, busy)]
            elif x < self.p_custom:
                out = [self._custom(busy)]
            else:
                out = [self._one(self.last, busy)]
                if x < self.p_custom + self.p_compound and self.bag and not self._last_slot():
                    second = self._one(self.last, busy | {out[0]["svc"], target_of(out[0]["svc"], out[0]["fault"])})
                    if target_of(second["svc"], second["fault"]) != target_of(out[0]["svc"], out[0]["fault"]):
                        out.append(second)
            self.last = {(i["fault"], i["svc"]) for i in out}
            return out


BREAKER = RandomBreaker()


def label_of(items: list[dict]) -> str:
    parts = []
    for i in items:
        f = fault(i["fault"])
        name = f["label"] if f else "Custom fault"
        parts.append(f"{name} on {target_of(i['svc'], i['fault'])}")
    return " + ".join(parts)


# ------------------------------------------------------------------------------------------ durable history
_HIST_DDL = ("CREATE TABLE IF NOT EXISTS chaos_history(id TEXT PRIMARY KEY, ts REAL, fault TEXT, svc TEXT, "
             "duration_s REAL, params_json TEXT, source TEXT, ok INTEGER, incident_id TEXT)")


def _ensure_hist(db) -> None:
    db.x(_HIST_DDL)
    for col, typ in (("resolved_ts", "REAL"), ("cleared_ts", "REAL"), ("outcome", "TEXT")):
        try:
            db.x(f"ALTER TABLE chaos_history ADD COLUMN {col} {typ}")
        except Exception:
            pass  # already there


def link_incident(incs: list[dict], svc: str, ts: float) -> Any:
    """Incident an injection on ``svc`` at ``ts`` belongs to: one already open on that service at injection time
    (the fault got merged into it as an impacted service), else the first one opened on it within 10 min."""
    on = [i for i in incs if svc in (i.get("services") or [])]
    open_then = [i for i in on if (i.get("opened_ts") or 0) <= ts + 5
                 and (i.get("closed_ts") is None or i["closed_ts"] >= ts)]
    if open_then:
        return max(open_then, key=lambda i: i.get("opened_ts") or 0)["id"]
    later = [i for i in on if ts - 5 <= (i.get("opened_ts") or 0) <= ts + 600]
    return min(later, key=lambda i: i["opened_ts"])["id"] if later else None


HARD_EXPIRY_S = float(os.environ.get("SENTINEL_CHAOS_MAX_S", "600"))
RECOVER_HEALTHY_S = float(os.environ.get("SENTINEL_CHAOS_RECOVER_S", "20"))


def expires_at(r: dict) -> float:
    """Every injection has a hard expiry (safety net), persisting faults (crash, bad_deploy) included."""
    persists = (fault(r["fault"]) or {}).get("persists", False)
    dur = r.get("duration_s") or HARD_EXPIRY_S
    return r["ts"] + (HARD_EXPIRY_S if persists else min(dur, HARD_EXPIRY_S))


def _unhealthy(m: dict) -> bool:
    return (m.get("up", 1) < 1 or m.get("health", 1) < 1 or m.get("error_rate", 0) > 0.05
            or m.get("latency_p95_ms", 0) > 500)


def recovery(db, svc: str, since: float, now: float, healthy_s: float | None = None) -> float | None:
    """Seconds the service took to recover on its own: it was unhealthy after ``since`` and has been healthy for
    the last ``healthy_s`` seconds. None when it never broke or hasn't recovered yet."""
    rows = db.q("SELECT ts, name, value FROM metrics WHERE svc=? AND ts>=? AND name IN "
                "('up','health','error_rate','latency_p95_ms') ORDER BY ts", (svc, since))
    by_ts: dict[float, dict] = {}
    for r in rows:
        by_ts.setdefault(r["ts"], {})[r["name"]] = r["value"]
    samples = sorted(by_ts.items())
    healthy_s = RECOVER_HEALTHY_S if healthy_s is None else healthy_s
    bad = [t for t, m in samples if _unhealthy(m)]
    if not bad:
        return None
    last_bad = max(bad)
    good_after = [t for t, m in samples if t > last_bad]
    if len(good_after) < 2 or now - last_bad < healthy_s:
        return None
    return max(0.0, min(good_after) - since)


def reconcile_plan(db, now: float | None = None) -> list[tuple[dict, str, Any]]:
    """What to auto-clear now: (row, reason, extra). reason: resolved (linked incident closed) | recovered (the
    service healed by itself, no incident) | expired (hard expiry)."""
    now = now or time.time()
    out = []
    for r in history(db, limit=2000):  # also links incident ids
        if r.get("resolved_ts") or r.get("cleared_ts") or not r["ok"]:
            continue
        iid = r.get("incident_id")
        if iid:
            inc = db.get_incident(int(iid)) if str(iid).isdigit() else db.get_incident(iid)
            if inc and inc.get("status") in ("resolved", "closed"):
                out.append((r, "resolved", iid))
                continue
        if now >= expires_at(r):
            out.append((r, "expired", None))
            continue
        if not iid and now - r["ts"] >= RECOVER_HEALTHY_S:
            took = recovery(db, r["svc"], r["ts"], now)
            if took is not None:
                out.append((r, "recovered", took))
    return out


def recovered_text(r: dict, took: float) -> str:
    f = fault(r["fault"])
    what = (f["label"].lower() if f else "custom fault")
    secs = max(1, int(round(took)))
    return f"The {r['svc']} {what} recovered on its own in {secs} second{'s' if secs != 1 else ''}. No action needed."


def history_add(db, it: dict, source: str) -> None:
    import json
    _ensure_hist(db)
    db.x("INSERT OR REPLACE INTO chaos_history(id, ts, fault, svc, duration_s, params_json, source, ok, incident_id) "
         "VALUES(?,?,?,?,?,?,?,?,?)", (it["id"], it["started_at"], it["fault"], it["service"], it["duration_s"],
                                       json.dumps(it.get("custom") or {}), source, 1 if it.get("ok") else 0, None))


def history(db, since: float | None = None, until: float | None = None, limit: int = 500) -> list[dict]:
    """Chaos history, newest first; incident_id is linked lazily to the first incident on that service opened
    within 10 minutes after the injection."""
    import json
    _ensure_hist(db)
    rows = db.q("SELECT * FROM chaos_history WHERE ts>=? AND ts<=? ORDER BY ts DESC LIMIT ?",
                (since or 0, until or 1e12, limit))
    incs = None
    for r in rows:
        r["params"] = json.loads(r.pop("params_json") or "{}")
        r["ok"] = bool(r["ok"])
        if r["incident_id"] is None and r["ok"]:
            if incs is None:
                incs = db.list_incidents(limit=500)
            iid = link_incident(incs, r["svc"], r["ts"])
            if iid is not None:
                r["incident_id"] = str(iid)
                db.x("UPDATE chaos_history SET incident_id=? WHERE id=?", (str(iid), r["id"]))
        if r["incident_id"] is not None:
            r["incident_id"] = str(r["incident_id"])
        r["label"] = label_of([{"svc": r["svc"], "fault": r["fault"]}])
    return rows


def mark_cleared(db, svc: str | None = None, hid: str | None = None) -> None:
    """Manual clear: history rows on ``svc`` (or all, or one id) stop counting as active."""
    _ensure_hist(db)
    now = time.time()
    if hid:
        db.x("UPDATE chaos_history SET cleared_ts=? WHERE id=? AND cleared_ts IS NULL", (now, hid))
    elif svc in (None, "all"):
        db.x("UPDATE chaos_history SET cleared_ts=? WHERE cleared_ts IS NULL", (now,))
    else:
        db.x("UPDATE chaos_history SET cleared_ts=? WHERE svc=? AND cleared_ts IS NULL", (now, svc))


def mark_resolved(db, hid: str, outcome: str = "resolved") -> None:
    now = time.time()
    db.x("UPDATE chaos_history SET resolved_ts=?, cleared_ts=COALESCE(cleared_ts, ?), outcome=? WHERE id=?",
         (now, now, outcome, hid))


def active(db, now: float | None = None) -> list[dict]:
    """Unresolved, still-active injections (durable): not resolved, not cleared, not expired."""
    now = now or time.time()
    out = []
    for r in history(db, limit=2000):
        if r.get("resolved_ts") or r.get("cleared_ts") or not r["ok"]:
            continue
        exp = expires_at(r)
        if exp <= now:
            continue
        out.append({"id": r["id"], "fault": r["fault"], "svc": r["svc"], "label": r["label"],
                    "incident_id": r["incident_id"], "ts": r["ts"], "expires_at": exp})
    return sorted(out, key=lambda i: i["ts"])  # oldest first
