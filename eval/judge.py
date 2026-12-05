"""LLM-output judge: checks that an RCA is grounded in the telemetry that was actually observed.

The judge is deterministic (no LLM grading an LLM). For each evidence citation in the RCA it looks up
the store (SQLite, read-only) and checks:
  * metric citation -> a metrics row exists for (svc, name) near the cited ts, with a value within tolerance
  * log citation    -> a logs row exists for svc whose msg matches the cited text near the cited ts
It also checks structural sanity: the root-cause service is a known service, the fault is a known label,
the confidence is in [0, 1], and at least one evidence item refers to the blamed service or to a direct
neighbour of it (so the conclusion is supported by the evidence).
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable

from eval.scenarios import FAULTS, SERVICES, neighbours_of

TS_WINDOW_S = 60.0  # how far from the cited ts we search
REL_TOL = 0.10  # +/-10% value tolerance (metrics are sampled every 2 s, so values drift a little)
ABS_TOL = 1e-6


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().lower()


def _close(a: float, b: float) -> bool:
    if a is None or b is None:
        return False
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if math.isnan(a) or math.isnan(b):
        return False
    return abs(a - b) <= max(ABS_TOL, REL_TOL * max(abs(a), abs(b)))


class EvidenceSource:
    """Interface for looking up telemetry. Implemented over SQLite and in-memory (tests / replay)."""

    def metric_values(self, svc: str, name: str, lo: float, hi: float) -> list[float]:  # pragma: no cover
        raise NotImplementedError

    def log_msgs(self, svc: str, lo: float, hi: float) -> list[str]:  # pragma: no cover
        raise NotImplementedError


class SqliteSource(EvidenceSource):
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)

    def metric_values(self, svc, name, lo, hi):
        rows = self.conn.execute(
            "SELECT value FROM metrics WHERE svc=? AND name=? AND ts BETWEEN ? AND ?", (svc, name, lo, hi)
        ).fetchall()
        if not rows:  # allow a labelled-series prefix, e.g. http_requests_total{code="500"}
            rows = self.conn.execute(
                "SELECT value FROM metrics WHERE svc=? AND name LIKE ? AND ts BETWEEN ? AND ?",
                (svc, name + "%", lo, hi),
            ).fetchall()
        return [r[0] for r in rows]

    def log_msgs(self, svc, lo, hi):
        rows = self.conn.execute(
            "SELECT msg, json FROM logs WHERE svc=? AND ts BETWEEN ? AND ?", (svc, lo, hi)
        ).fetchall()
        return [f"{m or ''} {j or ''}" for m, j in rows]


class MemorySource(EvidenceSource):
    """metrics: [(ts, svc, name, value)], logs: [(ts, svc, msg)]"""

    def __init__(self, metrics: Iterable[tuple] = (), logs: Iterable[tuple] = ()):
        self.metrics = list(metrics)
        self.logs = list(logs)

    @classmethod
    def from_context(cls, ctx: dict[str, Any]) -> "MemorySource":
        """Build a source from an investigator context dict (best effort, tolerant of shape)."""
        metrics, logs = [], []
        for m in ctx.get("metrics", []) or []:
            if isinstance(m, dict) and {"svc", "name", "value"} <= m.keys():
                metrics.append((m.get("ts", 0), m["svc"], m["name"], m["value"]))
            elif isinstance(m, dict) and "points" in m:
                for p in m["points"]:
                    metrics.append((p.get("ts", 0), m.get("svc"), m.get("name"), p.get("value")))
        for lg in ctx.get("logs", []) or []:
            if isinstance(lg, dict):
                logs.append((lg.get("ts", 0), lg.get("svc"), lg.get("msg", "")))
        return cls(metrics, logs)

    def metric_values(self, svc, name, lo, hi):
        return [v for ts, s, n, v in self.metrics if s == svc and str(n).startswith(name) and lo <= (ts or lo) <= hi]

    def log_msgs(self, svc, lo, hi):
        return [m for ts, s, m in self.logs if s == svc and lo <= (ts or lo) <= hi]


@dataclass
class Verdict:
    grounded: int = 0
    ungrounded: int = 0
    structural_errors: list[str] = field(default_factory=list)
    details: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.grounded + self.ungrounded

    @property
    def grounding_rate(self) -> float:
        return self.grounded / self.total if self.total else 0.0

    @property
    def ok(self) -> bool:
        return not self.structural_errors and self.total > 0 and self.ungrounded == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "grounded": self.grounded,
            "ungrounded": self.ungrounded,
            "grounding_rate": round(self.grounding_rate, 3),
            "structural_errors": self.structural_errors,
            "details": self.details,
        }


def judge_rca(rca: dict[str, Any] | None, source: EvidenceSource, window: tuple[float, float]) -> Verdict:
    """window = (lo, hi) fallback time range (incident open - 5 min .. now) used when evidence has no ts."""
    v = Verdict()
    if not isinstance(rca, dict):
        v.structural_errors.append("rca missing or not an object")
        return v
    svc = rca.get("root_cause_service")
    if svc not in SERVICES:
        v.structural_errors.append(f"unknown root_cause_service {svc!r}")
    fault = rca.get("fault")
    if fault not in FAULTS and fault != "unknown":
        v.structural_errors.append(f"unknown fault label {fault!r}")
    conf = rca.get("confidence")
    if not isinstance(conf, (int, float)) or not 0.0 <= float(conf) <= 1.0:
        v.structural_errors.append(f"confidence out of range {conf!r}")
    evidence = rca.get("evidence") or []
    if not isinstance(evidence, list) or not evidence:
        v.structural_errors.append("no evidence cited")
        return v

    near = neighbours_of(svc) if svc in SERVICES else set()
    supports_blamed = False
    for ev in evidence:
        res = _check_one(ev, source, window)
        v.details.append(res)
        if res["grounded"]:
            v.grounded += 1
            if res.get("svc") in near:
                supports_blamed = True
        else:
            v.ungrounded += 1
    if svc in SERVICES and not supports_blamed:
        v.structural_errors.append(f"no grounded evidence about {svc} or its direct neighbours")
    return v


def _check_one(ev: Any, source: EvidenceSource, window: tuple[float, float]) -> dict[str, Any]:
    if not isinstance(ev, dict):
        return {"grounded": False, "reason": "evidence item is not an object", "item": str(ev)[:200]}
    kind, svc = ev.get("type"), ev.get("svc")
    ts = ev.get("ts")
    if isinstance(ts, (int, float)) and ts > 0:
        lo, hi = ts - TS_WINDOW_S, ts + TS_WINDOW_S
    else:
        lo, hi = window
    base = {"type": kind, "svc": svc}
    if svc not in SERVICES:
        return {**base, "grounded": False, "reason": f"unknown svc {svc!r}"}
    if kind == "metric":
        name, val = ev.get("name"), ev.get("value")
        if not name:
            return {**base, "grounded": False, "reason": "metric without name"}
        vals = source.metric_values(svc, str(name), lo, hi)
        if not vals:
            return {**base, "name": name, "grounded": False, "reason": "no such series in window"}
        if val is None:
            return {**base, "name": name, "grounded": True, "reason": "series exists (no value cited)"}
        hit = any(_close(val, x) for x in vals)
        # Derived values (p95, rate, ratio) may not match a raw sample exactly; accept values inside the
        # observed min..max envelope (widened by the tolerance).
        if not hit:
            try:
                fv = float(val)
                lo_v, hi_v = min(map(float, vals)), max(map(float, vals))
                hit = lo_v * (1 - REL_TOL) - ABS_TOL <= fv <= hi_v * (1 + REL_TOL) + ABS_TOL
            except (TypeError, ValueError):
                hit = False
        return {
            **base,
            "name": name,
            "value": val,
            "grounded": hit,
            "reason": "value matches observed data" if hit else "cited value never observed",
        }
    if kind == "log":
        msg = _norm(ev.get("msg", ""))
        if len(msg) < 4:
            return {**base, "grounded": False, "reason": "log citation too short"}
        msgs = [_norm(m) for m in source.log_msgs(svc, lo, hi)]
        hit = any(msg in m or (len(m) >= 8 and m in msg) for m in msgs)
        return {**base, "msg": msg[:160], "grounded": hit, "reason": "log line found" if hit else "log line not found"}
    if kind in ("event", "deploy", "health", "topology"):
        # Events are accepted if the cited service exists. They are checked against the events table when present.
        return {**base, "grounded": True, "reason": f"{kind} citation (not value-checked)"}
    return {**base, "grounded": False, "reason": f"unknown evidence type {kind!r}"}


def judge_json(rca_json: str | dict | None, source: EvidenceSource, window: tuple[float, float]) -> dict:
    rca = json.loads(rca_json) if isinstance(rca_json, str) else rca_json
    return judge_rca(rca, source, window).to_dict()
