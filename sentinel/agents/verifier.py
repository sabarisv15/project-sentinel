"""Verifier agent: after an action, watch fresh telemetry until N consecutive healthy samples (success) or the
verification window expires (failure -> Remediator tries the next runbook)."""
from __future__ import annotations

import time

from ..detect import linear_fit

# memory_leak verification: RSS growth must have flattened over enough post-action samples
LEAK_MIN_SAMPLES = 5
LEAK_MIN_SPAN_S = 16.0
LEAK_MAX_SLOPE = 0.3  # MB/s


class Verifier:
    name = "verifier"

    def __init__(self, db, detector=None):
        self.db = db
        self.detector = detector

    def _baseline(self, svc: str, metric: str) -> float | None:
        if self.detector is None:
            return None
        return self.detector.expected(svc, metric)

    def check(self, services: list[str], root_svc: str | None = None, fault: str | None = None,
              since: float | None = None) -> dict:
        """One read-only health evaluation over telemetry newer than ``since``."""
        now = time.time()
        since = since if since is not None else now - 6
        checks: list[dict] = []
        newest = 0.0
        svcs = list(dict.fromkeys(([root_svc] if root_svc else []) + list(services)))
        for svc in svcs:
            rows = self.db.q("SELECT name, value, ts FROM metrics WHERE svc=? AND ts>=? ORDER BY ts", (svc, since))
            latest: dict[str, tuple[float, float]] = {}
            for r in rows:
                latest[r["name"]] = (r["value"], r["ts"])
                newest = max(newest, r["ts"])
            if not latest:
                checks.append({"svc": svc, "name": "fresh_data", "value": None, "ok": False,
                               "threshold": f"metrics since {since:.0f}"})
                continue

            def add(name, ok_fn, thr):
                if name in latest:
                    v = latest[name][0]
                    checks.append({"svc": svc, "name": name, "value": round(v, 4), "ok": bool(ok_fn(v)),
                                   "threshold": thr})

            add("up", lambda v: v >= 1, ">=1")
            add("error_rate", lambda v: v <= 0.05, "<=0.05")
            base = self._baseline(svc, "latency_p95_ms")
            lat_thr = max(400.0, 2.0 * base) if base else 400.0
            add("latency_p95_ms", lambda v: v <= lat_thr, f"<={lat_thr:.0f}")
            if svc == root_svc:
                if fault == "cpu_spike":
                    add("cpu", lambda v: v < 70, "<70")
                if fault == "db_pool_exhaustion" or "pool_util" in latest:
                    add("pool_util", lambda v: v < 0.9, "<0.9")
                if fault == "memory_leak":
                    # a leak is only fixed when growth stops: thresholds alone pass right after a partial cleanup
                    # (e.g. a cache clear) while RSS keeps climbing. Require a flat slope over enough fresh samples.
                    pts = [(r["ts"], r["value"]) for r in rows if r["name"] == "rss_mb"][-15:]
                    span = pts[-1][0] - pts[0][0] if pts else 0.0
                    if len(pts) >= LEAK_MIN_SAMPLES and span >= LEAK_MIN_SPAN_S:
                        slope = linear_fit(pts)[0]
                        checks.append({"svc": svc, "name": "rss_slope_mb_s", "value": round(slope, 3),
                                       "ok": slope < LEAK_MAX_SLOPE, "threshold": f"<{LEAK_MAX_SLOPE}"})
                    else:
                        checks.append({"svc": svc, "name": "rss_slope_mb_s", "value": None, "ok": False,
                                       "threshold": f"need >={LEAK_MIN_SAMPLES} rss samples over "
                                                    f">={LEAK_MIN_SPAN_S:.0f}s (have {len(pts)} over {span:.0f}s)"})
        ok = bool(checks) and all(c["ok"] for c in checks)
        bad = [f"{c['svc']}.{c['name']}={c['value']} (want {c['threshold']})" for c in checks if not c["ok"]]
        detail = "all checks healthy" if ok else ("unhealthy: " + ", ".join(bad[:6]))
        return {"ok": ok, "detail": detail, "checks": checks, "ts": now, "newest_sample_ts": newest}
