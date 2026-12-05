"""Shared runtime for the Sentinel demo microservices.

Each demo service is a small FastAPI app that:
  * logs JSON lines to var/logs/<svc>.log
  * exposes Prometheus text metrics on /metrics and a /health endpoint
  * reads its deploy config (version / replicas / flags) from var/deploy/<svc>.json
  * accepts fault injection on /_chaos (driven by services/chaos.py)

Faults produce *real* symptoms where possible: a busy thread for cpu_spike, real
allocations for memory_leak, real sleeps for latency, real held pool slots for
db_pool_exhaustion, and real exceptions (with stack traces) for errors.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import random
import resource
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

REPO = Path(__file__).resolve().parent.parent
VAR = Path(os.environ.get("SENTINEL_VAR", REPO / "var"))
HOST = os.environ.get("SENTINEL_SVC_HOST", "127.0.0.1")

SERVICES: dict[str, int] = {
    "gateway": 8101,
    "orders": 8102,
    "payments": 8103,
    "inventory": 8104,
    "dbproxy": 8105,
}
DEPS: dict[str, list[str]] = {
    "gateway": ["orders"],
    "orders": ["payments", "inventory"],
    "payments": ["dbproxy"],
    "inventory": [],
    "dbproxy": [],
}
DEFAULT_VERSIONS = {
    "gateway": ("2.3.1", "2.3.0"),
    "orders": ("1.4.2", "1.4.1"),
    "payments": ("3.0.7", "3.0.6"),
    "inventory": ("1.9.0", "1.8.4"),
    "dbproxy": ("0.12.3", "0.12.2"),
}
# local work time (ms) and concurrency slots per replica: models capacity so
# traffic spikes saturate (orders is the deliberate bottleneck) and scale helps.
WORK_MS = {"gateway": 4, "orders": 35, "payments": 12, "inventory": 6, "dbproxy": 8}
SLOTS_PER_REPLICA = {"gateway": 64, "orders": 2, "payments": 16, "inventory": 16, "dbproxy": 64}

CUSTOM_FAULT = "custom"


def validate_custom(spec: Any) -> tuple[dict[str, Any] | None, str]:
    """Bounded custom fault spec: {log_line, error_rate, latency_ms, rss_growth_mb_s, level}."""
    if not isinstance(spec, dict):
        return None, "custom must be an object"
    out: dict[str, Any] = {}
    try:
        out["log_line"] = str(spec.get("log_line") or "")[:300]
        out["level"] = str(spec.get("level") or ("ERROR" if float(spec.get("error_rate") or 0) > 0 else "WARN")).upper()
        out["error_rate"] = float(spec.get("error_rate") or 0)
        out["latency_ms"] = float(spec.get("latency_ms") or 0)
        out["rss_growth_mb_s"] = float(spec.get("rss_growth_mb_s") or 0)
    except (TypeError, ValueError):
        return None, "custom fields must be numbers"
    if out["level"] not in ("INFO", "WARN", "ERROR", "FATAL"):
        return None, "level must be INFO|WARN|ERROR|FATAL"
    if not 0 <= out["error_rate"] <= 1:
        return None, "error_rate must be within 0..1"
    if not 0 <= out["latency_ms"] <= 10000:
        return None, "latency_ms must be within 0..10000"
    if not 0 <= out["rss_growth_mb_s"] <= 20:
        return None, "rss_growth_mb_s must be within 0..20"
    if not (out["log_line"] or out["error_rate"] or out["latency_ms"] or out["rss_growth_mb_s"]):
        return None, "custom fault needs at least one of log_line, error_rate, latency_ms, rss_growth_mb_s"
    return out, ""


FAULTS = (
    "cpu_spike",
    "memory_leak",
    "latency",
    "error_burst",
    "crash",
    "bad_deploy",
    "db_pool_exhaustion",
    "dependency_timeout",
)
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
UPSTREAM_TIMEOUT_S = float(os.environ.get("SENTINEL_UPSTREAM_TIMEOUT", "2.0"))


def port_of(svc: str) -> int:
    return int(os.environ.get(f"SENTINEL_PORT_{svc.upper()}", SERVICES[svc]))


def url_of(svc: str) -> str:
    return f"http://{HOST}:{port_of(svc)}"


def deploy_path(svc: str) -> Path:
    return VAR / "deploy" / f"{svc}.json"


def read_deploy(svc: str) -> dict[str, Any]:
    p = deploy_path(svc)
    try:
        return json.loads(p.read_text())
    except Exception:
        cur, prev = DEFAULT_VERSIONS.get(svc, ("1.0.0", "0.9.0"))
        cfg = {"version": cur, "previous": prev, "replicas": 1, "flags": {}}
        write_deploy(svc, cfg)
        return cfg


def write_deploy(svc: str, cfg: dict[str, Any]) -> None:
    p = deploy_path(svc)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, p)


def rss_bytes() -> int:
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except Exception:  # non-linux fallback (peak, not current)
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r if r > 10**8 else r * 1024


class JsonLogger:
    def __init__(self, svc: str):
        self.svc = svc
        d = VAR / "logs"
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / f"{svc}.log"
        self._lock = threading.Lock()
        self._f = open(self.path, "a", buffering=1)

    def log(self, level: str, msg: str, **fields: Any) -> None:
        rec = {"ts": round(time.time(), 3), "svc": self.svc, "level": level, "msg": msg}
        rec.update({k: v for k, v in fields.items() if v is not None})
        line = json.dumps(rec, default=str)
        with self._lock:
            try:
                if self._f.tell() > 200 * 1024 * 1024:  # crude rotation guard
                    self._f.close()
                    os.replace(self.path, self.path.with_suffix(".log.1"))
                    self._f = open(self.path, "a", buffering=1)
                self._f.write(line + "\n")
            except Exception:
                pass


class Limiter:
    """FIFO concurrency limiter whose capacity can change at runtime."""

    def __init__(self, capacity: int):
        self.capacity = max(1, capacity)
        self.in_use = 0
        self._waiters: collections.deque[asyncio.Future] = collections.deque()

    def set_capacity(self, c: int) -> None:
        self.capacity = max(1, c)
        self._wake()

    def _wake(self) -> None:
        while self._waiters and self.in_use < self.capacity:
            fut = self._waiters.popleft()
            if not fut.done():
                self.in_use += 1
                fut.set_result(True)

    async def acquire(self, timeout: float | None = None) -> bool:
        if self.in_use < self.capacity and not self._waiters:
            self.in_use += 1
            return True
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            return bool(await asyncio.wait_for(asyncio.shield(fut), timeout))
        except asyncio.TimeoutError:
            if fut.done() and fut.result():
                self.release()  # granted just as we timed out
            else:
                fut.cancel()
            return False

    def release(self) -> None:
        self.in_use = max(0, self.in_use - 1)
        self._wake()

    def drop_waiters(self) -> int:
        """Fail every queued waiter immediately (clear_queue). Returns how many were dropped."""
        n = 0
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                fut.set_result(False)
                n += 1
        return n


class ServiceError(Exception):
    def __init__(self, code: int, msg: str, **extra: Any):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.extra = extra


class Metrics:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: dict[tuple[str, str], int] = collections.defaultdict(int)
        self.hist: dict[str, list[int]] = {}
        self.hsum: dict[str, float] = collections.defaultdict(float)
        self.hcount: dict[str, int] = collections.defaultdict(int)
        self.upstream_errors: dict[str, int] = collections.defaultdict(int)
        self.recent: collections.deque[tuple[float, bool, float]] = collections.deque(maxlen=5000)

    def observe(self, route: str, code: int, dur_s: float) -> None:
        with self.lock:
            self.requests[(route, str(code))] += 1
            h = self.hist.setdefault(route, [0] * (len(BUCKETS) + 1))
            for i, b in enumerate(BUCKETS):
                if dur_s <= b:
                    h[i] += 1
            h[-1] += 1
            self.hsum[route] += dur_s
            self.hcount[route] += 1
            self.recent.append((time.time(), code >= 500, dur_s))

    def window(self, seconds: float = 30.0) -> tuple[int, float, float]:
        cut = time.time() - seconds
        with self.lock:
            items = [r for r in self.recent if r[0] >= cut]
        if not items:
            return 0, 0.0, 0.0
        errs = sum(1 for r in items if r[1])
        durs = sorted(r[2] for r in items)
        p95 = durs[min(len(durs) - 1, int(0.95 * len(durs)))]
        return len(items), errs / len(items), p95


class ServiceRuntime:
    def __init__(self, name: str):
        self.name = name
        self.log = JsonLogger(name)
        self.metrics = Metrics()
        self.started = time.time()
        self.deploy = read_deploy(name)
        self._deploy_mtime = 0.0
        self.faults: dict[str, dict[str, Any]] = {}
        self.cache: dict[str, Any] = {}
        self.leak: list[bytes] = []
        self.limiter = Limiter(self.capacity())
        self.cpu_percent = 0.0
        self._cpu_stop = threading.Event()
        self._spin_stop: threading.Event | None = None
        self.client: httpx.AsyncClient | None = None
        self.extra_gauges: dict[str, float] = {}
        self.pool: Limiter | None = None
        self.leaked_conns = 0
        self.leak_cap = 0
        self._rl_tokens = 0.0
        self._rl_ts = time.time()
        self.shed = 0
        threading.Thread(target=self._cpu_sampler, daemon=True).start()

    # ---------- config ----------
    @property
    def version(self) -> str:
        return str(self.deploy.get("version", "0.0.0"))

    @property
    def replicas(self) -> int:
        return int(self.deploy.get("replicas", 1) or 1)

    def capacity(self) -> int:
        return SLOTS_PER_REPLICA.get(self.name, 16) * self.replicas

    def reload_deploy(self, force: bool = False) -> None:
        p = deploy_path(self.name)
        try:
            m = p.stat().st_mtime
        except FileNotFoundError:
            return
        if force or m != self._deploy_mtime:
            self._deploy_mtime = m
            old_rep = self.replicas
            self.deploy = read_deploy(self.name)
            self.limiter.set_capacity(self.capacity())
            if self.pool is not None:
                self.pool.set_capacity(int(self.config("pool_size", self.pool_default)))
            if self.replicas != old_rep:
                self.log.log("INFO", f"scaled to {self.replicas} replicas", replicas=self.replicas, version=self.version)

    # ---------- control plane (written by sentinel executors into var/deploy/<svc>.json) ----------
    pool_default = 8

    @property
    def control(self) -> dict[str, Any]:
        return dict(self.deploy.get("control") or {})

    def config(self, key: str, default: Any = None) -> Any:
        return (self.control.get("config") or {}).get(key, default)

    def flag(self, name: str, default: Any = None) -> Any:
        return (self.deploy.get("flags") or {}).get(name, default)

    def circuit_open(self, dep: str) -> bool:
        return bool((self.control.get("circuits") or {}).get(dep))

    def upstream_timeout(self) -> float:
        return float(self.config("upstream_timeout_s", UPSTREAM_TIMEOUT_S))

    def admit(self) -> bool:
        """Token-bucket rate limit (shed_load). Returns False if the request must be shed."""
        rps = self.control.get("rate_limit_rps")
        if not rps:
            return True
        now = time.time()
        self._rl_tokens = min(float(rps), self._rl_tokens + (now - self._rl_ts) * float(rps))
        self._rl_ts = now
        if self._rl_tokens >= 1.0:
            self._rl_tokens -= 1.0
            return True
        self.shed += 1
        return False

    def bug_hits(self) -> bool:
        """A bad release hits requests unless its feature flag is off; with a canary split only
        canary_weight% of requests reach the new release."""
        if not self.bug or self.flag("new_pricing", True) is False:
            return False
        w = self.control.get("canary_weight")
        if w is not None and random.uniform(0, 100) >= float(w):
            return False
        return True

    def control_state(self) -> dict[str, Any]:
        out = {"svc": self.name, "version": self.version, "replicas": self.replicas, "control": self.control,
               "flags": dict(self.deploy.get("flags") or {}), "upstream_timeout_s": self.upstream_timeout(),
               "queue_depth": len(self.limiter._waiters), "shed_total": self.shed, "cache_entries": len(self.cache)}
        if self.pool is not None:
            out.update(pool_size=self.pool.capacity, pool_in_use=self.pool.in_use, pool_waiters=len(self.pool._waiters),
                       leaked_conns=self.leaked_conns)
        return out

    def is_isolated(self, svc: str) -> bool:
        """Callers treat a dependency as unavailable (and use their fallback) when it is isolated,
        draining, or when this caller's circuit breaker to it is open."""
        if self.circuit_open(svc):
            return True
        try:
            d = read_deploy(svc)
            return bool(d.get("flags", {}).get("isolated")) or bool((d.get("control") or {}).get("draining"))
        except Exception:
            return False

    @property
    def bug(self) -> str | None:
        return (self.deploy.get("flags") or {}).get("bug")

    # ---------- faults ----------
    def active(self, fault: str) -> bool:
        f = self.faults.get(fault)
        if not f:
            return False
        if f["expires_ts"] and time.time() > f["expires_ts"]:
            self.clear_fault(fault, reason="expired")
            return False
        return True

    def start_fault(self, fault: str, duration_s: float | None, custom: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.time()
        dur = float(duration_s) if duration_s else 300.0
        self.faults[fault] = {"fault": fault, "started_ts": now, "expires_ts": now + dur}
        if fault == CUSTOM_FAULT:
            self.faults[fault]["custom"] = dict(custom or {})
            self._custom_log_ts = 0.0
        if fault == "db_pool_exhaustion" and self.pool is not None:
            self.leak_cap = self.pool.capacity  # a fixed set of stuck transactions
        if fault == "cpu_spike" and self._spin_stop is None:
            self._spin_stop = threading.Event()
            threading.Thread(target=self._spin, args=(self._spin_stop,), daemon=True).start()
        if fault == "crash":
            self.log.log("FATAL", "unrecoverable error: segmentation fault in worker; process exiting",
                         exc="Fatal Python error: Segmentation fault\n  File \"services/common.py\", line 1, in worker_loop",
                         version=self.version)
            threading.Timer(0.2, lambda: os._exit(137)).start()
        return self.faults[fault]

    def clear_fault(self, fault: str | None = None, reason: str = "cleared") -> None:
        names = [fault] if fault else list(self.faults)
        for n in names:
            if self.faults.pop(n, None) is None:
                continue
            if n == "cpu_spike" and self._spin_stop is not None:
                self._spin_stop.set()
                self._spin_stop = None
            if n == "memory_leak":
                # stop the growth and hand the leaked buffers back, so the service state matches the cleared
                # chaos entry (RSS falls back as the allocator returns the pages)
                self.leak.clear()
            if n == CUSTOM_FAULT:
                self.custom_leak = []
            if n == "db_pool_exhaustion" and self.pool is not None:
                while self.leaked_conns > 0:
                    self.leaked_conns -= 1
                    self.pool.release()

    def _spin(self, stop: threading.Event) -> None:
        x = 0
        while not stop.is_set():
            for i in range(20000):
                x += i * i
            if not self.faults.get("cpu_spike"):
                break

    def _cpu_sampler(self) -> None:
        last_t, last_c = time.time(), time.process_time()
        while not self._cpu_stop.wait(1.0):
            t, c = time.time(), time.process_time()
            self.cpu_percent = max(0.0, 100.0 * (c - last_c) / max(1e-6, t - last_t))
            last_t, last_c = t, c

    async def background(self) -> None:
        """Periodic loop: config reload, fault expiry, memory leak growth, pool leaks."""
        while True:
            try:
                self.reload_deploy()
                for f in list(self.faults):
                    self.active(f)
                if self.active("cpu_spike") and self._spin_stop is None:
                    self._spin_stop = threading.Event()
                    threading.Thread(target=self._spin, args=(self._spin_stop,), daemon=True).start()
                if self.active("memory_leak") and len(self.leak) < 400:
                    self.leak.append(b"\x01" * (3 * 1024 * 1024 // 2))  # ~1.5MB / 0.5s
                    if len(self.leak) % 20 == 0:
                        self.log.log("WARN", "heap usage growing; session cache not evicted",
                                     rss_mb=round(rss_bytes() / 1e6, 1), objects=len(self.leak) * 1000)
                if self.active(CUSTOM_FAULT):
                    spec = self.faults[CUSTOM_FAULT].get("custom") or {}
                    grow = float(spec.get("rss_growth_mb_s") or 0)
                    held = getattr(self, "custom_leak", None)
                    if held is None:
                        held = self.custom_leak = []
                    if grow > 0 and sum(len(b) for b in held) < 300 * 1024 * 1024:  # cap ~300MB
                        held.append(b"\x01" * max(1, int(grow * 0.5 * 1024 * 1024)))
                    if spec.get("log_line") and time.time() - getattr(self, "_custom_log_ts", 0) >= 2.0:
                        self._custom_log_ts = time.time()
                        self.log.log(spec.get("level", "WARN"), spec["log_line"], fault_source="custom")
                if self.active("db_pool_exhaustion") and self.pool is not None:
                    cap = self.leak_cap or self.pool.capacity
                    if self.leaked_conns < cap and self.pool.in_use < self.pool.capacity:
                        if await self.pool.acquire(timeout=0.01):
                            self.leaked_conns += 1
                            if self.leaked_conns % 2 == 0 or self.leaked_conns == cap:
                                self.log.log("WARN", "connection not returned to pool (long-running transaction)",
                                             pool_in_use=self.pool.in_use, pool_size=self.pool.capacity,
                                             txn_id=uuid.uuid4().hex[:8])
            except Exception as e:  # never let the loop die
                self.log.log("ERROR", f"background loop error: {e}")
            await asyncio.sleep(0.5)

    # ---------- outbound calls ----------
    async def call(self, dep: str, method: str, path: str, trace_id: str, json_body: Any = None) -> dict[str, Any]:
        tmo = self.upstream_timeout()
        if self.circuit_open(dep):
            raise ServiceError(503, f"circuit open to {dep}; failing fast", dep=dep, circuit="open")
        if self.active("dependency_timeout"):
            await asyncio.sleep(tmo)
            self.metrics.upstream_errors[dep] += 1
            raise ServiceError(504, f"timeout calling {dep}", dep=dep, error="ReadTimeout",
                               timeout_s=tmo, upstream_path=path)
        assert self.client is not None
        try:
            r = await self.client.request(method, url_of(dep) + path, json=json_body,
                                          headers={"x-trace-id": trace_id}, timeout=tmo)
        except httpx.TimeoutException as e:
            self.metrics.upstream_errors[dep] += 1
            raise ServiceError(504, f"timeout calling {dep}", dep=dep, error=type(e).__name__,
                               timeout_s=tmo, upstream_path=path)
        except httpx.TransportError as e:
            self.metrics.upstream_errors[dep] += 1
            raise ServiceError(503, f"connection refused calling {dep}", dep=dep, error=type(e).__name__,
                               upstream_path=path)
        if r.status_code >= 500:
            self.metrics.upstream_errors[dep] += 1
            try:
                why = str(r.json().get("error", ""))[:200]
            except Exception:
                why = ""
            raise ServiceError(502, f"upstream error from {dep}: HTTP {r.status_code}" + (f" ({why})" if why else ""),
                               dep=dep, upstream_code=r.status_code, upstream_path=path, upstream_error=why or None)
        try:
            return r.json()
        except Exception:
            return {}

    # ---------- metrics text ----------
    def prometheus(self) -> str:
        m = self.metrics
        out: list[str] = []
        lbl = f'svc="{self.name}",version="{self.version}"'
        out.append("# HELP http_requests_total Total HTTP requests")
        out.append("# TYPE http_requests_total counter")
        with m.lock:
            for (route, code), v in sorted(m.requests.items()):
                out.append(f'http_requests_total{{{lbl},route="{route}",code="{code}"}} {v}')
            out.append("# HELP http_request_duration_seconds Request latency")
            out.append("# TYPE http_request_duration_seconds histogram")
            for route, h in sorted(m.hist.items()):
                for i, b in enumerate(BUCKETS):
                    out.append(f'http_request_duration_seconds_bucket{{{lbl},route="{route}",le="{b}"}} {h[i]}')
                out.append(f'http_request_duration_seconds_bucket{{{lbl},route="{route}",le="+Inf"}} {h[-1]}')
                out.append(f'http_request_duration_seconds_sum{{{lbl},route="{route}"}} {m.hsum[route]:.6f}')
                out.append(f'http_request_duration_seconds_count{{{lbl},route="{route}"}} {m.hcount[route]}')
            out.append("# TYPE upstream_errors_total counter")
            for dep, v in sorted(m.upstream_errors.items()):
                out.append(f'upstream_errors_total{{{lbl},dep="{dep}"}} {v}')
        out.append("# TYPE process_cpu_percent gauge")
        out.append(f"process_cpu_percent{{{lbl}}} {self.cpu_percent:.2f}")
        out.append("# TYPE process_rss_bytes gauge")
        out.append(f"process_rss_bytes{{{lbl}}} {rss_bytes()}")
        out.append("# TYPE process_uptime_seconds gauge")
        out.append(f"process_uptime_seconds{{{lbl}}} {time.time() - self.started:.1f}")
        out.append("# TYPE service_replicas gauge")
        out.append(f"service_replicas{{{lbl}}} {self.replicas}")
        out.append("# TYPE inflight_requests gauge")
        out.append(f"inflight_requests{{{lbl}}} {self.limiter.in_use + len(self.limiter._waiters)}")
        if self.pool is not None:
            out.append("# TYPE pool_in_use gauge")
            out.append(f"pool_in_use{{{lbl}}} {self.pool.in_use}")
            out.append("# TYPE pool_size gauge")
            out.append(f"pool_size{{{lbl}}} {self.pool.capacity}")
            out.append("# TYPE pool_waiters gauge")
            out.append(f"pool_waiters{{{lbl}}} {len(self.pool._waiters)}")
        out.append("# TYPE shed_requests_total counter")
        out.append(f"shed_requests_total{{{lbl}}} {self.shed}")
        out.append("# TYPE queue_depth gauge")
        out.append(f"queue_depth{{{lbl}}} {len(self.limiter._waiters)}")
        for k, v in self.extra_gauges.items():
            out.append(f"{k}{{{lbl}}} {v}")
        return "\n".join(out) + "\n"

    def health(self) -> dict[str, Any]:
        n, err, p95 = self.metrics.window(10)
        status = "ok"
        reasons = []
        if n >= 3 and err > 0.2:
            status, _ = "degraded", reasons.append(f"error_rate={err:.2f}")
        if self.pool is not None and self.pool.in_use >= self.pool.capacity:
            status, _ = "degraded", reasons.append("pool exhausted")
        if self.control.get("draining"):
            reasons.append("draining")
        return {"status": status, "svc": self.name, "version": self.version, "replicas": self.replicas,
                "uptime_s": round(time.time() - self.started, 1), "reasons": reasons}


# Fake application frames used to make bad_deploy / error_burst stack traces look real.
def _apply_pricing_rules(order: dict[str, Any], version: str) -> float:
    discount = order.get("coupon")  # None in new code path -> TypeError
    return float(order.get("amount", 0)) * (1 - discount["pct"])  # type: ignore[index]


def _serialize_response(payload: dict[str, Any]) -> str:
    raise RuntimeError("internal error: worker state corrupted (simulated transient fault)")


def make_app(name: str, register) -> FastAPI:
    """Build a demo service app. `register(app, rt)` adds business routes."""
    rt = ServiceRuntime(name)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        rt.client = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
        task = asyncio.get_running_loop().create_task(rt.background())
        rt.log.log("INFO", f"{name} started", version=rt.version, replicas=rt.replicas, port=port_of(name),
                   pid=os.getpid())
        try:
            yield
        finally:
            rt.log.log("INFO", f"{name} shutting down", version=rt.version)
            task.cancel()
            await rt.client.aclose()

    app = FastAPI(title=f"demo-{name}", lifespan=lifespan)
    app.state.rt = rt

    @app.middleware("http")
    async def _mw(request: Request, call_next):
        path = request.url.path
        if path in ("/health", "/metrics") or path.startswith("/_"):
            return await call_next(request)
        trace_id = request.headers.get("x-trace-id") or uuid.uuid4().hex[:16]
        request.state.trace_id = trace_id
        route = path
        for r in request.app.routes:  # use the templated route for label cardinality
            try:
                match, _ = r.matches(request.scope)
            except Exception:
                continue
            if match.name == "FULL":
                route = getattr(r, "path", path)
                break
        t0 = time.perf_counter()
        code = 200
        resp = None
        fields: dict[str, Any] = {}
        level = "INFO"
        msg = "request completed"
        try:
            if not rt.admit():
                raise ServiceError(429, "load shed: rate limit exceeded", rate_limit_rps=rt.control.get("rate_limit_rps"))
            # capacity / queueing model (local work holds a slot)
            got = await rt.limiter.acquire(timeout=8.0)
            if not got:
                raise ServiceError(503, "request queue timeout: service saturated",
                                   inflight=rt.limiter.in_use, capacity=rt.limiter.capacity)
            try:
                work = WORK_MS.get(name, 5) / 1000.0
                await asyncio.sleep(work * random.uniform(0.6, 1.6))
            finally:
                rt.limiter.release()
            if rt.active("latency"):
                await asyncio.sleep(random.uniform(0.3, 0.9))
            if rt.active(CUSTOM_FAULT):
                spec = rt.faults[CUSTOM_FAULT].get("custom") or {}
                if spec.get("latency_ms"):
                    await asyncio.sleep(float(spec["latency_ms"]) / 1000.0 * random.uniform(0.8, 1.2))
                if spec.get("error_rate") and random.random() < float(spec["error_rate"]):
                    raise ServiceError(500, spec.get("log_line") or "custom fault: injected error")
            if len(rt.leak) > 150 and random.random() < 0.3:  # GC pressure once heap is large
                pause = min(1.5, len(rt.leak) / 400)
                await asyncio.sleep(pause)
                rt.log.log("WARN", "long gc pause", gc_pause_ms=int(pause * 1000),
                           rss_mb=round(rss_bytes() / 1e6, 1), trace_id=trace_id)
            if rt.active("error_burst") and random.random() < 0.5:
                _serialize_response({"route": route})
            if rt.bug_hits() and random.random() < 0.6 and request.method == "POST":
                _apply_pricing_rules({"amount": 10}, rt.version)
            resp = await call_next(request)
            code = resp.status_code
        except ServiceError as e:
            code = e.code
            level = "ERROR"
            msg = e.msg
            fields.update(e.extra)
            resp = JSONResponse({"error": e.msg, "trace_id": trace_id}, status_code=code)
        except Exception as e:
            code = 500
            level = "ERROR"
            msg = f"unhandled exception: {type(e).__name__}: {e}"
            fields["exc"] = traceback.format_exc(limit=6)
            fields["error"] = type(e).__name__
            resp = JSONResponse({"error": "internal server error", "trace_id": trace_id}, status_code=500)
        dur = time.perf_counter() - t0
        rt.metrics.observe(route, code, dur)
        latency_ms = round(dur * 1000, 1)
        if level == "INFO" and latency_ms > 500:
            level, msg = "WARN", "slow request"
        if level != "INFO" or random.random() < 0.35:  # sample successful request logs
            rt.log.log(level, msg, trace_id=trace_id, route=route, method=request.method, code=code,
                       latency_ms=latency_ms, version=rt.version, **fields)
        return resp

    @app.get("/health")
    async def health():
        h = rt.health()
        return JSONResponse(h)

    @app.get("/metrics")
    async def metrics():
        return PlainTextResponse(rt.prometheus(), media_type="text/plain; version=0.0.4")

    @app.post("/_chaos")
    async def chaos(body: dict):
        fault = body.get("fault")
        custom = None
        if fault == CUSTOM_FAULT:
            custom, err = validate_custom(body.get("custom"))
            if custom is None:
                return JSONResponse({"ok": False, "detail": err}, status_code=400)
        elif fault not in FAULTS:
            return JSONResponse({"ok": False, "detail": f"unknown fault {fault}"}, status_code=400)
        f = rt.start_fault(fault, body.get("duration_s"), custom)
        return {"ok": True, **f}

    @app.get("/_chaos")
    async def chaos_list():
        return {"faults": [f for k, f in list(rt.faults.items()) if rt.active(k)]}

    @app.delete("/_chaos")
    async def chaos_clear(fault: str | None = None):
        rt.clear_fault(fault)
        return {"ok": True}

    @app.post("/_admin/clear_cache")
    async def clear_cache():
        n = len(rt.cache)
        rt.cache.clear()
        rt.log.log("INFO", "cache cleared", entries=n)
        return {"ok": True, "detail": f"cleared {n} cache entries"}

    @app.get("/_admin/control")
    async def control_get():
        rt.reload_deploy(force=True)
        return rt.control_state()

    @app.post("/_admin/clear_queue")
    async def clear_queue():
        n = rt.limiter.drop_waiters() + (rt.pool.drop_waiters() if rt.pool is not None else 0)
        rt.log.log("WARN", "request queue cleared", dropped=n)
        return {"ok": True, "detail": f"dropped {n} queued requests", "dropped": n}

    @app.post("/_admin/reload")
    async def reload():
        rt.reload_deploy(force=True)
        return {"ok": True, "version": rt.version, "replicas": rt.replicas}

    register(app, rt)
    return app
