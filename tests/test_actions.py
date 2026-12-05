"""Safe action catalog: bounds, executor primitives against real service apps, plans with revert."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import services.common as common
from sentinel import actions as cat
from sentinel.executor import LocalExecutor


@pytest.fixture()
def var(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "VAR", tmp_path)
    import services.apps as apps

    monkeypatch.setattr(apps, "VAR", tmp_path)
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "sentinel.db"))
    return tmp_path


class Router:
    """httpx-like client that routes http://host:<port>/... to in-process TestClients."""

    def __init__(self, clients: dict[str, TestClient]):
        self.by_port = {common.port_of(s): c for s, c in clients.items()}

    def _c(self, url: str):
        u = urlsplit(url)
        return self.by_port[u.port], u.path

    def get(self, url, **kw):
        c, p = self._c(url)
        return c.get(p)

    def post(self, url, **kw):
        c, p = self._c(url)
        return c.post(p, json=kw.get("json"))


def ex_for(*clients_by_svc):
    return LocalExecutor(supervisor_url="http://127.0.0.1:1", client=Router(dict(clients_by_svc)), audit=False)


# ---------------- catalog / validation ----------------
def test_catalog_lists_every_primitive_with_params_and_risk():
    c = cat.catalog()
    kinds = {a["kind"] for a in c["actions"]}
    for k in ("set_config", "toggle_feature_flag", "resize_pool", "shed_load", "circuit_break", "drain",
              "clear_queue", "traffic_shift", "remediation_plan", "restart", "rollback"):
        assert k in kinds
    for a in c["actions"]:
        assert "risk" in a and "params" in a and "undo" in a
    assert c["config_bounds"]["pool_size"]["max"] == 64


@pytest.mark.parametrize("kind,svc,params,err", [
    ("set_config", "orders", {"key": "upstream_timeout_s", "value": 99}, "out of bounds"),
    ("set_config", "orders", {"key": "rm_rf", "value": 1}, "not allowed"),
    ("set_config", "orders", {"key": "pool_size", "value": 10}, "only applies"),
    ("resize_pool", "orders", {"size": 10}, "only applies"),
    ("resize_pool", "dbproxy", {"size": 1000}, "out of bounds"),
    ("circuit_break", "orders", {"dep": "gateway"}, "not a dependency"),
    ("toggle_feature_flag", "orders", {"flag": "nope", "enabled": False}, "unknown flag"),
    ("traffic_shift", "orders", {"canary_weight": 150}, "out of bounds"),
    ("shed_load", "gateway", {}, "requires param"),
    ("remediation_plan", "orders", {"steps": [{"kind": "remediation_plan", "params": {}}]}, "nest"),
    ("remediation_plan", "orders", {"steps": [{"kind": "drain", "params": {}}] * 7}, "at most"),
])
def test_validate_rejects_out_of_bounds(kind, svc, params, err):
    with pytest.raises(ValueError, match=err):
        cat.validate(kind, svc, params)


def test_executor_rejects_invalid_params_without_touching_state(var):
    r = LocalExecutor(audit=False).execute("resize_pool", "dbproxy", size=9999)
    assert not r["ok"] and "out of bounds" in r["detail"]
    assert "control" not in common.read_deploy("dbproxy")


# ---------------- primitives against the real services ----------------
def test_resize_pool_fixes_db_pool_exhaustion_and_undo_restores(var):
    from services.apps import build

    with TestClient(build("dbproxy")) as c:
        ex = ex_for(("dbproxy", c))
        assert c.post("/_chaos", json={"fault": "db_pool_exhaustion", "duration_s": 60}).status_code == 200
        end = time.time() + 8
        while time.time() < end and c.get("/_admin/control").json()["pool_in_use"] < 8:
            time.sleep(0.2)
        assert c.post("/query", json={"sql": "SELECT 1"}).status_code == 503  # exhausted
        r = ex.execute("resize_pool", "dbproxy", size=16)
        assert r["ok"] and r["verified"] and r["snapshot"] == {"control": {}, "flags": {}}
        time.sleep(1.0)  # leaked set is fixed; new capacity stays free
        assert c.get("/_admin/control").json()["pool_size"] == 16
        assert c.post("/query", json={"sql": "SELECT 1"}).status_code == 200
        u = ex.undo("dbproxy", r["snapshot"])
        assert u["ok"] and c.get("/_admin/control").json()["pool_size"] == 8


def test_circuit_break_and_timeout_fix_dependency_timeout(var):
    from services.apps import build

    with TestClient(build("orders")) as c:
        ex = ex_for(("orders", c))
        c.post("/_chaos", json={"fault": "dependency_timeout", "duration_s": 60})
        assert ex.execute("set_config", "orders", key="upstream_timeout_s", value=0.2)["ok"]
        t0 = time.time()
        assert c.post("/orders", json={"sku": "sku-001"}).status_code >= 500
        assert time.time() - t0 < 1.5  # lowered timeout -> fail fast instead of 2 s hangs
        plan = cat.validate("remediation_plan", "orders", {"steps": [
            {"kind": "circuit_break", "params": {"dep": "payments"}},
            {"kind": "circuit_break", "params": {"dep": "inventory"}}]})
        res = cat.run_plan(ex, plan["steps"])
        assert res["ok"], res
        r = c.post("/orders", json={"sku": "sku-001"})
        assert r.status_code == 200 and r.json()["payment"] == "deferred"


def test_shed_load_rate_limits_with_429(var):
    from services.apps import build

    with TestClient(build("gateway")) as c:
        ex = ex_for(("gateway", c))
        assert ex.execute("shed_load", "gateway", rps=1)["ok"]
        codes = [c.get("/api/catalog").status_code for _ in range(6)]
        assert 429 in codes
        assert c.get("/_admin/control").json()["shed_total"] >= 1


def test_feature_flag_and_traffic_shift_contain_bad_deploy(var):
    from services.apps import build

    cfg = common.read_deploy("inventory")
    cfg["flags"] = {"bug": "pricing"}
    common.write_deploy("inventory", cfg)
    with TestClient(build("inventory")) as c:
        ex = ex_for(("inventory", c))
        bad = sum(c.post("/reserve", json={"sku": "sku-001"}).status_code >= 500 for _ in range(30))
        assert bad > 5
        r = ex.execute("traffic_shift", "inventory", canary_weight=0)
        assert r["ok"] and r["verified"]
        assert sum(c.post("/reserve", json={"sku": "sku-001"}).status_code >= 500 for _ in range(30)) == 0
        ex.undo("inventory", r["snapshot"])
        assert ex.execute("toggle_feature_flag", "inventory", flag="new_pricing", enabled=False)["ok"]
        assert sum(c.post("/reserve", json={"sku": "sku-001"}).status_code >= 500 for _ in range(30)) == 0


def test_drain_makes_callers_use_fallback(var):
    from services.apps import build

    with TestClient(build("orders")) as o, TestClient(build("inventory")) as i:
        ex = ex_for(("orders", o), ("inventory", i))
        assert ex.execute("drain", "inventory")["ok"]
        assert o.get("/catalog").json().get("stale") is True
        assert "draining" in i.get("/health").json()["reasons"]
        assert ex.execute("drain", "inventory", enabled=False)["ok"]


def test_clear_queue(var):
    from services.apps import build

    with TestClient(build("orders")) as c:
        r = ex_for(("orders", c)).execute("clear_queue", "orders")
        assert r["ok"] and r["dropped"] == 0


def test_post_verify_failure_auto_undoes(var, monkeypatch):
    from services.apps import build

    with TestClient(build("orders")) as c:
        ex = ex_for(("orders", c))
        monkeypatch.setattr(cat, "expected", lambda kind, params: (lambda st: False))
        r = ex.execute("set_config", "orders", key="upstream_timeout_s", value=0.5)
        assert not r["ok"] and r["undone"]
        assert "control" not in common.read_deploy("orders")


# ---------------- plans ----------------
class FakeEx:
    def __init__(self, fail_at: int | None = None):
        self.calls, self.undos, self.fail_at = [], [], fail_at

    def execute(self, kind, svc, **p):
        self.calls.append(kind)
        ok = len(self.calls) != self.fail_at
        return {"ok": ok, "detail": kind, "snapshot": {"n": len(self.calls)}}

    def undo(self, svc, snap):
        self.undos.append(snap["n"])
        return {"ok": True, "detail": "undone"}


STEPS = [{"kind": "set_config", "svc": "orders", "params": {}}, {"kind": "circuit_break", "svc": "orders", "params": {}},
         {"kind": "shed_load", "svc": "gateway", "params": {}}]


def test_plan_stops_and_reverts_in_reverse_on_failure():
    ex = FakeEx(fail_at=3)
    r = cat.run_plan(ex, STEPS)
    assert not r["ok"] and ex.calls == ["set_config", "circuit_break", "shed_load"] and ex.undos == [2, 1]


def test_plan_reverts_on_failed_verification_and_policy_gate():
    ex = FakeEx()
    r = cat.run_plan(ex, STEPS, verify=lambda st, res: (st["kind"] != "circuit_break", "still unhealthy"))
    assert not r["ok"] and ex.undos == [2, 1] and "verification failed" in r["detail"]
    ex = FakeEx()
    r = cat.run_plan(ex, STEPS, gate=lambda st: (st["svc"] != "gateway", "critical"))
    assert not r["ok"] and ex.calls == ["set_config", "circuit_break"] and ex.undos == [2, 1]


def test_plan_success_returns_undo_list():
    r = cat.run_plan(FakeEx(), STEPS)
    assert r["ok"] and len(r["undo"]) == 3


def test_plan_risk_is_max():
    assert cat.plan_risk(["low", "medium", "low"]) == "medium"
