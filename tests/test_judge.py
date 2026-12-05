"""Judge path: scoped judge token, chaos catalog, compound / custom injection, clear (chaos service mocked)."""
import pytest
from fastapi.testclient import TestClient

A = {"X-Sentinel-Token": "s3cret"}
J = {"Authorization": "Bearer j-tok"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "j.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_LLM_DISABLED", "1")
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    monkeypatch.setenv("SENTINEL_JUDGE_TOKEN", "j-tok")
    import sentinel.api as api
    from sentinel import judge
    calls = []

    async def fake(method, path, json=None):
        calls.append((method, path, json))
        if method == "POST":
            svc = path.rsplit("/", 1)[-1]
            return 200, {"ok": True, "svc": "dbproxy" if (json or {}).get("fault") == "db_pool_exhaustion" else svc,
                         "fault": json["fault"]}
        return 200, {"ok": True, "detail": {"x": "cleared"}}

    monkeypatch.setattr(api, "_chaos_call", fake)
    monkeypatch.setattr(judge, "INJECTIONS", judge.Injections())
    api.ENGINE = None
    with TestClient(api.app) as c:
        c.calls = calls
        yield c


def test_judge_scopes(client):
    c = client
    assert c.get("/api/auth/whoami", headers=J).json()["role"] == "judge"
    assert c.get("/api/auth/whoami", headers=A).json()["role"] == "admin"
    assert c.get("/api/auth/whoami").json()["role"] == "anonymous"
    assert c.post("/api/mode", headers=J, json={"mode": "autonomous"}).status_code == 403
    assert c.post("/api/killswitch", headers=J, json={"on": True}).status_code == 403
    assert c.patch("/api/teammates/1", headers=J, json={"name": "x"}).status_code == 403
    assert c.post("/api/chaos", json={"svc": "orders", "fault": "latency"}).status_code == 401
    assert c.post("/api/chaos", headers=J, json={"svc": "orders", "fault": "latency"}).status_code == 200
    assert c.post("/api/chaos", headers={"X-Sentinel-Token": "j-tok"},
                  json={"svc": "orders", "fault": "latency"}).status_code == 200
    assert c.post("/api/teammates/onboard", headers=J, json={"goal": "inventory latency"}).status_code == 200
    assert c.post("/api/teammates/1/message", headers=J, json={"text": "hi"}).status_code != 403


def test_catalog(client):
    cat = client.get("/api/chaos/catalog").json()
    assert [s["id"] for s in cat["services"]] == ["gateway", "orders", "payments", "inventory", "dbproxy"]
    assert len(cat["faults"]) == 8 and all(f["description"] and f["expected_fix"] for f in cat["faults"])
    inv = next(s for s in cat["services"] if s["id"] == "inventory")
    assert inv["owner_arcmate"] == "db-guardian"
    m = cat["matrix"]
    assert m["payments"]["db_pool_exhaustion"]["target"] == "dbproxy"
    assert m["payments"]["db_pool_exhaustion"]["expected_owner"]["slug"] == "db-guardian"
    bd = m["payments"]["bad_deploy"]
    assert bd["expected_owner"]["slug"] == "payments-oncall"
    assert "release-guard" in [x["slug"] for x in bd["expected_consults"]]


def test_compound_custom_and_clear(client):
    c = client
    r = c.post("/api/chaos", headers=J, json={"compound": [{"svc": "orders", "fault": "latency"},
                                                          {"svc": "payments", "fault": "db_pool_exhaustion"}]})
    assert r.status_code == 200, r.text
    inj = r.json()["injections"]
    assert [i["svc"] for i in inj] == ["orders", "dbproxy"]
    assert inj[0]["expected_owner"]["slug"] == "edge-orders"
    assert c.post("/api/chaos", headers=J, json={"compound": [{"svc": "x", "fault": "latency"}]}).status_code == 422
    assert c.post("/api/chaos", headers=J, json={"svc": "orders", "fault": "nope"}).status_code == 422
    assert c.post("/api/chaos", headers=J, json={"compound": [{"svc": "orders", "fault": "latency"}] * 6}
                  ).status_code == 422
    r = c.post("/api/chaos", headers=J, json={"svc": "payments", "custom": {"log_line": "vault said no",
                                                                          "error_rate": 0.3, "latency_ms": 400}})
    assert r.status_code == 200 and c.calls[-1][2]["fault"] == "custom"
    assert c.calls[-1][2]["custom"]["error_rate"] == 0.3
    assert c.post("/api/chaos", headers=J, json={"svc": "payments", "custom": {"error_rate": 3}}).status_code == 422
    r = c.post("/api/chaos/inject", headers=J, json={"service": "inventory", "fault": "custom", "duration_s": 60,
                                                     "custom": {"error_rate": 50, "memory_mb_per_min": 120}})
    assert r.status_code == 200 and r.json()["id"].startswith("inj-") and r.json()["owner_arcmate"] == "db-guardian"
    assert c.calls[-1][2]["custom"] == {"log_line": "", "error_rate": 0.5, "latency_ms": 0.0, "rss_growth_mb_s": 2.0}
    act = c.get("/api/chaos/active").json()["active"]
    assert {a["service"] for a in act} == {"orders", "dbproxy", "payments", "inventory"}
    assert c.delete("/api/chaos/orders", headers=J).status_code == 200 and c.calls[-1][:2] == ("DELETE", "/chaos/orders")
    assert c.delete("/api/chaos/nope", headers=J).status_code == 422
    assert c.delete("/api/chaos/orders").status_code == 401
    r = c.post("/api/chaos/clear", headers=J, json={"id": act[-1]["id"]})
    assert r.json()["cleared"] == 1 and c.calls[-1][1] == "/chaos/inventory"
    r = c.post("/api/chaos/clear", headers=J)
    assert r.status_code == 200 and c.calls[-1][1] == "/chaos/all" and c.get("/api/chaos/active").json()["active"] == []
