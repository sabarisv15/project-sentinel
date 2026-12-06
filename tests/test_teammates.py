"""Fleet of ArcMate teammates: registry, routing, stats, proactive sweep, API."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.teammates import Fleet  # noqa: E402


@pytest.fixture
def fleet(tmp_path):
    return Fleet(BrainDB(str(tmp_path / "f.db")))


def by_name(fl, name):
    return next(t for t in fl.list() if t["name"] == name)


def test_seed_five_once(fleet):
    names = [t["name"] for t in fleet.list()]
    assert names == ["Payments On-call", "Edge & Orders Guardian", "Database Guardian", "Release Guard",
                     "Cost & Capacity Analyst"]
    assert by_name(fleet, "Cost & Capacity Analyst")["autonomy"] == "recommend"
    assert all(t["status"] == "on_duty" for t in fleet.list())
    Fleet(fleet.db)  # restart: no reseed
    assert len(fleet.list()) == 5


def test_routing_owner_consults_and_stats(fleet):
    db = fleet.db
    iid = db.create_incident("payments: down", "sev1", ["payments", "orders", "gateway"], 90)
    asg = fleet.route(iid, ["payments", "orders", "gateway"], "payments: down")
    assert asg["owner"]["name"] == "Payments On-call"
    assert [c["name"] for c in asg["consults"]] == ["Edge & Orders Guardian"]
    texts = [t["text"] for t in db.timeline(iid)]
    # the timeline uses the same friendly names as the UI and the chaos response
    assert "assigned to Payments On-call" in texts and "consulting Edge & Orders Guardian" in texts
    owner = by_name(fleet, "Payments On-call")
    assert owner["status"] == "investigating" and owner["current_incident_id"] == iid
    db.create_action(iid, "restart", "payments", {}, "pending_approval", "medium")
    fleet.waiting(iid, True)  # policy #17: only critical actions put a teammate in waiting_on_you
    assert by_name(fleet, "Payments On-call")["status"] == "investigating"
    db.create_action(iid, "rollback", "payments", {}, "pending_approval", "critical")
    fleet.waiting(iid, True)
    assert by_name(fleet, "Payments On-call")["status"] == "waiting_on_you"
    assert fleet.summary()["waiting_on_you"] == 1
    db.update_incident(iid, status="resolved", closed_ts=time.time())
    fleet.close(iid, "success")
    owner = by_name(fleet, "Payments On-call")
    assert owner["status"] == "on_duty"
    assert owner["stats"]["incidents_handled"] == 1 and owner["stats"]["auto_resolved"] == 1
    assert owner["stats"]["success_rate"] == 1.0 and owner["stats"]["spend_usd"] > 0
    assert fleet.summary()["auto_resolved_today"] == 1
    assert fleet.incidents(owner["id"])[0]["role"] == "owner"


def test_routing_db_and_paused_skip(fleet):
    db = fleet.db
    iid = db.create_incident("dbproxy: pool", "sev2", ["dbproxy", "payments"], 50)
    assert fleet.route(iid, ["dbproxy", "payments"], "dbproxy pool saturation")["owner"]["name"] == "Database Guardian"
    dg = by_name(fleet, "Database Guardian")
    fleet.pause(dg["id"])
    iid2 = db.create_incident("inventory: latency", "sev3", ["inventory"], 10)
    owner = fleet.route(iid2, ["inventory"], "inventory latency p95")["owner"]
    assert owner is None or owner["name"] != "Database Guardian"
    iid3 = db.create_incident("orders: bad deploy", "sev2", ["orders"], 10)
    fleet.pause(by_name(fleet, "Edge & Orders Guardian")["id"])
    assert fleet.route(iid3, ["orders"], "orders version deploy errors")["owner"]["name"] == "Release Guard"


def test_sweep_and_schedule(fleet):
    db = fleet.db
    now = time.time()
    for i in range(10):
        db.add_metric("payments", "rss_mb", 100 + i * 20, now - 300 + i * 30)
    db.add_metric("payments", "latency_p95_ms", 900, now)
    db.add_metric("payments", "error_rate", 0.1, now)
    tid = by_name(fleet, "Payments On-call")["id"]
    findings = fleet.sweep(tid, now)
    assert {"p95_ms", "error_rate", "rss_slope"} <= {k for f in findings for k in f}
    kinds = [a["kind"] for a in fleet.activity(tid)]
    assert kinds[0] == "sweep" and "insight" in kinds
    assert fleet.tick(now) == 4  # seeded teammates are due; the one just swept is not
    assert fleet.tick(now + 1) == 0


def test_create_validate_update(fleet):
    with pytest.raises(ValueError):
        fleet.create({"name": ""})
    with pytest.raises(ValueError):
        fleet.create({"name": "x", "scope": {"services": ["nope"]}})
    t = fleet.create({"name": "Inventory Watch", "scope": {"services": ["inventory"], "signals": ["latency"]}})
    assert t["status"] == "on_duty"
    assert fleet.activity(t["id"])[0]["kind"] == "sweep"
    t = fleet.update(t["id"], {"autonomy": "recommend", "enabled": False})
    assert t["autonomy"] == "recommend" and t["status"] == "paused"
    assert fleet.delete(t["id"]) and fleet.get(t["id"]) is None


def test_message_uses_teammate_session(fleet):
    seen = {}

    def ask(q, sid):
        seen["q"], seen["sid"] = q, sid
        return {"answer": "fine", "evidence": ["x"], "source": "arcmate"}

    fleet.ask_fn = ask
    r = fleet.message(1, "how is payments?")
    assert r["answer"] == "fine" and r["session"] == "tm-1" and seen["sid"] == "tm-1"
    assert "Payments On-call" in seen["q"] and "payments" in seen["q"]


def test_api(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    monkeypatch.setenv("SENTINEL_TEAMMATE_ARCMATE", "0")
    from fastapi.testclient import TestClient
    import sentinel.api as api
    api.ENGINE = None
    h = {"X-Sentinel-Token": "s3cret"}
    with TestClient(api.app) as c:
        assert len(c.get("/api/teammates").json()) == 5
        assert c.post("/api/teammates", json={"name": "A"}).status_code == 401
        assert c.post("/api/teammates", json={"name": ""}, headers=h).status_code == 422
        t = c.post("/api/teammates", json={"name": "A", "scope": {"services": ["orders"]}}, headers=h).json()
        assert t["status"] == "on_duty"
        d = c.get(f"/api/teammates/{t['id']}").json()
        assert d["activity"] and d["incidents"] == []
        assert c.patch(f"/api/teammates/{t['id']}", json={"role": "r"}, headers=h).json()["role"] == "r"
        assert c.post(f"/api/teammates/{t['id']}/pause", headers=h).json()["status"] == "paused"
        assert c.get("/api/fleet/summary").json()["paused"] == 1
        assert c.post(f"/api/teammates/{t['id']}/resume", headers=h).json()["status"] == "on_duty"
        assert c.get(f"/api/teammates/{t['id']}/activity").json()
        m = c.post("/api/teammates/1/message", json={"text": "status?"}, headers=h).json()
        assert "arcmate unavailable" in m["source"] and m["teammate_id"] == 1
        eng = api.engine()
        iid = eng.db.create_incident("payments: down", "sev1", ["payments"], 90)
        eng.fleet.route(iid, ["payments"], "payments: down")
        inc = c.get(f"/api/incidents/{iid}").json()
        assert inc["assignment"]["owner"]["name"] == "Payments On-call"
        assert inc["owner_teammate"]["id"] == 1 and inc["owner_teammate"]["slug"] == "payments-oncall"
        assert isinstance(inc["consulted_teammates"], list)
        assert c.get("/api/incidents").json()[0]["owner_teammate"]["id"] == 1
        s = c.get("/api/fleet/summary").json()
        assert s["investigating"] == 1 and s["total"] == 6
        assert c.delete(f"/api/teammates/{t['id']}", headers=h).json()["ok"]
        assert c.get(f"/api/teammates/{t['id']}").status_code == 404


def test_consults_land_in_timeline(fleet):
    db = fleet.db
    iid = db.create_incident("payments: down", "sev1", ["payments", "orders", "dbproxy"], 90)
    fleet.route(iid, ["payments", "orders", "dbproxy"], "payments: down")
    seen = []
    fleet.consult_fn = lambda q, sid: seen.append(sid) or {"answer": f"seen from {sid}", "source": "arcmate"}
    for r in fleet.consult(iid, "payments: down", arcmate=True):
        r["thread"].join(5)
    assert sorted(seen) == ["work-tm-2", "work-tm-3"]
    replies = [t for t in db.timeline(iid) if t["kind"] == "consult_reply"]
    assert len(replies) == 2 and all("seen from work-tm-" in t["text"] for t in replies)
    iid2 = db.create_incident("orders: errors", "sev2", ["orders", "payments"], 50)
    fleet.route(iid2, ["orders", "payments"], "orders errors")
    fleet.consult(iid2, "orders errors", arcmate=False)
    texts = [t["text"] for t in db.timeline(iid2) if t["kind"] == "consult_reply"]
    assert texts and "ArcMate unavailable" in texts[0] and texts[0].startswith("Payments On-call")


def test_engine_investigation_uses_owner_session(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_AGENT_BACKEND", "arcmate")
    from sentinel.agents import arcmate_backend
    from sentinel.engine import Engine
    calls = {}

    def fake(iid, ctx, timeout_s=None, on_event=None, session_id=None, brief_prefix=""):
        calls.update(session_id=session_id, brief=brief_prefix)
        return None  # -> builtin fallback

    monkeypatch.setattr(arcmate_backend, "investigate_incident", fake)
    eng = Engine(db=BrainDB(str(tmp_path / "e.db")))
    iid = eng.db.create_incident("payments: down", "sev1", ["payments"], 90)
    eng.fleet.route(iid, ["payments"], "payments: down")
    from sentinel.agents.blackboard import IncidentBoard
    b = IncidentBoard(iid, 1, time.time(), services=["payments"], severity="sev1")
    eng.board.boards[iid] = b
    try:
        eng._job_investigate(b)
    except Exception:
        pass
    assert calls["session_id"] == "work-tm-1" and "Payments On-call" in calls["brief"] and "payments" in calls["brief"]


def test_onboarding_adapter_persists(tmp_path):
    import sentinel.teammates as tm
    from sentinel import onboarding
    fl = Fleet(BrainDB(str(tmp_path / "o.db")), register=True)
    body = {"name": "Checkout Guard", "role": "guards checkout", "created_by": "onboarding",
            "scope": {"services": ["orders", "payments"], "signals": ["latency"]}, "autonomy": "autonomous",
            "schedule": [{"job": "baseline_sweep", "every_s": 300}], "instructions": "x",
            "critical_requires_human": ["rollback"], "onboarding_sid": "ob-1"}
    t = onboarding._registry_create(body, None)
    assert tm.get_registry() is fl and isinstance(t["id"], int) and t.get("registry") != "local"
    assert fl.get(t["id"])["meta"]["critical_requires_human"] == ["rollback"]
    assert fl.activity(t["id"])[0]["kind"] == "sweep"


def test_api_onboarding_confirm_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "ob.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    from fastapi.testclient import TestClient
    import sentinel.api as api
    api.ENGINE = None
    h = {"X-Sentinel-Token": "s3cret"}
    with TestClient(api.app) as c:
        s = c.post("/api/teammates/onboard", headers=h, json={"goal": "Guard checkout"}).json()
        while not s["done"]:
            s = c.post(f"/api/teammates/onboard/{s['sid']}/answer", headers=h,
                       json={"question_id": s["questions"][0]["id"], "answer": "accept"}).json()
        t = c.post(f"/api/teammates/onboard/{s['sid']}/confirm", headers=h).json()["teammate"]
        assert isinstance(t["id"], int)
        d = c.get(f"/api/teammates/{t['id']}").json()
        assert d["name"] == t["name"] and any(a["kind"] == "sweep" for a in d["activity"])
        assert len(c.get("/api/teammates").json()) == 6


def test_signal_only_teammate_consulted_on_matching_signal(fleet):
    db = fleet.db
    iid = db.create_incident("gateway: bad deploy", "sev1", ["gateway"], 89)
    asg = fleet.route(iid, ["gateway"], "gateway: bad deploy")
    assert asg["owner"]["name"] == "Edge & Orders Guardian"
    assert [c["name"] for c in asg["consults"]] == ["Release Guard"]
    iid2 = db.create_incident("payments: down", "sev1", ["payments"], 90)
    assert fleet.route(iid2, ["payments"], "payments: down")["consults"] == []


def test_ask_locks_are_per_session():
    from sentinel.agents import arcmate_backend as ab
    a, b = ab._session_lock("tm-4"), ab._session_lock("sentinel-ops-chat")
    assert a is not b and a is ab._session_lock("tm-4")
    with a:
        assert b.acquire(timeout=0.1)
        b.release()


def test_add_consults_after_scope_or_rca_grows(fleet):
    db = fleet.db
    iid = db.create_incident("gateway: down", "sev1", ["gateway"], 89)
    assert fleet.route(iid, ["gateway"], "gateway: down")["consults"] == []
    seen = []
    fleet.consult_fn = lambda q, sid: seen.append(sid) or {"answer": "deploy 2.3.2 is new", "source": "arcmate"}
    for r in fleet.add_consults(iid, ["gateway"], "gateway: bad deploy", [{"metric": "bad_deploy"}]):
        r["thread"].join(5)
    assert seen == ["work-tm-4"]
    assert fleet.add_consults(iid, ["gateway"], "gateway: bad deploy") == []  # idempotent
    for r in fleet.add_consults(iid, ["gateway", "dbproxy"], "gateway: bad deploy"):
        r["thread"].join(5)
    assert seen == ["work-tm-4", "work-tm-3"]
    names = [c["name"] for c in fleet.assignment(iid)["consults"]]
    assert names == ["Release Guard", "Database Guardian"]
    assert len([t for t in db.timeline(iid) if t["kind"] == "consult_reply"]) == 2


def test_bad_deploy_root_owner_leads_release_guard_consulted(fleet):
    db = fleet.db
    # symptoms first show on gateway; RCA finds a bad deploy on payments
    iid = db.create_incident("gateway: errors", "sev2", ["gateway", "orders", "payments"], 60)
    assert fleet.route(iid, ["gateway", "orders", "payments"], "gateway: error rate")["owner"]["slug"] == "edge-orders"
    a = fleet.on_rca(iid, {"root_cause_service": "payments", "fault": "bad_deploy"})
    assert a["owner"]["slug"] == "payments-oncall"
    assert {"edge-orders", "release-guard"} <= {c["slug"] for c in a["consults"]}
    # Release Guard was actually consulted (builtin reply here), not just listed
    assert any(t["kind"] == "consult_reply" and t["text"].startswith("Release Guard") for t in db.timeline(iid))
    assert len(fleet.on_rca(iid, {"root_cause_service": "payments", "fault": "bad_deploy"})["consults"]) == \
        len(a["consults"])  # idempotent
    assert by_name(fleet, "Edge & Orders Guardian")["status"] == "on_duty"
    assert by_name(fleet, "Payments On-call")["status"] == "investigating"


@pytest.mark.parametrize("svc,slug", [("payments", "payments-oncall"), ("gateway", "edge-orders"),
                                      ("orders", "edge-orders"), ("dbproxy", "db-guardian"),
                                      ("inventory", "db-guardian")])
def test_owner_by_service(fleet, svc, slug):
    iid = fleet.db.create_incident(f"{svc}: latency", "sev3", [svc], 10)
    assert fleet.route(iid, [svc], f"{svc}: latency p95")["owner"]["slug"] == slug


class _Bus:
    def __init__(self):
        self.events = []

    def publish(self, kind, data):
        self.events.append((kind, data))


def test_rediagnosis_goes_to_owner_session_and_events_carry_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_AGENT_BACKEND", "arcmate")
    from sentinel.agents import arcmate_backend
    from sentinel.agents.blackboard import IncidentBoard
    from sentinel.engine import Engine
    calls = []

    def fake(iid, ctx, timeout_s=None, on_event=None, session_id=None, brief_prefix="", require_new=False):
        calls.append({"session_id": session_id, "brief": brief_prefix, "require_new": require_new})
        return {"root_cause_service": "payments", "fault": "bad_deploy", "confidence": 0.9, "summary": "revised",
                "evidence": [{"metric": "error_rate", "value": 0.4}], "source": "arcmate"}

    monkeypatch.setattr(arcmate_backend, "investigate_incident", fake)
    bus = _Bus()
    eng = Engine(db=BrainDB(str(tmp_path / "r.db")), bus=bus)
    iid = eng.db.create_incident("gateway: errors", "sev2", ["gateway", "payments"], 60)
    eng.fleet.route(iid, ["gateway", "payments"], "gateway errors")
    b = IncidentBoard(iid, 1, time.time(), services=["gateway", "payments"], severity="sev2")
    b.rca = {"root_cause_service": "gateway", "fault": "crash", "confidence": 0.7, "source": "arcmate"}
    eng.board.boards[iid] = b
    eng.validate_rca = lambda rca, ctx=None: rca
    try:
        eng._job_rediagnose(b)
    except Exception:
        pass
    assert calls and calls[0]["session_id"] == "work-tm-2" and calls[0]["require_new"]
    assert "RE-DIAGNOSIS" in calls[0]["brief"]
    assert (eng.db.get_incident(iid)["rca"] or {}).get("source") == "arcmate"
    inc_events = [d for k, d in bus.events if k == "incident" and "owner_teammate" in d]
    assert inc_events and inc_events[-1]["owner_teammate"]["slug"] == "payments-oncall"
