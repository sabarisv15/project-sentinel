"""Process supervisor for the local / all-in-one deployment.

Starts the demo services, chaos injector, load generator, collector and the Sentinel
API as child processes and exposes a tiny control API (default :8090) used by
`LocalExecutor`:

  GET  /procs                       -> {name: status}
  GET  /procs/{name}                -> status
  POST /procs/{name}/restart|stop|start

Demo services are NOT auto-restarted when they crash (so Sentinel has to heal them);
set SENTINEL_AUTORESTART=1 to change that. Infra processes (collector, chaos,
loadgen, api) are always restarted.

Run: python -m sentinel.supervisor
Env: PORT / SENTINEL_API_PORT (api port, default 8000), SENTINEL_API_HOST (default 127.0.0.1),
     SENTINEL_SUPERVISOR_PORT (8090), SENTINEL_NO_API=1, SENTINEL_NO_LOADGEN=1,
     SENTINEL_AGENT_BACKEND=arcmate (also run the ArcMate agent backend).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from services.common import REPO, SERVICES, VAR, url_of

PY = sys.executable
SUP_PORT = int(os.environ.get("SENTINEL_SUPERVISOR_PORT", "8090"))
SUP_HOST = os.environ.get("SENTINEL_SUPERVISOR_HOST", "127.0.0.1")


def api_port() -> int:
    return int(os.environ.get("SENTINEL_API_PORT") or os.environ.get("PORT") or 8000)


def default_specs() -> dict[str, dict[str, Any]]:
    specs: dict[str, dict[str, Any]] = {}
    for svc in ["dbproxy", "inventory", "payments", "orders", "gateway"]:
        specs[svc] = {"cmd": [PY, "-m", "services.run", svc], "kind": "service",
                      "health": url_of(svc) + "/health"}
    specs["chaos"] = {"cmd": [PY, "-m", "services.chaos"], "kind": "infra",
                      "health": f"http://127.0.0.1:{os.environ.get('SENTINEL_CHAOS_PORT', '8100')}/chaos"}
    specs["collector"] = {"cmd": [PY, "-m", "sentinel.collector"], "kind": "infra"}
    if os.environ.get("SENTINEL_NO_LOADGEN") != "1":
        specs["loadgen"] = {"cmd": [PY, "-m", "services.loadgen"], "kind": "infra"}
    if (os.environ.get("SENTINEL_AGENT_BACKEND") == "arcmate"
            and (REPO / "sentinel" / "agents" / "arcmate_backend.py").exists()):
        # agent gateway on 127.0.0.1:8010 + supervised `arc-rc1 arcmate serve` on 127.0.0.1:47970
        specs["arcmate"] = {"cmd": [PY, "-m", "sentinel.agents.arcmate_backend", "serve"], "kind": "infra",
                            "health": "http://127.0.0.1:47970/health"}
    if os.environ.get("SENTINEL_NO_API") != "1" and (REPO / "sentinel" / "api.py").exists():
        host = os.environ.get("SENTINEL_API_HOST", "127.0.0.1")
        specs["api"] = {"cmd": [PY, "-m", "uvicorn", "sentinel.api:app", "--host", host, "--port", str(api_port()),
                                "--log-level", "warning", "--no-proxy-headers"], "kind": "infra",
                        "health": f"http://127.0.0.1:{api_port()}/api/overview"}
    return specs


def tee_enabled() -> bool:
    v = os.environ.get("SENTINEL_LOG_STDOUT")
    return v == "1" if v is not None else bool(os.environ.get("K_SERVICE"))


_LOUD = ("error", "warn", "traceback", "exception", "fatal", "panic", "critical")


def _tee(name: str, kind: str | None, stream, out) -> None:
    """Copy a child's output to its var/run/<name>.out file and, prefixed, to our stdout. Demo services are chatty:
    only their warning/error lines go to stdout (everything still lands in the file)."""
    try:
        for raw in iter(stream.readline, b""):
            out.write(raw)
            out.flush()
            line = raw.decode("utf-8", "replace").rstrip()
            if kind == "service" and not any(w in line.lower() for w in _LOUD):
                continue
            print(f"[{name}] {line[:4000]}", flush=True)
    except Exception as e:
        print(f"[supervisor] tee {name} stopped: {e}", flush=True)
    finally:
        try:
            out.close()
        except Exception:
            pass


def http_ok(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


class Proc:
    def __init__(self, name: str, spec: dict[str, Any]):
        self.name = name
        self.spec = spec
        self.p: subprocess.Popen | None = None
        self.started_ts: float | None = None
        self.restarts = 0
        self.wanted = True  # False after explicit stop
        self.last_exit: int | None = None
        self.backoff = 0.5
        self.next_try: float | None = None
        self.lock = threading.RLock()

    @property
    def running(self) -> bool:
        return self.p is not None and self.p.poll() is None

    def start(self) -> None:
        with self.lock:
            if self.running:
                return
            outdir = VAR / "run"
            outdir.mkdir(parents=True, exist_ok=True)
            out = open(outdir / f"{self.name}.out", "ab")
            env = dict(os.environ)
            env.setdefault("PYTHONUNBUFFERED", "1")
            if tee_enabled():
                # containers (Cloud Run sets K_SERVICE): forward child output to our stdout so it reaches the logs
                self.p = subprocess.Popen(self.spec["cmd"], cwd=str(REPO), env=env, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, start_new_session=True)
                threading.Thread(target=_tee, args=(self.name, self.spec.get("kind"), self.p.stdout, out),
                                 name=f"tee-{self.name}", daemon=True).start()
            else:
                self.p = subprocess.Popen(self.spec["cmd"], cwd=str(REPO), env=env, stdout=out,
                                          stderr=subprocess.STDOUT, start_new_session=True)
                out.close()
            self.started_ts = time.time()
            self.wanted = True
            (outdir / f"{self.name}.pid").write_text(str(self.p.pid))

    def stop(self, timeout: float = 5.0) -> None:
        with self.lock:
            self.wanted = False
            if self.p is None:
                return
            if self.p.poll() is None:
                try:
                    os.killpg(self.p.pid, signal.SIGTERM)
                except Exception:
                    self.p.terminate()
                try:
                    self.p.wait(timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(self.p.pid, signal.SIGKILL)
                    except Exception:
                        self.p.kill()
                    self.p.wait(3)
            self.last_exit = self.p.returncode

    def wait_healthy(self, timeout: float = 15.0) -> bool:
        url = self.spec.get("health")
        if not url:
            time.sleep(0.5)
            return self.running
        t0 = time.time()
        while time.time() - t0 < timeout:
            if not self.running:
                return False
            if http_ok(url):
                return True
            time.sleep(0.2)
        return False

    def restart(self) -> bool:
        with self.lock:
            self.stop()
            self.restarts += 1
            self.start()
        return self.wait_healthy()

    def status(self) -> dict[str, Any]:
        state = "running" if self.running else ("stopped" if not self.wanted else "exited")
        rc = self.p.poll() if self.p is not None else None
        return {"name": self.name, "kind": self.spec["kind"], "state": state,
                "pid": self.p.pid if self.p is not None else None,
                "uptime_s": round(time.time() - self.started_ts, 1) if self.running and self.started_ts else 0,
                "restarts": self.restarts, "exit_code": rc if rc is not None else self.last_exit}


class Supervisor:
    def __init__(self, specs: dict[str, dict[str, Any]] | None = None, autorestart_services: bool | None = None,
                 statesync: Any = None):
        self.statesync = statesync
        self._resetting = False
        self.procs = {n: Proc(n, s) for n, s in (specs or default_specs()).items()}
        if autorestart_services is None:
            autorestart_services = os.environ.get("SENTINEL_AUTORESTART") == "1"
        self.autorestart_services = autorestart_services
        self._stop = threading.Event()

    def start_all(self) -> None:
        for p in self.procs.values():
            p.start()
            if p.spec["kind"] == "service":
                p.wait_healthy(10)

    def stop_all(self) -> None:
        for p in reversed(list(self.procs.values())):
            p.stop()

    def stop_fast(self, names: list[str] | None = None, grace_s: float = 2.5) -> None:
        """SIGTERM every (selected) process group at once, SIGKILL whatever is left after grace_s."""
        procs = [p for n, p in self.procs.items() if names is None or n in names]
        for p in procs:
            with p.lock:
                p.wanted = False
                if p.p is not None and p.p.poll() is None:
                    try:
                        os.killpg(p.p.pid, signal.SIGTERM)
                    except Exception:
                        pass
        deadline = time.time() + grace_s
        for p in procs:
            if p.p is None:
                continue
            try:
                p.p.wait(max(0.05, deadline - time.time()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.p.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    p.p.wait(2)
                except Exception:
                    pass
            p.last_exit = p.p.returncode

    def state_reset(self) -> None:
        """Stop everything that touches durable state, wipe it, upload the empty snapshot, start again."""
        infra = [n for n, p in self.procs.items() if p.spec["kind"] == "infra"]
        try:
            self.stop_fast(infra)
            res = self.statesync.reset() if self.statesync else {"ok": False}
            print(f"[supervisor] state reset: {res}", flush=True)
        finally:
            for n in infra:
                self.procs[n].start()
            self._resetting = False

    def watch(self) -> None:
        while not self._stop.wait(1.0):
            for p in self.procs.values():
                with p.lock:
                    if p.wanted and p.p is not None and p.p.poll() is not None:
                        p.last_exit = p.p.returncode
                        if p.spec["kind"] == "infra" or self.autorestart_services:
                            now = time.time()
                            if p.next_try is None:  # exponential backoff for crash loops
                                quick = p.started_ts is not None and now - p.started_ts < 10
                                p.backoff = min(60.0, p.backoff * 2) if quick else 1.0
                                p.next_try = now + p.backoff
                            if now >= p.next_try:
                                p.next_try = None
                                p.restarts += 1
                                p.start()

    def handle(self, method: str, path: str) -> tuple[int, dict[str, Any]]:
        parts = [x for x in path.split("?")[0].split("/") if x]
        if parts and parts[0] == "state":
            ss = self.statesync
            if ss is None:
                return 200 if method == "GET" else 409, {"enabled": False, "ok": False,
                                                         "detail": "persistence is off (set SENTINEL_STATE_BUCKET)"}
            if parts == ["state"] and method == "GET":
                return 200, {**ss.status(), "resetting": self._resetting}
            if parts == ["state", "snapshot"] and method == "POST":
                return 200, ss.snapshot(force=True, reason="manual")
            if parts == ["state", "reset"] and method == "POST":
                if self._resetting:
                    return 409, {"ok": False, "detail": "reset already running"}
                self._resetting = True
                threading.Thread(target=self.state_reset, daemon=True).start()
                return 202, {"ok": True, "detail": "reset started: services restart in a few seconds"}
        if parts == ["procs"] and method == "GET":
            return 200, {n: p.status() for n, p in self.procs.items()}
        if len(parts) >= 2 and parts[0] == "procs":
            p = self.procs.get(parts[1])
            if p is None:
                return 404, {"ok": False, "detail": f"unknown process {parts[1]}"}
            if len(parts) == 2 and method == "GET":
                return 200, p.status()
            if len(parts) == 3 and method == "POST":
                op = parts[2]
                if op == "restart":
                    ok = p.restart()
                    return 200, {"ok": ok, "detail": f"restarted {p.name}" + ("" if ok else " (not healthy yet)"),
                                 "status": p.status()}
                if op == "stop":
                    p.stop()
                    return 200, {"ok": True, "detail": f"stopped {p.name}", "status": p.status()}
                if op == "start":
                    p.start()
                    ok = p.wait_healthy()
                    return 200, {"ok": ok, "detail": f"started {p.name}", "status": p.status()}
        return 404, {"ok": False, "detail": "not found"}

    def serve(self, host: str = SUP_HOST, port: int = SUP_PORT) -> ThreadingHTTPServer:
        sup = self

        class H(BaseHTTPRequestHandler):
            def _do(self, method: str) -> None:
                code, body = sup.handle(method, self.path)
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                self._do("GET")

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                if n:
                    self.rfile.read(n)
                self._do("POST")

            def log_message(self, *a: Any) -> None:
                pass

        srv = ThreadingHTTPServer((host, port), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def run(self) -> None:
        def _sig(*_: Any) -> None:
            self._stop.set()

        signal.signal(signal.SIGTERM, _sig)
        signal.signal(signal.SIGINT, _sig)
        srv = self.serve()
        self.start_all()
        if self.statesync is not None:
            self.statesync.start()
        names = ", ".join(f"{n}" for n in self.procs)
        print(f"[supervisor] running: {names}; control on :{SUP_PORT}; api on :{api_port()}", flush=True)
        try:
            self.watch()
        finally:
            print("[supervisor] shutting down", flush=True)
            if self.statesync is not None:  # Cloud Run: SIGTERM then 10 s -> snapshot first, then stop fast
                self.statesync.final(float(os.environ.get("SENTINEL_STATE_SIGTERM_BUDGET_S", "6")))
                self.stop_fast(grace_s=2.0)
            else:
                self.stop_all()
            srv.shutdown()


def main() -> None:
    for d in ("logs", "deploy", "run", "chaos", "db"):
        (VAR / d).mkdir(parents=True, exist_ok=True)
    from sentinel.statesync import StateSync

    ss = StateSync.from_env()
    if ss is not None:  # restore durable state BEFORE any process starts
        ss.boot()
    Supervisor(statesync=ss).run()


if __name__ == "__main__":
    main()
