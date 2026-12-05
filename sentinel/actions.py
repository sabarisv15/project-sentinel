"""Safe remediation action catalog + remediation plans.

Every primitive is: validate params against bounds -> pre-snapshot (control + flags of the target in
var/deploy/<svc>.json) -> execute via the service control API -> post-verify (read back GET /_admin/control)
-> automatic undo (restore the snapshot) when verification fails.

`CATALOG` is the single source of truth exposed to ArcMate (GET /api/actions/catalog, `sentinelctl actions`).
`run_plan()` executes an ordered list of primitives; it stops on the first failed step/verification and
reverts every step already applied, in reverse order.
"""
from __future__ import annotations

import time
from typing import Any, Callable

# Per-key bounds for set_config. Values outside bounds are rejected, never clamped silently.
CONFIG_BOUNDS: dict[str, dict[str, Any]] = {
    "upstream_timeout_s": {"type": "float", "min": 0.1, "max": 5.0, "services": "*",
                           "help": "timeout for outbound calls to dependencies"},
    "pool_size": {"type": "int", "min": 1, "max": 64, "services": ["dbproxy"],
                  "help": "database connection pool size"},
}
FEATURE_FLAGS = {"new_pricing": "pricing code path shipped in the latest release (kill switch for bad deploys)",
                 "recommendations": "optional recommendations widget", "catalog_cache": "serve catalog from cache"}

P = dict  # readability

CATALOG: dict[str, dict[str, Any]] = {
    # ---- original primitives (process / deploy level) ----
    "restart": P(risk="low", description="restart the service process", params={},
                 undo="none (stateless)", fixes=["crash", "memory_leak", "cpu_spike", "error_burst"]),
    "scale": P(risk="low", description="change replica count (capacity)",
               params={"replicas": P(type="int", min=1, max=10, required=True)},
               undo="scale back to previous replicas", fixes=["traffic_spike", "latency"]),
    "rollback": P(risk="medium", description="roll back to the previous release", params={},
                  undo="roll forward", fixes=["bad_deploy"]),
    "isolate": P(risk="medium", description="take the service out of traffic; callers use fallbacks", params={},
                 undo="unisolate", fixes=["error_burst", "dependency_timeout"]),
    "unisolate": P(risk="low", description="return an isolated service to traffic", params={}, undo="isolate",
                   fixes=[]),
    "clear_cache": P(risk="low", description="drop the in-memory cache", params={}, undo="none (cache rewarms)",
                     fixes=["memory_leak"]),
    # ---- new safe primitives (control plane, all reversible) ----
    "set_config": P(risk="low", description="override a runtime config key within per-key bounds",
                    params={"key": P(type="str", enum=list(CONFIG_BOUNDS), required=True),
                            "value": P(type="number", required=True, bounds={k: [v["min"], v["max"]]
                                                                             for k, v in CONFIG_BOUNDS.items()})},
                    undo="restore previous value", fixes=["dependency_timeout", "db_pool_exhaustion"]),
    "toggle_feature_flag": P(risk="low", description="turn a feature flag on/off",
                             params={"flag": P(type="str", enum=list(FEATURE_FLAGS), required=True),
                                     "enabled": P(type="bool", required=True)},
                             undo="restore previous flag value", fixes=["bad_deploy", "error_burst"]),
    "resize_pool": P(risk="medium", description="resize the dbproxy connection pool",
                     params={"size": P(type="int", min=1, max=64, required=True)}, services=["dbproxy"],
                     undo="restore previous pool size", fixes=["db_pool_exhaustion"]),
    "shed_load": P(risk="low", description="rate-limit incoming requests (token bucket, excess gets 429)",
                   params={"rps": P(type="float", min=1, max=10000, required=True)},
                   undo="remove the rate limit", fixes=["traffic_spike", "cpu_spike"]),
    "circuit_break": P(risk="low", description="open/close this caller's circuit breaker to a dependency "
                                                "(fail fast and use the fallback path)",
                       params={"dep": P(type="str", enum="dependencies of svc", required=True),
                               "open": P(type="bool", default=True)},
                       undo="restore previous breaker state", fixes=["dependency_timeout", "latency", "error_burst"]),
    "drain": P(risk="medium", description="drain the instance: callers stop routing to it and use fallbacks",
               params={"enabled": P(type="bool", default=True)}, undo="undrain",
               fixes=["error_burst", "memory_leak"]),
    "clear_queue": P(risk="low", description="fail queued requests/pool waiters fast to recover from a backlog",
                     params={}, undo="none (requests are retried by clients)", fixes=["traffic_spike",
                                                                                         "db_pool_exhaustion"]),
    "traffic_shift": P(risk="medium", description="set the % of traffic served by the newest (canary) release; "
                                                   "0 = canary rollback without restart",
                       params={"canary_weight": P(type="float", min=0, max=100, required=True)},
                       undo="restore previous split", fixes=["bad_deploy"]),
    "remediation_plan": P(risk="max of steps", description="ordered list of primitives; each step is policy-"
                                                            "checked, verified, and the plan reverts on first failure",
                          params={"steps": P(type="list", required=True,
                                             item="{kind, svc?, params}", max_items=6)},
                          undo="all applied steps are reverted in reverse order", fixes=["*"]),
}
CONTROL_ACTIONS = ("set_config", "toggle_feature_flag", "resize_pool", "shed_load", "circuit_break", "drain",
                   "clear_queue", "traffic_shift")
ALL_KINDS = tuple(CATALOG)
LEGACY = ("restart", "scale", "rollback", "isolate", "unisolate", "clear_cache")
MAX_PLAN_STEPS = 6


def catalog(services: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """JSON-able catalog for ArcMate: params, bounds, risk, undo, which faults each action fixes."""
    from services.common import DEPS

    deps = services or DEPS
    return {"actions": [{"kind": k, **v} for k, v in CATALOG.items()], "config_bounds": CONFIG_BOUNDS,
            "feature_flags": FEATURE_FLAGS, "services": {s: {"deps": d} for s, d in deps.items()},
            "max_plan_steps": MAX_PLAN_STEPS}


def _num(v: Any, spec: dict[str, Any], name: str) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number")
    lo, hi = spec.get("min"), spec.get("max")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ValueError(f"{name}={v} out of bounds [{lo}, {hi}]")
    return int(x) if spec.get("type") == "int" else x


def validate(kind: str, svc: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """Return normalised params or raise ValueError. Never clamps: out-of-bounds is an error."""
    from services.common import DEPS, SERVICES

    if kind not in CATALOG:
        raise ValueError(f"unknown action {kind}; expected one of {ALL_KINDS}")
    spec = CATALOG[kind]
    if svc not in SERVICES and kind != "remediation_plan":
        raise ValueError(f"unknown service {svc}")
    if spec.get("services") and svc not in spec["services"]:
        raise ValueError(f"{kind} only applies to {spec['services']}")
    p = {k: v for k, v in (params or {}).items() if k in spec["params"]}
    for name, ps in spec["params"].items():
        if ps.get("required") and name not in p:
            raise ValueError(f"{kind} requires param {name}")
        if name not in p and "default" in ps:
            p[name] = ps["default"]
    if kind == "set_config":
        key = str(p["key"])
        b = CONFIG_BOUNDS.get(key)
        if b is None:
            raise ValueError(f"config key {key} not allowed; allowed: {list(CONFIG_BOUNDS)}")
        if b["services"] != "*" and svc not in b["services"]:
            raise ValueError(f"config key {key} only applies to {b['services']}")
        p["value"] = _num(p["value"], b, key)
    elif kind == "toggle_feature_flag":
        if p["flag"] not in FEATURE_FLAGS:
            raise ValueError(f"unknown flag {p['flag']}; allowed: {list(FEATURE_FLAGS)}")
        p["enabled"] = bool(p["enabled"])
    elif kind == "circuit_break":
        if p["dep"] not in DEPS.get(svc, []):
            raise ValueError(f"{p['dep']} is not a dependency of {svc} (deps: {DEPS.get(svc, [])})")
        p["open"] = bool(p.get("open", True))
    elif kind == "drain":
        p["enabled"] = bool(p.get("enabled", True))
    elif kind == "remediation_plan":
        steps = p.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("remediation_plan needs a non-empty steps list")
        if len(steps) > MAX_PLAN_STEPS:
            raise ValueError(f"remediation_plan allows at most {MAX_PLAN_STEPS} steps")
        norm = []
        for i, st in enumerate(steps):
            k, s2 = st.get("kind"), st.get("svc") or svc
            if k == "remediation_plan":
                raise ValueError("plans cannot nest")
            try:
                norm.append({"kind": k, "svc": s2, "params": validate(k, s2, st.get("params") or {})})
            except ValueError as e:
                raise ValueError(f"step {i + 1} ({k}): {e}")
        p["steps"] = norm
    else:
        for name, ps in spec["params"].items():
            if name in p and ps.get("type") in ("int", "float"):
                p[name] = _num(p[name], ps, name)
    return p


def expected(kind: str, params: dict[str, Any]) -> Callable[[dict[str, Any]], bool]:
    """Post-verify predicate over GET /_admin/control of the target."""
    c = lambda st: st.get("control") or {}  # noqa: E731
    if kind == "set_config":
        return lambda st: (c(st).get("config") or {}).get(params["key"]) == params["value"] and (
            params["key"] != "pool_size" or st.get("pool_size") == params["value"])
    if kind == "toggle_feature_flag":
        return lambda st: (st.get("flags") or {}).get(params["flag"]) == params["enabled"]
    if kind == "resize_pool":
        return lambda st: st.get("pool_size") == params["size"]
    if kind == "shed_load":
        return lambda st: c(st).get("rate_limit_rps") == params["rps"]
    if kind == "circuit_break":
        return lambda st: bool((c(st).get("circuits") or {}).get(params["dep"])) == params["open"]
    if kind == "drain":
        return lambda st: bool(c(st).get("draining")) == params["enabled"]
    if kind == "traffic_shift":
        return lambda st: c(st).get("canary_weight") == params["canary_weight"]
    return lambda st: True


def plan_risk(step_risks: list[str]) -> str:
    order = ["low", "medium", "high"]
    return max(step_risks or ["low"], key=lambda r: order.index(r) if r in order else 2)


def run_plan(executor: Any, steps: list[dict[str, Any]],
             gate: Callable[[dict[str, Any]], tuple[bool, str]] | None = None,
             verify: Callable[[dict[str, Any], dict[str, Any]], tuple[bool, str]] | None = None,
             settle_s: float = 0.0) -> dict[str, Any]:
    """Run steps in order. gate(step) -> (allowed, reason) is the per-step policy check; verify(step, result)
    -> (ok, detail) is an optional extra health check. Stops + reverts applied steps on first failure."""
    applied: list[tuple[dict[str, Any], dict[str, Any]]] = []
    report: list[dict[str, Any]] = []
    t0 = time.time()

    def revert(why: str) -> dict[str, Any]:
        undone = []
        for st, res in reversed(applied):
            u = executor.undo(st["svc"], res.get("snapshot")) if res.get("snapshot") is not None else \
                {"ok": True, "detail": f"{st['kind']} has no undo"}
            undone.append({"kind": st["kind"], "svc": st["svc"], **u})
        return {"ok": False, "detail": f"plan stopped: {why}; reverted {len(undone)} step(s)", "steps": report,
                "reverted": undone, "duration_s": round(time.time() - t0, 2)}

    for i, st in enumerate(steps):
        if gate is not None:
            allowed, reason = gate(st)
            if not allowed:
                report.append({"step": i + 1, **st, "ok": False, "detail": f"policy: {reason}"})
                return revert(f"step {i + 1} {st['kind']} not allowed by policy ({reason})")
        res = executor.execute(st["kind"], st["svc"], **st.get("params", {}))
        report.append({"step": i + 1, **st, **{k: v for k, v in res.items() if k != "snapshot"}})
        if res.get("ok"):
            applied.append((st, res))
        if not res.get("ok"):
            return revert(f"step {i + 1} {st['kind']} {st['svc']} failed: {res.get('detail')}")
        if verify is not None:
            if settle_s:
                time.sleep(settle_s)
            ok, detail = verify(st, res)
            report[-1]["verification"] = detail
            if not ok:
                return revert(f"step {i + 1} verification failed: {detail}")
    return {"ok": True, "detail": f"plan applied {len(steps)} step(s)", "steps": report,
            "duration_s": round(time.time() - t0, 2),
            "undo": [{"svc": st["svc"], "snapshot": r.get("snapshot")} for st, r in applied if r.get("snapshot")]}
