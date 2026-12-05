"""Tests for the infra layer: services, chaos, collector, store, executors, supervisor."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import services.common as common
from sentinel import collector as col
from sentinel.executor import CloudRunExecutor, LocalExecutor, get_executor
from sentinel.store import Store


@pytest.fixture()
def var(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "VAR", tmp_path)
    import services.apps as apps
    import services.chaos as chaos

    monkeypatch.setattr(apps, "VAR", tmp_path)
    monkeypatch.setattr(chaos, "VAR", tmp_path)
    monkeypatch.setattr(chaos, "HISTORY", tmp_path / "chaos" / "history.jsonl")
    monkeypatch.setattr(chaos, "LOADGEN_CTL", tmp_path / "loadgen.json")
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "sentinel.db"))
    return tmp_path


# ---------------- services ----------------
def test_inventory_serves_metrics_health_and_logs(var):
    from services.apps import build

    with TestClient(build("inventory")) as c:
        assert c.get("/health").json()["status"] == "ok"
        assert c.get("/items").status_code == 200
        assert c.post("/reserve", json={"sku": "sku-001", "qty": 1}).json()["reserved"]
        text = c.get("/metrics").text
        assert 'http_requests_total{svc="inventory",version="1.9.0",route="/items",code="200"} 1' in text
        assert "http_request_duration_seconds_bucket" in text and "process_rss_bytes" in text
    lines = [json.loads(x) for x in (var / "logs" / "inventory.log").read_text().splitlines()]
    assert lines[0]["msg"] == "inventory started"
    assert all({"ts", "svc", "level", "msg"} <= set(r) for r in lines)


def test_error_burst_yields_500s_with_stack_traces(var):
    from services.apps import build

    with TestClient(build("inventory")) as c:
        assert c.post("/_chaos", json={"fault": "error_burst", "duration_s": 30}).json()["ok"]
        codes = [c.get("/items").status_code for _ in range(40)]
        assert codes.count(500) >= 8
        assert c.get("/_chaos").json()["faults"][0]["fault"] == "error_burst"
        c.delete("/_chaos")
        assert all(c.get("/items").status_code == 200 for _ in range(10))
    errs = [json.loads(x) for x in (var / "logs" / "inventory.log").read_text().splitlines() if '"ERROR"' in x]
    assert errs and "Traceback" in errs[0]["exc"]


def test_bad_deploy_flag_causes_errors_and_rollback_clears(var):
    from services.apps import build
    from services.chaos import apply_bad_deploy

    cfg = apply_bad_deploy("inventory")
    assert cfg["version"] == "1.9.1" and cfg["previous"] == "1.9.0"
    with TestClient(build("inventory")) as c:
        assert c.get("/health").json()["version"] == "1.9.1"
        codes = [c.post("/reserve", json={"sku": "sku-001"}).status_code for _ in range(30)]
        assert codes.count(500) >= 6
    ex = LocalExecutor(client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True, "detail": "restarted inventory", "status": {"pid": 1}}))),
        audit=False)
    r = ex.rollback("inventory")
    assert r["ok"] and r["version"] == "1.9.0"
    assert ex.rollback("inventory")["detail"].startswith("inventory already rolled back")  # idempotent
    assert "bug" not in common.read_deploy("inventory")["flags"]
    with TestClient(build("inventory")) as c:
        assert all(c.post("/reserve", json={"sku": "sku-001"}).status_code == 200 for _ in range(15))


def test_dbproxy_pool_exhaustion(var):
    from services.apps import build

    app = build("dbproxy")
    with TestClient(app) as c:
        assert c.post("/query", json={"sql": "SELECT 1"}).status_code == 200
        rt = app.state.rt
        c.post("/_chaos", json={"fault": "db_pool_exhaustion", "duration_s": 30})
        deadline = time.time() + 10
        while rt.pool.in_use < rt.pool.capacity and time.time() < deadline:
            time.sleep(0.2)
        assert rt.pool.in_use == rt.pool.capacity
        r = c.post("/query", json={"sql": "SELECT 1"})
        assert r.status_code == 503 and "pool exhausted" in r.json()["error"]
        assert c.get("/health").json()["status"] == "degraded"
        assert "pool_in_use" in c.get("/metrics").text
        c.delete("/_chaos")
        assert rt.pool.in_use == 0
        assert c.post("/query", json={"sql": "SELECT 1"}).status_code == 200


def test_limiter_capacity_change():
    async def go():
        lim = common.Limiter(1)
        assert await lim.acquire(0.1)
        assert not await lim.acquire(0.05)
        lim.set_capacity(2)
        assert await lim.acquire(0.1)
        lim.release()
        lim.release()
        assert lim.in_use == 0

    asyncio.run(go())


def test_chaos_validation(var):
    from services.chaos import app

    with TestClient(app) as c:
        assert c.post("/chaos/orders", json={"fault": "nope"}).status_code == 400
        assert c.post("/chaos/nosuch", json={"fault": "latency"}).status_code == 404
        r = c.post("/chaos/gateway", json={"fault": "traffic_spike", "duration_s": 5}).json()
        assert r["ok"] and json.loads((var / "loadgen.json").read_text())["multiplier"] > 1
        assert c.get("/chaos/history").json()[-1]["fault"] == "traffic_spike"


def test_loadgen_rate_and_spike(var, monkeypatch):
    import services.loadgen as lg

    monkeypatch.setattr(lg, "CTL", var / "loadgen.json")
    base = lg.target_rps(1000.0, base=8, period=600)
    (var / "loadgen.json").write_text(json.dumps({"multiplier": 8, "until": time.time() + 60}))
    assert lg.target_rps(1000.0, base=8, period=600) == pytest.approx(base * 8)
    assert lg.pick_request()[1].startswith("/api/")


# ---------------- collector / store ----------------
PROM = """# TYPE http_requests_total counter
http_requests_total{svc="x",route="/a",code="200"} %d
http_requests_total{svc="x",route="/a",code="500"} %d
http_request_duration_seconds_bucket{svc="x",route="/a",le="0.1"} %d
http_request_duration_seconds_bucket{svc="x",route="/a",le="1.0"} %d
http_request_duration_seconds_bucket{svc="x",route="/a",le="+Inf"} %d
process_cpu_percent{svc="x"} 12.5
process_rss_bytes{svc="x"} 104857600
pool_in_use{svc="x"} 8
pool_size{svc="x"} 8
process_uptime_seconds{svc="x"} %d
"""


def test_parse_and_derive():
    st = col.SvcState()
    s1 = col.parse_prometheus(PROM % (90, 10, 90, 100, 100, 10))
    assert ("process_cpu_percent", {"svc": "x"}, 12.5) in s1
    first = col.derive("x", st, s1, 1000.0)
    assert "rps" not in first and first["pool_util"] == 1.0 and first["rss_mb"] == pytest.approx(104.86, 0.01)
    s2 = col.parse_prometheus(PROM % (180, 30, 100, 200, 210, 12))
    d = col.derive("x", st, s2, 1002.0)
    assert d["rps"] == pytest.approx(55.0)
    assert d["error_rate"] == pytest.approx(20 / 110, 1e-3)
    assert 100 < d["latency_p95_ms"] <= 1000  # most new requests are in the 0.1-1.0 bucket


def test_quantile():
    assert col.quantile_from_buckets([(0.1, 50), (1.0, 100), (float("inf"), 100)], 0.5) == pytest.approx(0.1)
    assert col.quantile_from_buckets([], 0.95) is None
    assert col.quantile_from_buckets([(0.1, 0), (float("inf"), 0)], 0.95) is None


def test_log_tailer_and_store(var):
    (var / "logs").mkdir()
    f = var / "logs" / "orders.log"
    f.write_text(json.dumps({"ts": 1.0, "svc": "orders", "level": "INFO", "msg": "old"}) + "\n")
    t = col.LogTailer(var / "logs", from_end=True)
    assert t.poll() == []
    with open(f, "a") as fh:
        fh.write(json.dumps({"ts": 2.0, "svc": "orders", "level": "ERROR", "msg": "timeout calling payments"}) + "\n")
        fh.write('{"partial": ')
    rows = t.poll()
    assert len(rows) == 1 and rows[0][2] == "ERROR"
    s = Store(var / "s.db")
    s.add_logs(rows)
    s.add_metrics([(time.time(), "orders", "latency_p95_ms", 120.0)])
    s.add_event("orders", "deploy", "1.4.2->1.4.3")
    assert s.logs(svc="orders", levels=["ERROR"])[0]["msg"] == "timeout calling payments"
    assert s.metrics("orders", "latency_p95_ms")[0]["value"] == 120.0
    assert s.latest()["orders"]["latency_p95_ms"] == 120.0
    assert s.events(kind="deploy")[0]["detail"] == "1.4.2->1.4.3"
    cols = [r[1] for r in s.conn.execute("PRAGMA table_info(actions)")]
    assert cols == ["id", "incident_id", "ts", "kind", "svc", "params_json", "status", "approved_by",
                    "result_json", "risk"]


def test_collector_tick_marks_down_services(var):
    s = Store(var / "c.db")
    c = col.Collector(store=s, services={"gateway": 1}, logdir=var / "logs")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as cl:
            c.scrape = lambda client, svc: _none()  # type: ignore[assignment]
            await c.tick(cl)

    async def _none():
        return None, None

    asyncio.run(go())
    assert s.latest()["gateway"]["up"] == 0.0


# ---------------- executors ----------------
def test_local_executor_scale_isolate_idempotent(var):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if "/procs/" in str(req.url):
            return httpx.Response(200, json={"ok": True, "detail": "restarted orders", "status": {"pid": 42}})
        return httpx.Response(200, json={"ok": True, "detail": "cleared 3 cache entries", "status": "ok"})

    ex = LocalExecutor(supervisor_url="http://sup", client=httpx.Client(transport=httpx.MockTransport(handler)),
                       audit=False)
    assert ex.restart("orders") == {"ok": True, "detail": "restarted orders", "pid": 42}
    assert ex.scale("orders", 3)["detail"] == "scaled orders 1->3 replicas"
    assert ex.scale("orders", 3)["detail"] == "orders already at 3 replicas"
    assert common.read_deploy("orders")["replicas"] == 3
    assert ex.isolate("payments")["detail"] == "isolated payments"
    assert ex.isolate("payments")["detail"] == "payments already isolated"
    assert ex.unisolate("payments")["ok"] and "isolated" not in common.read_deploy("payments")["flags"]
    assert ex.clear_cache("inventory")["ok"]
    assert not ex.restart("nosuch")["ok"]
    assert ex.execute("scale", "orders", replicas=2)["ok"]
    assert not ex.execute("format_disk", "orders")["ok"]
    p = ex.plan("rollback", "orders")
    assert p["dry_run"] and "rollback_plan" in p


def test_get_executor(monkeypatch):
    monkeypatch.setenv("SENTINEL_EXECUTOR", "local")
    assert isinstance(get_executor(), LocalExecutor)
    assert isinstance(get_executor("cloudrun"), CloudRunExecutor)


class FakeResp:
    def __init__(self, code: int, data: dict):
        self.status_code, self._d, self.text = code, data, json.dumps(data)

    def json(self):
        return self._d


class FakeSession:
    def __init__(self, service: dict, revisions: list[dict]):
        self.service, self.revisions, self.patches = service, revisions, []

    def get(self, url, **kw):
        if url.endswith("/revisions"):
            return FakeResp(200, {"revisions": self.revisions})
        return FakeResp(200, json.loads(json.dumps(self.service)))

    def patch(self, url, params=None, json=None):
        self.patches.append((url, params, json))
        return FakeResp(200, {"name": "projects/p/locations/asia-south1/operations/op1", "done": False})


def _svc():
    return {"name": "projects/p/locations/asia-south1/services/sentinel-orders", "etag": "x",
            "latestReadyRevision": "projects/p/locations/asia-south1/services/sentinel-orders/revisions/r3",
            "template": {"revision": "r3", "scaling": {"minInstanceCount": 0, "maxInstanceCount": 5}},
            "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
            "ingress": "INGRESS_TRAFFIC_ALL", "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}]}


REVS = [{"name": f".../revisions/r{i}", "createTime": f"2026-12-05T0{i}:00:00Z",
         "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}]} for i in (1, 2, 3)]


def test_cloudrun_restart_scale_rollback_isolate():
    sess = FakeSession(_svc(), REVS)
    ex = CloudRunExecutor(project="p", region="asia-south1", session=sess)
    r = ex.restart("orders")
    assert r["ok"]
    url, params, body = sess.patches[-1]
    assert url == "https://run.googleapis.com/v2/projects/p/locations/asia-south1/services/sentinel-orders"
    assert params == {}
    assert CloudRunExecutor.ANNOTATION in body["template"]["annotations"] and "revision" not in body["template"]
    assert "etag" not in body

    r = ex.scale("orders", 3)
    assert r["ok"] and sess.patches[-1][2]["template"]["scaling"] == {"minInstanceCount": 0, "maxInstanceCount": 3}

    r = ex.rollback("orders")
    assert r["ok"] and r["revision"] == "r2" and r["from_revision"] == "r3"
    assert sess.patches[-1][2]["traffic"] == [
        {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "r2", "percent": 100}]

    r = ex.isolate("orders")
    assert r["ok"] and sess.patches[-1][2]["ingress"] == "INGRESS_TRAFFIC_INTERNAL_ONLY"
    assert not ex.clear_cache("orders")["ok"]
    st = ex.status("orders")
    assert st["ok"] and st["revision"] == "r3"


def test_cloudrun_idempotent_and_errors():
    svc = _svc()
    svc["traffic"] = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "r2", "percent": 100}]
    svc["template"]["scaling"]["maxInstanceCount"] = 3
    sess = FakeSession(svc, REVS)
    ex = CloudRunExecutor(project="p", session=sess)
    assert "already routed" in ex.rollback("orders")["detail"]
    assert "already" in ex.scale("orders", 3)["detail"]
    assert "already" in ex.unisolate("orders")["detail"]
    assert sess.patches == []
    bad = FakeSession(_svc(), [REVS[-1]])
    assert not CloudRunExecutor(project="p", session=bad).rollback("orders")["ok"]

    class Boom(FakeSession):
        def get(self, url, **kw):
            return FakeResp(403, {"error": "denied"})

    r = CloudRunExecutor(project="p", session=Boom({}, [])).restart("orders")
    assert not r["ok"] and "403" in r["detail"]


# ---------------- supervisor ----------------
def test_supervisor_restart_stop_start(var, monkeypatch):
    from sentinel.supervisor import Supervisor

    monkeypatch.setattr("sentinel.supervisor.VAR", var)
    spec = {"sleeper": {"cmd": [sys.executable, "-c", "import time; time.sleep(60)"], "kind": "service"}}
    sup = Supervisor(spec, autorestart_services=False)
    sup.start_all()
    try:
        pid1 = sup.procs["sleeper"].status()["pid"]
        code, res = sup.handle("POST", "/procs/sleeper/restart")
        assert code == 200 and res["ok"] and res["status"]["pid"] != pid1
        code, res = sup.handle("POST", "/procs/sleeper/stop")
        assert res["status"]["state"] == "stopped"
        assert sup.handle("GET", "/procs")[1]["sleeper"]["state"] == "stopped"
        code, res = sup.handle("POST", "/procs/sleeper/start")
        assert res["status"]["state"] == "running"
        assert sup.handle("GET", "/procs/nope")[0] == 404
    finally:
        sup.stop_all()


def test_hybrid_routes_demo_app_to_cloudrun_and_mirrors(var):
    from sentinel.executor import HybridExecutor

    sess = FakeSession(_svc(), REVS)
    cloud = CloudRunExecutor(project="p", session=sess, service_map={"demo-app": "sentinel-demo-app"})
    local = LocalExecutor(supervisor_url="http://sup", audit=False, client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True, "detail": "restarted orders", "status": {"pid": 7}}))))
    hy = HybridExecutor(local=local, cloud=cloud, mirror=True)
    assert hy.rollback("demo-app")["revision"] == "r2"
    assert sess.patches[-1][0].endswith("/services/sentinel-demo-app")
    n = len(sess.patches)
    assert hy.restart("orders")["pid"] == 7
    deadline = time.time() + 5
    while len(sess.patches) == n and time.time() < deadline:
        time.sleep(0.05)
    assert len(sess.patches) == n + 1 and "annotations" in sess.patches[-1][2]["template"]
    assert hy.scale("orders", 2)["ok"] and common.read_deploy("orders")["replicas"] == 2


def test_supervisor_backoff_on_crash_loop(var, monkeypatch):
    import threading

    from sentinel.supervisor import Supervisor

    monkeypatch.setattr("sentinel.supervisor.VAR", var)
    sup = Supervisor({"flaky": {"cmd": [sys.executable, "-c", "raise SystemExit(3)"], "kind": "infra"}})
    sup.start_all()
    t = threading.Thread(target=sup.watch, daemon=True)
    t.start()
    time.sleep(6)
    sup._stop.set()
    t.join(3)
    sup.stop_all()
    assert 1 <= sup.procs["flaky"].restarts <= 4  # 1s, 2s, 4s ... not every second forever
    assert sup.procs["flaky"].status()["exit_code"] == 3


def test_arcmate_spec_only_when_enabled(monkeypatch):
    from sentinel import supervisor

    monkeypatch.delenv("SENTINEL_AGENT_BACKEND", raising=False)
    assert "arcmate" not in supervisor.default_specs()
    monkeypatch.setenv("SENTINEL_AGENT_BACKEND", "arcmate")
    has = (supervisor.REPO / "sentinel" / "agents" / "arcmate_backend.py").exists()
    assert ("arcmate" in supervisor.default_specs()) == has


def test_clearing_memory_leak_stops_growth_and_frees(var):
    """Resolve-clear (DELETE /_chaos) must really stop an in-process leak, not just the chaos entry."""
    from services.apps import build

    app = build("inventory")
    rt = app.state.rt
    with TestClient(app) as c:
        assert c.post("/_chaos", json={"fault": "memory_leak", "duration_s": 60}).json()["ok"]
        deadline = time.time() + 5
        while time.time() < deadline and not rt.leak:
            time.sleep(0.1)
        assert rt.leak  # the leak is really growing in the process
        c.delete("/_chaos")
        assert c.get("/_chaos").json()["faults"] == [] and rt.leak == []
        time.sleep(1.2)
        assert rt.leak == []  # no further growth after the clear
