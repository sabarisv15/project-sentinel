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
    monkeypatch.setenv("SENTINEL_CHAOS_AUTOCLEAR", "0")  # tests drive chaos_reconcile() via GET /active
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


def test_breaker_bag_and_no_repeat():
    import random
    from sentinel import judge
    b = judge.RandomBreaker(random.Random(1), p_compound=0, p_custom=0)
    picks = [b.pick()[0] for _ in range(16)]
    assert sorted(p["fault"] for p in picks[:8]) == sorted(judge.FAULT_IDS)
    assert sorted(p["fault"] for p in picks[8:]) == sorted(judge.FAULT_IDS)
    assert all((a["fault"], a["svc"]) != (c["fault"], c["svc"]) for a, c in zip(picks, picks[1:]))
    assert all(p["svc"] in judge.services_for(p["fault"]) for p in picks)
    mixed = judge.RandomBreaker(random.Random(3), p_compound=0.3, p_custom=0.3)
    kinds = [mixed.pick() for _ in range(40)]
    assert any(len(k) == 2 for k in kinds) and any(k[0]["fault"] == "custom" for k in kinds)
    for k in kinds:
        if k[0]["fault"] == "custom":
            assert judge.normalise(k[0])["custom"]["log_line"]
        if len(k) == 2:
            assert judge.target_of(k[0]["svc"], k[0]["fault"]) != judge.target_of(k[1]["svc"], k[1]["fault"])


def test_random_endpoint_and_history(client):
    c = client
    assert c.post("/api/chaos/random").status_code == 401
    seen = []
    for _ in range(6):
        r = c.post("/api/chaos/random", headers=J)
        assert r.status_code == 200, r.text
        d = r.json()
        assert {"id", "fault", "svc", "duration_s", "label"} <= set(d) and d["label"]
        seen.append(d)
        # up to 2 random breaks run together (a second break during an open incident); older ones are replaced
        live = c.get("/api/chaos/active").json()["active"]
        assert set(d["ids"]) <= {a["id"] for a in live}
        assert len(live) <= max(2, len(d["ids"]))
        assert d["cleared_previous"] == len(d["replaced"])
        assert (d["replaced_label"] or "").startswith("replaced") == bool(d["replaced"])
    assert all((a["fault"], a["svc"]) != (b["fault"], b["svc"]) for a, b in zip(seen, seen[1:]))
    assert any(m == "DELETE" for m, _, _ in c.calls)
    import sentinel.api as api
    inc = api.db().create_incident(f"{seen[-1]['svc']}: anomaly", "sev2", [seen[-1]["svc"]], 50)
    h = c.get("/api/chaos/history").json()["history"]
    assert len(h) >= 6 and all({"ts", "fault", "svc", "params", "incident_id"} <= set(x) for x in h)
    latest = [x for x in h if x["id"] in seen[-1]["ids"] and x["svc"] == seen[-1]["svc"]]
    assert latest and latest[0]["incident_id"] == str(inc)
    assert c.get("/api/chaos/history", params={"since": h[0]["ts"] + 1}).json()["history"] == []


def test_open_mode_full_admin(client, monkeypatch):
    from sentinel import judge
    c = client
    judge.LIMITER.reset()
    # without SENTINEL_OPEN: anonymous writes are refused with the plain-language message
    r = c.post("/api/mode", json={"mode": "supervised"})
    assert r.status_code == 401 and r.json()["detail"] == judge.ADMIN_ONLY_MSG
    assert c.post("/api/mode", headers=J, json={"mode": "supervised"}).json()["detail"] == judge.ADMIN_ONLY_MSG
    FE = {"X-Forwarded-For": "203.0.113.9"}  # through the Cloud Run front end
    for k in ("SENTINEL_OPEN", "SENTINEL_OPEN_JUDGE"):
        monkeypatch.setenv(k, "1")
        w = c.get("/api/auth/whoami", headers=FE).json()
        assert w["role"] == "admin" and w["open"] and w["via"] == "open" and not w["read_only"]
        assert not w["auth_required"] and c.get("/api/mode", headers=FE).json()["auth_required"] is False
        assert c.post("/api/mode", headers=FE, json={"mode": "supervised"}).status_code not in (401, 403)
        assert c.post("/api/killswitch", headers=FE, json={"on": False}).status_code not in (401, 403)
        assert c.patch("/api/teammates/1", headers=FE, json={"role": "x"}).status_code not in (401, 403)
        # no front end (in-container / loopback) or ArcMate identity: no open grant
        assert c.get("/api/auth/whoami").json()["role"] == "anonymous"
        assert c.post("/api/actions/1/approve", json={}).status_code == 401
        assert c.post("/api/actions/1/approve", headers={**FE, "X-Sentinel-Agent": "arcmate"},
                      json={}).status_code == 401
        assert c.post("/api/mode", headers={**FE, "X-Sentinel-Agent": "arcmate"},
                      json={"mode": "autonomous"}).status_code == 401
        monkeypatch.delenv(k)
    monkeypatch.setenv("SENTINEL_OPEN", "1")
    # loose chaos throttle per client IP (X-Forwarded-For), 1 per 3 s; other IPs and token holders unaffected
    ip1, ip2 = {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}, {"X-Forwarded-For": "5.6.7.8"}
    body = {"svc": "orders", "fault": "latency"}
    assert c.post("/api/chaos", headers=ip1, json=body).status_code == 200
    r = c.post("/api/chaos", headers=ip1, json=body)
    assert r.status_code == 429 and "try again" in r.json()["detail"] and r.headers["retry-after"]
    assert c.post("/api/chaos", headers=ip2, json=body).status_code == 200
    assert c.post("/api/chaos", headers={**ip1, **A}, json=body).status_code == 200
    assert c.post("/api/teammates/1/message", headers=ip1, json={"text": "hi"}).status_code != 429


def test_arcnave_open_mode(monkeypatch):
    from types import SimpleNamespace
    from sentinel import arcnave
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    monkeypatch.delenv("SENTINEL_OPEN", raising=False)
    monkeypatch.delenv("SENTINEL_OPEN_JUDGE", raising=False)
    def req(headers, peer="169.254.1.1"):
        return SimpleNamespace(headers=headers, query_params={}, cookies={}, client=SimpleNamespace(host=peer))
    fe = {"x-forwarded-for": "203.0.113.9"}
    assert not arcnave._is_admin(req(fe))
    monkeypatch.setenv("SENTINEL_OPEN", "1")
    assert arcnave._is_admin(req(fe))
    assert not arcnave._is_admin(req({}))  # no front end
    assert not arcnave._is_admin(req(fe, peer="127.0.0.1"))  # in-container / loopback
    assert not arcnave._is_admin(req(fe, peer="::1"))
    assert not arcnave._is_admin(req({**fe, "x-sentinel-agent": "arcmate"}))  # ArcMate identity
    monkeypatch.setenv("SENTINEL_AGENT_GATEWAY_PEERS", "10.9.9.9")
    assert not arcnave._is_admin(req(fe, peer="10.9.9.9"))


def test_autoclear_on_incident_resolve(client):
    import time as _t
    import sentinel.api as api
    c = client
    r = c.post("/api/chaos", headers=J, json={"svc": "payments", "fault": "error_burst", "duration_s": 300})
    assert r.status_code == 200
    hid = r.json()["id"]
    c.post("/api/chaos", headers=J, json={"svc": "orders", "fault": "latency", "duration_s": 300})
    a = c.get("/api/chaos/active").json()
    assert a["count"] == 2 and {i["svc"] for i in a["items"]} == {"payments", "orders"}
    assert {"id", "fault", "svc", "label", "incident_id", "ts"} <= set(a["items"][0])
    d = api.db()
    iid = d.create_incident("payments: errors", "sev2", ["payments"], 50, ts=_t.time())
    a = c.get("/api/chaos/active").json()
    assert next(i for i in a["items"] if i["id"] == hid)["incident_id"] == str(iid)
    n_del = sum(1 for m, _, _ in c.calls if m == "DELETE")
    d.update_incident(iid, status="resolved", closed_ts=_t.time())
    a = c.get("/api/chaos/active").json()
    assert a["count"] == 1 and a["items"][0]["svc"] == "orders"
    dels = [p for m, p, _ in c.calls if m == "DELETE"]
    assert len(dels) == n_del + 1 and dels[-1] == "/chaos/payments"
    row = next(h for h in c.get("/api/chaos/history").json()["history"] if h["id"] == hid)
    assert row["resolved_ts"] and row["incident_id"] == str(iid)
    c.get("/api/chaos/active")  # idempotent: no second clear
    assert sum(1 for m, _, _ in c.calls if m == "DELETE") == n_del + 1
    # manual clear and expiry also drop out of the badge
    assert c.delete("/api/chaos/orders", headers=J).status_code == 200
    assert c.get("/api/chaos/active").json()["count"] == 0


def _age(d, hid, secs):
    import time as _t
    d.x("UPDATE chaos_history SET ts=? WHERE id=?", (_t.time() - secs, hid))


def test_links_to_open_incident_it_was_merged_into(client):
    import time as _t
    import sentinel.api as api
    c = client
    d = api.db()
    # INC already open on gateway + inventory (e.g. a gateway cpu spike listing inventory as impacted)
    iid = d.create_incident("gateway: cpu spike", "sev2", ["gateway", "inventory"], 50, ts=_t.time() - 120)
    r = c.post("/api/chaos", headers=J, json={"svc": "inventory", "fault": "crash"})
    hid = r.json()["id"]
    a = c.get("/api/chaos/active").json()
    item = next(i for i in a["items"] if i["id"] == hid)
    assert item["incident_id"] == str(iid) and item["expires_at"]  # hard expiry even for a crash
    d.update_incident(iid, status="resolved", closed_ts=_t.time())
    assert c.get("/api/chaos/active").json()["count"] == 0
    row = next(h for h in c.get("/api/chaos/history").json()["history"] if h["id"] == hid)
    assert row["outcome"] == "resolved" and row["resolved_ts"]


def test_self_recovered_break_clears_and_tells_owner(client, monkeypatch):
    import time as _t
    import sentinel.api as api
    from sentinel import judge
    monkeypatch.setattr(judge, "RECOVER_HEALTHY_S", 10.0)
    c = client
    d = api.db()
    r = c.post("/api/chaos", headers=J, json={"svc": "inventory", "fault": "crash"})
    hid = r.json()["id"]
    _age(d, hid, 60)
    now = _t.time()
    rows = []
    for k in range(12):  # down for a few seconds after the break, then healthy
        ts = now - 58 + k * 4
        up = 0.0 if k < 2 else 1.0
        rows += [(ts, "inventory", "up", up), (ts, "inventory", "health", up), (ts, "inventory", "error_rate", 0.0),
                 (ts, "inventory", "latency_p95_ms", 20.0)]
    d.add_metrics(rows)
    assert c.get("/api/chaos/active").json()["count"] == 0
    row = next(h for h in c.get("/api/chaos/history").json()["history"] if h["id"] == hid)
    assert row["outcome"] == "recovered" and row["incident_id"] is None
    assert ("DELETE", "/chaos/inventory") in [(m, p) for m, p, _ in c.calls]
    owner = api.fleet().preview("inventory", set(), ["inventory"])[0]
    acts = [a for a in api.fleet().activity(owner["id"]) if a["kind"] == "chaos_recovered"]
    assert acts and acts[0]["text"] == "The inventory crash recovered on its own in 10 seconds. No action needed."


def test_never_broke_is_not_recovered_and_hard_expiry(client, monkeypatch):
    import time as _t
    import sentinel.api as api
    from sentinel import judge
    monkeypatch.setattr(judge, "RECOVER_HEALTHY_S", 10.0)
    c = client
    d = api.db()
    hid = c.post("/api/chaos", headers=J, json={"svc": "payments", "fault": "memory_leak",
                                                "duration_s": 900}).json()["id"]
    _age(d, hid, 60)
    d.add_metrics([(_t.time() - 50 + k * 4, "payments", "up", 1.0) for k in range(12)])
    assert c.get("/api/chaos/active").json()["count"] == 1  # healthy all along: not "recovered"
    _age(d, hid, judge.HARD_EXPIRY_S + 1)
    assert c.get("/api/chaos/active").json()["count"] == 0
    row = next(h for h in c.get("/api/chaos/history").json()["history"] if h["id"] == hid)
    assert row["outcome"] == "expired"


def test_recovered_card_and_sidebar_cleared(tmp_path):
    from sentinel import arcnave
    from sentinel.brain_db import BrainDB
    from sentinel.teammates import Fleet
    m = arcnave.Mirror.__new__(arcnave.Mirror)
    m.last_insight = {"3": 9e18}  # even right after another insight
    out = m.translate_activity({"teammate_id": 3, "kind": "chaos_recovered", "text": "The inventory crash "
                                "recovered on its own in 7 seconds. No action needed."})
    assert out and out[0][1]["title"] == "Recovered on its own" and "No action needed" in out[0][1]["body"]
    fl = Fleet(BrainDB(str(tmp_path / "s.db")))
    iid = fl.db.create_incident("gateway: cpu", "sev2", ["gateway", "inventory"], 50)
    fl.route(iid, ["gateway", "inventory"], "gateway: cpu")
    fl.set_status(3, "investigating", iid)  # a consult shown as "Working on INC-n"
    assert fl.get(3)["current_incident"] == f"INC-{iid}"
    fl.close(iid)
    assert all(fl.get(t)["current_incident"] is None and fl.get(t)["status"] == "on_duty" for t in (2, 3))


def test_random_second_break_keeps_first(client):
    from sentinel import judge
    c = client
    seq = iter([[judge.normalise({"svc": s, "fault": f})] for s, f in
                (("inventory", "memory_leak"), ("payments", "latency"), ("orders", "error_burst"))])
    judge.BREAKER.pick = lambda busy: next(seq)
    try:
        a = c.post("/api/chaos/random", headers=J).json()
        b = c.post("/api/chaos/random", headers=J).json()
        assert b["cleared_previous"] == 0 and b["replaced"] == [] and b["concurrent"] == 2
        live = {x["id"] for x in c.get("/api/chaos/active").json()["active"]}
        assert {a["id"], b["id"]} <= live
        d = c.post("/api/chaos/random", headers=J).json()  # third: the oldest is replaced and reported
        assert d["cleared_previous"] == 1 and d["replaced"][0]["id"] == a["id"]
        assert "replaced" in d["replaced_label"] and d["concurrent"] == 2
    finally:
        del judge.BREAKER.pick


def test_reconcile_keeps_entry_when_clear_not_confirmed(client, monkeypatch):
    import sentinel.api as api
    from sentinel import judge
    c = client
    r = c.post("/api/chaos", headers=J, json={"service": "inventory", "fault": "memory_leak"})
    assert r.status_code == 200, r.text
    iid = r.json()["id"]
    monkeypatch.setattr(judge, "reconcile_plan", lambda db: [(dict(judge.active(db)[0]), "resolved", 1)]
                        if judge.active(db) else [])

    async def unreachable(method, path, json=None):
        return 200, {"ok": True, "detail": {"inventory": "unreachable"}}
    monkeypatch.setattr(api, "_chaos_call", unreachable)
    import asyncio
    assert asyncio.run(api.chaos_reconcile()) == 0
    assert iid in {x["id"] for x in c.get("/api/chaos/active").json()["items"]}

    async def ok(method, path, json=None):
        return 200, {"ok": True, "detail": {"inventory": "cleared"}}
    monkeypatch.setattr(api, "_chaos_call", ok)
    assert asyncio.run(api.chaos_reconcile()) == 1


def test_ui_stub_routes(client):
    c = client
    me = c.get("/api/me").json()
    assert me["role"] and "open" in me
    cs = c.get("/api/connectors").json()["connectors"]  # real connectors; never "connected" without env + health
    assert {x["name"] for x in cs} == {"github", "gmail", "drive"}
    assert all(x["connected"] is False or x["state"] == "connected" for x in cs)
    assert isinstance(c.get("/api/models").json()["models"], list)


def test_incident_owner_uses_friendly_name():
    from sentinel.teammates import public_ref
    r = public_ref({"id": 3, "slug": "db-guardian", "name": "Database Guardian", "display_name": "Database Guardian"})
    assert r["name"] == "Database Guardian" and r["fleet_name"] == "Database Guardian"
    assert public_ref(None) is None


def test_breaker_approval_fault_closes_each_round():
    import random
    from sentinel import judge
    for seed in range(20):
        b = judge.RandomBreaker(random.Random(seed), p_compound=0.3, p_custom=0.3)
        assert b.approval_svcs == {"dbproxy"}
        bag_picks = 0
        for _ in range(60):
            out = b.pick()
            gated = [i for i in out if i["fault"] != "custom" and b.needs_approval(i["fault"])]
            if gated:
                assert len(out) == 1 and bag_picks == len(judge.FAULT_IDS) - 1, (seed, bag_picks)
                bag_picks = 0
                continue
            for i in out:
                assert judge.target_of(i["svc"], i["fault"]) not in b.approval_svcs  # self-healing slots only
                if i["fault"] != "custom":
                    bag_picks += 1
