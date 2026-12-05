"""Collector: every 2 s scrape /health + /metrics of each demo service, tail JSON logs,
and write derived metrics / logs / events into the store.

Derived metric names written to metrics(ts, svc, name, value):
  up (1/0), health (1 ok, 0.5 degraded, 0 down), rps, error_rate (0..1), latency_p50_ms,
  latency_p95_ms, cpu, rss_mb, replicas, inflight, and for dbproxy pool_in_use, pool_size, pool_util.
Events: kind="health" ("ok->down"), kind="deploy" ("1.4.2->1.4.3").

Run: python -m sentinel.collector
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from services.common import SERVICES, VAR, url_of
from sentinel.store import Store

INTERVAL_S = float(os.environ.get("SENTINEL_COLLECT_INTERVAL", "2.0"))
RETENTION_S = float(os.environ.get("SENTINEL_RETENTION_S", str(6 * 3600)))
HEALTH_SCORE = {"ok": 1.0, "degraded": 0.5, "down": 0.0}

_LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{(.*)\})?\s+(\S+)')
_LBL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_prometheus(text: str) -> list[tuple[str, dict[str, str], float]]:
    out = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        try:
            v = float(m.group(4))
        except ValueError:
            continue
        labels = dict(_LBL.findall(m.group(3) or ""))
        out.append((m.group(1), labels, v))
    return out


def quantile_from_buckets(buckets: list[tuple[float, float]], q: float) -> float | None:
    """buckets: sorted [(le, cumulative_count)], le may be inf. Returns seconds."""
    if not buckets:
        return None
    total = buckets[-1][1]
    if total <= 0:
        return None
    rank = q * total
    prev_le, prev_c = 0.0, 0.0
    for le, c in buckets:
        if c >= rank:
            if le == float("inf"):
                return prev_le if prev_le > 0 else None
            if c == prev_c:
                return le
            return prev_le + (le - prev_le) * (rank - prev_c) / (c - prev_c)
        prev_le, prev_c = le, c
    return prev_le


class SvcState:
    def __init__(self) -> None:
        self.prev_total: float | None = None
        self.prev_err: float = 0.0
        self.prev_buckets: dict[float, float] = {}
        self.prev_ts: float | None = None
        self.prev_uptime: float = 0.0
        self.version: str | None = None
        self.status: str | None = None


def derive(svc: str, st: SvcState, samples: list[tuple[str, dict[str, str], float]], now: float) -> dict[str, float]:
    """Turn a Prometheus scrape into derived values, using deltas vs the previous scrape."""
    out: dict[str, float] = {}
    total = err = 0.0
    buckets: dict[float, float] = {}
    uptime = 0.0
    for name, lbl, v in samples:
        if name == "http_requests_total":
            total += v
            if lbl.get("code", "").startswith("5"):
                err += v
        elif name == "http_request_duration_seconds_bucket":
            le = float("inf") if lbl.get("le") == "+Inf" else float(lbl.get("le", "inf"))
            buckets[le] = buckets.get(le, 0.0) + v
        elif name == "process_cpu_percent":
            out["cpu"] = round(v, 2)
        elif name == "process_rss_bytes":
            out["rss_mb"] = round(v / 1e6, 2)
        elif name == "service_replicas":
            out["replicas"] = v
        elif name == "inflight_requests":
            out["inflight"] = v
        elif name == "pool_in_use":
            out["pool_in_use"] = v
        elif name == "pool_size":
            out["pool_size"] = v
        elif name == "process_uptime_seconds":
            uptime = v
    if "pool_size" in out and out["pool_size"] > 0:
        out["pool_util"] = round(out.get("pool_in_use", 0) / out["pool_size"], 4)
    reset = st.prev_total is None or total < (st.prev_total or 0) or uptime < st.prev_uptime
    if st.prev_ts is not None and not reset:
        dt = max(1e-3, now - st.prev_ts)
        d_total = total - (st.prev_total or 0)
        d_err = err - st.prev_err
        out["rps"] = round(d_total / dt, 3)
        if d_total > 0:
            out["error_rate"] = round(max(0.0, d_err) / d_total, 4)
            db = sorted((le, c - st.prev_buckets.get(le, 0.0)) for le, c in buckets.items())
            p95 = quantile_from_buckets(db, 0.95)
            p50 = quantile_from_buckets(db, 0.50)
            if p95 is not None:
                out["latency_p95_ms"] = round(p95 * 1000, 1)
            if p50 is not None:
                out["latency_p50_ms"] = round(p50 * 1000, 1)
        else:
            out["error_rate"] = 0.0
    st.prev_total, st.prev_err, st.prev_buckets, st.prev_ts, st.prev_uptime = total, err, buckets, now, uptime
    return out


class LogTailer:
    def __init__(self, logdir: Path, from_end: bool = True):
        self.dir = logdir
        self.offsets: dict[str, int] = {}
        self.from_end = from_end

    def poll(self, max_lines: int = 5000) -> list[tuple[float, str, str, str, str]]:
        rows: list[tuple[float, str, str, str, str]] = []
        if not self.dir.exists():
            return rows
        for p in sorted(self.dir.glob("*.log")):
            svc = p.stem
            try:
                size = p.stat().st_size
            except FileNotFoundError:
                continue
            off = self.offsets.get(svc)
            if off is None:
                off = size if self.from_end else 0
            if size < off:  # truncated / rotated
                off = 0
            if size == off:
                self.offsets[svc] = off
                continue
            with open(p, "rb") as f:
                f.seek(off)
                chunk = f.read(4 * 1024 * 1024)
            last_nl = chunk.rfind(b"\n")
            if last_nl < 0:
                self.offsets[svc] = off
                continue
            self.offsets[svc] = off + last_nl + 1
            for raw in chunk[: last_nl + 1].splitlines()[-max_lines:]:
                try:
                    rec = json.loads(raw)
                except Exception:
                    continue
                rows.append((float(rec.get("ts", time.time())), str(rec.get("svc", svc)), str(rec.get("level", "INFO")),
                             str(rec.get("msg", ""))[:2000], raw.decode("utf-8", "replace")[:8000]))
        return rows


class Collector:
    def __init__(self, store: Store | None = None, services: dict[str, int] | None = None,
                 logdir: Path | None = None, from_end: bool = True):
        self.store = store or Store()
        self.services = list((services or SERVICES).keys())
        self.state = {s: SvcState() for s in self.services}
        self.tailer = LogTailer(logdir or VAR / "logs", from_end=from_end)
        self._last_prune = 0.0

    async def scrape(self, client: httpx.AsyncClient, svc: str) -> tuple[dict[str, Any] | None, str | None]:
        base = url_of(svc)
        try:
            h, m = await asyncio.gather(client.get(base + "/health", timeout=1.5),
                                        client.get(base + "/metrics", timeout=1.5))
            return h.json(), m.text
        except Exception:
            return None, None

    async def tick(self, client: httpx.AsyncClient) -> None:
        now = time.time()
        results = await asyncio.gather(*(self.scrape(client, s) for s in self.services))
        rows: list[tuple[float, str, str, float]] = []
        for svc, (health, text) in zip(self.services, results):
            st = self.state[svc]
            if health is None:
                status = "down"
                rows += [(now, svc, "up", 0.0), (now, svc, "health", 0.0)]
                st.prev_ts = None  # force counter reset on return
                st.prev_total = None
            else:
                status = str(health.get("status", "ok"))
                rows += [(now, svc, "up", 1.0), (now, svc, "health", HEALTH_SCORE.get(status, 0.5))]
                for k, v in derive(svc, st, parse_prometheus(text or ""), now).items():
                    rows.append((now, svc, k, float(v)))
                ver = str(health.get("version"))
                if st.version is not None and ver != st.version:
                    self.store.add_event(svc, "deploy", f"{st.version}->{ver}", ts=now)
                st.version = ver
            if st.status is not None and status != st.status:
                self.store.add_event(svc, "health", f"{st.status}->{status}", ts=now)
            st.status = status
        self.store.add_metrics(rows)
        logs = self.tailer.poll()
        if logs:
            self.store.add_logs(logs)
        if now - self._last_prune > 300:
            self._last_prune = now
            self.store.prune(RETENTION_S)

    async def run(self, iterations: int | None = None) -> None:
        async with httpx.AsyncClient() as client:
            i = 0
            while iterations is None or i < iterations:
                t0 = time.time()
                try:
                    await self.tick(client)
                except Exception as e:  # keep collecting no matter what
                    print(f"collector tick error: {e}", flush=True)
                i += 1
                await asyncio.sleep(max(0.05, INTERVAL_S - (time.time() - t0)))


def run_forever() -> None:
    asyncio.run(Collector().run())


if __name__ == "__main__":
    run_forever()
