"""Synthetic telemetry generator (fixtures for tests / offline replay). Mimics the collector's derived metrics
and the demo services' log lines for each chaos fault."""
from __future__ import annotations

import json
import random

from .topology import TOPOLOGY

BASE = {"gateway": 200.0, "orders": 130.0, "payments": 48.0, "inventory": 22.0, "dbproxy": 24.0}


def normal(svc: str, rnd: random.Random) -> dict[str, float]:
    m = {"up": 1.0, "health": 1.0, "latency_p95_ms": BASE[svc] * rnd.uniform(0.9, 1.1),
         "latency_p50_ms": BASE[svc] * 0.6, "error_rate": 0.0 if rnd.random() < 0.9 else 0.01,
         "rps": 2.5 * rnd.uniform(0.9, 1.1), "cpu": rnd.uniform(0.5, 3.0), "rss_mb": 62 + rnd.uniform(-0.5, 0.5),
         "replicas": 1.0}
    if svc == "dbproxy":
        m.update(pool_in_use=rnd.choice([0, 1]), pool_size=10, pool_util=rnd.choice([0.0, 0.1]))
    return m


def apply_custom(spec: dict, target: str, t: float, m: dict[str, dict[str, float]], logs: list,
                 rnd: random.Random, ts: float) -> None:
    """Custom fault: the given log line and metric effects on ``target``; symptoms propagate upstream."""
    up_chain = sorted(TOPOLOGY.upstream(target))
    lat, err, grow = float(spec.get("latency_ms") or 0), float(spec.get("error_rate") or 0), \
        float(spec.get("rss_growth_mb_s") or 0)
    if lat:
        m[target]["latency_p95_ms"] += lat
        for s in up_chain:
            m[s]["latency_p95_ms"] += lat
    if err:
        m[target]["error_rate"] = max(m[target]["error_rate"], err)
        for s in up_chain:
            m[s]["error_rate"] = max(m[s]["error_rate"], err * 0.7)
            if rnd.random() < 0.5:
                callee = TOPOLOGY.deps(s)[0] if TOPOLOGY.deps(s) else target
                logs.append((ts, s, "ERROR", f"upstream error from {callee}: HTTP 500", {"dep": callee, "code": 502}))
    if grow:
        m[target]["rss_mb"] += grow * t
    if spec.get("log_line"):
        level = str(spec.get("level") or ("ERROR" if err else "WARN")).upper()
        logs.append((ts, target, level, str(spec["log_line"])[:300], {"fault_source": "custom"}))


def apply_fault(fault: str, target: str, t: float, m: dict[str, dict[str, float]], logs: list, rnd: random.Random,
                ts: float, custom: dict | None = None) -> None:
    """Mutate metrics m (svc -> metrics) at ``t`` seconds into the fault; append (ts, svc, level, msg, extra)."""
    if fault == "custom":
        return apply_custom(custom or {}, target, t, m, logs, rnd, ts)
    up_chain = sorted(TOPOLOGY.upstream(target))

    def propagate_latency(extra: float):
        for s in up_chain:
            m[s]["latency_p95_ms"] += extra

    def propagate_errors(rate: float, dep: str):
        for s in up_chain:
            m[s]["error_rate"] = max(m[s]["error_rate"], rate)
            if rnd.random() < 0.6:
                callee = TOPOLOGY.deps(s)[0] if TOPOLOGY.deps(s) else dep
                logs.append((ts, s, "ERROR", f"upstream error from {callee}: HTTP 500", {"dep": callee, "code": 502}))

    if fault == "memory_leak":
        m[target]["rss_mb"] += 3.0 * t
        if t > 20 and rnd.random() < 0.2:
            logs.append((ts, target, "WARN", "heap usage growing; session cache not evicted", {}))
    elif fault == "cpu_spike":
        m[target]["cpu"] = 98 + rnd.uniform(0, 3)
        m[target]["latency_p95_ms"] += 800
        propagate_latency(800)
    elif fault == "latency":
        m[target]["latency_p95_ms"] += 700 + rnd.uniform(0, 200)
        propagate_latency(750)
        logs.append((ts, target, "WARN", "slow request", {"latency_ms": 1100}))
    elif fault == "error_burst":
        m[target]["error_rate"] = 0.5
        logs.append((ts, target, "ERROR", "unhandled exception: RuntimeError: internal error: worker state corrupted",
                     {"exc": "Traceback...\nRuntimeError: internal error", "code": 500}))
        propagate_errors(0.3, target)
    elif fault == "crash":
        m[target].update(up=0.0, health=0.0, error_rate=0.0, rps=0.0)
        if t < 2.5:
            logs.append((ts, target, "FATAL", "unrecoverable error: segmentation fault in worker; process exiting", {}))
        for s in up_chain:
            m[s]["error_rate"] = 0.6
            m[s]["health"] = 0.5
            logs.append((ts, s, "ERROR", f"connection refused calling {TOPOLOGY.deps(s)[0]}",
                         {"dep": TOPOLOGY.deps(s)[0]}))
    elif fault == "bad_deploy":
        m[target]["error_rate"] = 0.4
        m[target]["health"] = 0.5
        logs.append((ts, target, "ERROR", "unhandled exception: TypeError: 'NoneType' object is not subscriptable",
                     {"exc": "Traceback...\nTypeError", "version": "3.0.8", "code": 500}))
        propagate_errors(0.25, target)
    elif fault == "db_pool_exhaustion":
        m[target].update(pool_in_use=10, pool_size=10, pool_util=1.0)
        m[target]["latency_p95_ms"] += 1900
        logs.append((ts, target, "ERROR", "pool exhausted: timed out waiting for connection", {"code": 503}))
        for s in up_chain:
            m[s]["latency_p95_ms"] += 2000
            m[s]["error_rate"] = 0.4
        logs.append((ts, "payments", "ERROR", "timeout calling dbproxy", {"dep": "dbproxy", "error": "ReadTimeout"}))
    elif fault == "dependency_timeout":
        dep = TOPOLOGY.deps(target)[0] if TOPOLOGY.deps(target) else target
        m[target]["latency_p95_ms"] = 2050
        m[target]["error_rate"] = 0.5
        if dep in m and dep != target:  # the caller's requests never reach the callee: it goes idle, not unhealthy
            m[dep]["rps"] = 0.0
            m[dep]["cpu"] = 0.3
        logs.append((ts, target, "ERROR", f"timeout calling {dep}", {"dep": dep, "error": "ReadTimeout",
                                                                      "code": 504}))
        for s in up_chain:
            m[s]["latency_p95_ms"] = 2100
            m[s]["error_rate"] = 0.5
            logs.append((ts, s, "ERROR", f"upstream error from {TOPOLOGY.deps(s)[0]}: HTTP 504",
                         {"dep": TOPOLOGY.deps(s)[0]}))


def generate(db, fault: str | None, target: str | None, t0: float, baseline_s: float = 120, fault_s: float = 30,
             step: float = 2.0, seed: int = 7, healed_after: float | None = None, custom: dict | None = None) -> None:
    rnd = random.Random(seed)
    ts = t0
    end = t0 + baseline_s + fault_s
    rows, logs = [], []
    if fault == "bad_deploy":
        db.add_event(target, "deploy", "3.0.7->3.0.8", ts=t0 + baseline_s - 1)
    if fault == "crash":
        db.add_event(target, "health", "ok->down", ts=t0 + baseline_s + 1)
    while ts < end:
        m = {s: normal(s, rnd) for s in TOPOLOGY.nodes}
        t = ts - (t0 + baseline_s)
        if fault and t >= 0 and (healed_after is None or t < healed_after):
            apply_fault(fault, target, t, m, logs, rnd, ts, custom)
        for s, vals in m.items():
            for k, v in vals.items():
                rows.append((ts, s, k, float(v)))
        ts += step
    db.add_metrics(rows)
    for lts, svc, level, msg, extra in logs:
        db.add_log(svc, level, msg, {"ts": lts, "svc": svc, "level": level, "msg": msg, **extra}, ts=lts)


def write_tick(db, ts: float, fault: str | None, target: str | None, t: float, rnd: random.Random,
               custom: dict | None = None) -> None:
    """Write one scrape (used by the engine integration test)."""
    m = {s: normal(s, rnd) for s in TOPOLOGY.nodes}
    logs: list = []
    if fault:
        apply_fault(fault, target, t, m, logs, rnd, ts, custom)
    db.add_metrics([(ts, s, k, float(v)) for s, vals in m.items() for k, v in vals.items()])
    for lts, svc, level, msg, extra in logs:
        db.add_log(svc, level, msg, {"msg": msg, **extra}, ts=lts)


def dump(obj) -> str:
    return json.dumps(obj, indent=1, default=str)
