"""Anomaly detection: EWMA + robust z-score (median/MAD) + simple seasonality + hard SLO guards,
plus predictive failure detection (linear trend -> time-to-threshold ETA).

Pure, deterministic and dependency-free so it can be unit-tested and replayed offline.
"""
from __future__ import annotations

import itertools
import math
import os
import statistics
import time
from collections import deque
from dataclasses import asdict, dataclass, field

# direction: +1 => high values are bad, -1 => low values are bad
# min_scale: floor for the robust sigma (avoid z explosions on flat baselines)
# min_delta: minimum absolute deviation from baseline to count as anomalous
# hard: absolute threshold that is always anomalous (SLO guard), works without warm-up
METRIC_RULES: dict[str, dict] = {
    # slo: statistical deviations only count once the value also breaches the SLO (load surges within SLO = noise)
    "latency_p95_ms": {"direction": 1, "min_scale": 15.0, "min_delta": 120.0, "hard": 750.0, "unit": "ms",
                       "slo": float(os.environ.get("SENTINEL_LATENCY_SLO_MS", "400"))},
    "error_rate": {"direction": 1, "min_scale": 0.01, "min_delta": 0.04, "hard": 0.15, "unit": ""},
    "cpu": {"direction": 1, "min_scale": 5.0, "min_delta": 30.0, "hard": 85.0, "unit": "%"},
    "rss_mb": {"direction": 1, "min_scale": 4.0, "min_delta": 30.0, "hard": None, "unit": "MB"},
    "pool_util": {"direction": 1, "min_scale": 0.05, "min_delta": 0.3, "hard": 0.95, "unit": ""},
    "up": {"direction": -1, "min_scale": 0.1, "min_delta": 0.5, "hard": 0.5, "unit": ""},
    "health": {"direction": -1, "min_scale": 0.1, "min_delta": 0.4, "hard": 0.25, "unit": ""},
    "log_errors": {"direction": 1, "min_scale": 1.0, "min_delta": 4.0, "hard": 15.0, "unit": "lines"},
}

# predictive targets: metric -> (limit, min_slope_per_s)
PREDICT_RULES: dict[str, tuple[float, float]] = {
    "rss_mb": (float(os.environ.get("SENTINEL_RSS_LIMIT_MB", "512")), 0.4),
    "pool_util": (1.0, 0.004),
    "cpu": (100.0, 0.8),
}

_ids = itertools.count(1)


@dataclass
class Anomaly:
    svc: str
    metric: str
    value: float
    expected: float
    score: float
    kind: str  # threshold | statistical | predictive | recovered
    ts: float = field(default_factory=time.time)
    eta_s: float | None = None
    message: str = ""
    id: int = field(default_factory=lambda: next(_ids))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["value"] = round(self.value, 4)
        d["expected"] = round(self.expected, 4)
        d["score"] = round(self.score, 2)
        if self.eta_s is not None:
            d["eta_s"] = round(self.eta_s, 1)
        return d


class SeriesState:
    def __init__(self, window: int = 180, season_period_s: float = 3600.0, season_buckets: int = 12):
        self.window: deque[float] = deque(maxlen=window)
        self.recent: deque[tuple[float, float]] = deque(maxlen=45)  # for trend fit
        self.ewma: float | None = None
        self.alpha = 0.2
        self.n = 0
        self.streak = 0
        self.clear_streak = 0
        self.active = False
        self.predicted = False
        self.season_period_s = season_period_s
        self.season_buckets = season_buckets
        self.season: dict[int, deque[float]] = {}

    def bucket(self, ts: float) -> int:
        return int((ts % self.season_period_s) / self.season_period_s * self.season_buckets)

    def baseline(self, ts: float) -> tuple[float, float]:
        vals = list(self.window)
        med = statistics.median(vals)
        mad = statistics.median([abs(v - med) for v in vals])
        sb = self.season.get(self.bucket(ts))
        if sb is not None and len(sb) >= 30:
            med = 0.5 * med + 0.5 * statistics.median(sb)
        return med, 1.4826 * mad


def linear_fit(points: list[tuple[float, float]]) -> tuple[float, float, float]:
    """Least squares fit -> (slope, intercept, r2)."""
    n = len(points)
    if n < 3:
        return 0.0, points[-1][1] if points else 0.0, 0.0
    t0 = points[0][0]
    xs = [p[0] - t0 for p in points]
    ys = [p[1] for p in points]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0, my, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * (mx + t0)  # intercept in absolute ts
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (slope * (x + t0) + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    return slope, intercept, r2


def forecast_eta(points: list[tuple[float, float]], limit: float, min_slope: float, min_r2: float = 0.7
                 ) -> float | None:
    """Seconds until the linear trend crosses ``limit`` (None if not trending towards it)."""
    if len(points) < 8:
        return None
    slope, intercept, r2 = linear_fit(points)
    if slope < min_slope or r2 < min_r2:
        return None
    now_ts, cur = points[-1]
    if cur >= limit:
        return 0.0
    return max(0.0, (limit - cur) / slope)


class Detector:
    def __init__(self, warmup: int = 10, sustain: int = 2, z_threshold: float = 4.0, clear_after: int = 3,
                 eta_horizon_s: float = 900.0):
        self.warmup = warmup
        self.sustain = sustain
        self.z = z_threshold
        self.clear_after = clear_after
        self.eta_horizon_s = eta_horizon_s
        self.states: dict[tuple[str, str], SeriesState] = {}

    def state(self, svc: str, metric: str) -> SeriesState:
        return self.states.setdefault((svc, metric), SeriesState())

    def active(self) -> list[tuple[str, str]]:
        return [k for k, s in self.states.items() if s.active]

    def expected(self, svc: str, metric: str) -> float | None:
        s = self.states.get((svc, metric))
        return s.ewma if s else None

    def reset(self, svc: str | None = None) -> None:
        for (sv, _m), s in self.states.items():
            if svc is None or sv == svc:
                s.active, s.streak, s.predicted = False, 0, False

    def update(self, svc: str, metric: str, value: float, ts: float | None = None) -> list[Anomaly]:
        rule = METRIC_RULES.get(metric)
        ts = ts or time.time()
        out: list[Anomaly] = []
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return out
        st = self.state(svc, metric)
        st.recent.append((ts, value))
        out.extend(self._predict(svc, metric, st, ts, value))
        if rule is None:
            return out
        d = rule["direction"]
        hard = rule["hard"]
        hard_hit = hard is not None and ((value >= hard) if d > 0 else (value <= hard))
        stat_hit, z, med = False, 0.0, (st.ewma if st.ewma is not None else value)
        if st.n >= self.warmup:
            med, sigma = st.baseline(ts)
            sigma = max(sigma, rule["min_scale"])
            z = (value - med) / sigma * d
            stat_hit = z >= self.z and (value - med) * d >= rule["min_delta"]
            slo = rule.get("slo")
            if stat_hit and slo is not None and ((value < slo) if d > 0 else (value > slo)):
                stat_hit = False  # within SLO: e.g. a legitimate traffic surge, not an incident
        hit = hard_hit or stat_hit
        if hit:
            st.streak += 1
            st.clear_streak = 0
            immediate = metric in ("up",) and hard_hit
            if not st.active and (st.streak >= self.sustain or immediate):
                st.active = True
                kind = "threshold" if hard_hit else "statistical"
                score = max(z, 5.0 if hard_hit else 0.0)
                out.append(Anomaly(svc, metric, value, med, score, kind, ts,
                                   message=_describe(svc, metric, value, med, kind)))
        else:
            st.streak = 0
            if st.active:
                st.clear_streak += 1
                if st.clear_streak >= self.clear_after:
                    st.active = False
                    out.append(Anomaly(svc, metric, value, med, 0.0, "recovered", ts,
                                       message=f"{svc} {metric} back to normal ({value:.3g})"))
        # learn baseline only from normal data (freeze while anomalous)
        if not hit and not st.active:
            st.window.append(value)
            st.season.setdefault(st.bucket(ts), deque(maxlen=200)).append(value)
            st.n += 1
            st.ewma = value if st.ewma is None else st.alpha * value + (1 - st.alpha) * st.ewma
        return out

    def _predict(self, svc: str, metric: str, st: SeriesState, ts: float, value: float) -> list[Anomaly]:
        pr = PREDICT_RULES.get(metric)
        if not pr:
            return []
        limit, min_slope = pr
        pts = list(st.recent)[-12:]
        eta = forecast_eta(pts, limit, min_slope)
        if eta is not None and eta <= self.eta_horizon_s and not st.predicted:
            st.predicted = True
            return [Anomaly(svc, metric, value, limit, 6.0, "predictive", ts, eta_s=eta,
                            message=f"{svc} {metric} trending to limit {limit:g} in ~{eta:.0f}s "
                                    f"(now {value:.3g})")]
        if eta is None and st.predicted and len(pts) >= 8:
            slope, _, _ = linear_fit(pts)
            if slope <= 0:
                st.predicted = False
        return []

    def predictions(self) -> list[dict]:
        """Current forecasts for every predictable series (for the dashboard)."""
        out = []
        for (svc, metric), st in self.states.items():
            pr = PREDICT_RULES.get(metric)
            if not pr or len(st.recent) < 8:
                continue
            pts = list(st.recent)[-30:]
            slope, _, r2 = linear_fit(pts)
            eta = forecast_eta(pts, pr[0], pr[1])
            out.append({"svc": svc, "metric": metric, "value": round(pts[-1][1], 3), "limit": pr[0],
                        "slope_per_s": round(slope, 4), "r2": round(r2, 3),
                        "eta_s": None if eta is None else round(eta, 1)})
        return out


def _describe(svc: str, metric: str, value: float, expected: float, kind: str) -> str:
    unit = METRIC_RULES.get(metric, {}).get("unit", "")
    if metric == "up":
        return f"{svc} is DOWN (up={value:g})"
    return f"{svc} {metric}={value:.3g}{unit} vs baseline {expected:.3g}{unit} ({kind})"


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(math.ceil(0.95 * len(s)) - 1))]
