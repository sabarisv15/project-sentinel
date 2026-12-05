"""Teammate onboarding interview: inference, thresholds, question flow, confirm, API."""
from __future__ import annotations

import os
import time

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import onboarding as ob  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402


def test_infer_checkout_maps_to_orders_payments_and_deps():
    primary, scope, matched = ob.infer_services("Keep checkout fast and reliable")
    assert matched and {"orders", "payments"} <= set(primary)
    assert {"orders", "payments", "inventory", "dbproxy"} == set(scope)
    _, scope, _ = ob.infer_services("watch payments")
    assert scope == ["payments", "dbproxy"]
    _, scope, matched = ob.infer_services("keep things healthy")
    assert not matched and "gateway" in scope


def test_thresholds_from_baseline(tmp_path):
    db = BrainDB(str(tmp_path / "b.db"))
    now = time.time()
    for i in range(20):
        db.x("INSERT INTO metrics(ts,svc,name,value) VALUES (?,?,?,?)", (now - i, "payments", "latency_p95_ms", 120.0))
    t = ob.propose_thresholds(["payments", "dbproxy"], db)
    assert t["payments"]["p95_ms"] == 300 and "observed" in t["payments"]["why"]
    assert "assumed" in t["dbproxy"]["why"] and t["dbproxy"]["p95_ms"] % 10 == 0


def test_interview_flow_and_confirm():
    s = ob.start("Own payments reliability", use_llm=False)
    assert s["done"] is False and 1 <= len(s["questions"]) <= 2
    assert s["inferred"]["services"] == ["payments", "dbproxy"]
    assert s["inferred"]["deps"] == [{"from": "payments", "to": "dbproxy"}]
    q = s["questions"][0]
    assert q["id"] == "scope" and q["why"] and q["suggestions"]
    created = []
    import pytest
    with pytest.raises(RuntimeError):
        ob.confirm(s["sid"], create=created.append)
    answers = {"scope": "accept", "thresholds": "payments 500 ms", "autonomy": "auto: restart; human: rollback, isolate",
               "escalation": "#payments-oncall", "hours": "maintenance Sun 02:00-04:00 UTC", "signals": "add deploy",
               "runbook": "restart before rollback", "schedule": "every 5 min"}
    for _ in range(10):
        if s["done"]:
            break
        s = ob.answer(s["sid"], s["questions"][0]["id"], answers[s["questions"][0]["id"]], use_llm=False)
    assert s["done"] and s["questions"] == []
    sm = s["summary"]
    assert sm["thresholds"]["payments"]["p95_ms"] == 500 and "why" in sm["thresholds"]["payments"]
    assert sm["auto_heal"] == ["restart"] and "rollback" in sm["critical_requires_human"]
    assert "deploy" in sm["signals"] and "#payments-oncall" in sm["instructions"]
    r = ob.confirm(s["sid"], create=lambda b: {"id": 9, **b})
    assert r["ok"] and r["teammate"]["scope"]["services"] == ["payments", "dbproxy"]
    assert r["teammate"]["schedule"] == [{"job": "baseline_sweep", "every_s": 300}]


def test_skips_inferable_questions_and_scope_edit():
    s = ob.start("payments latency under 400 ms, page @alice, daily digest", use_llm=False)
    sess = ob.get(s["sid"])
    assert "thresholds" not in sess["needed"] and "escalation" not in sess["needed"]
    assert "signals" not in sess["needed"] and "schedule" not in sess["needed"]
    s = ob.answer(s["sid"], "scope", "exclude dbproxy", use_llm=False)
    assert s["draft"]["scope"]["services"] == ["payments"] and "dbproxy" not in s["draft"]["thresholds"]


def test_api_onboarding(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    from fastapi.testclient import TestClient
    import sentinel.api as api
    api.ENGINE = None
    h = {"X-Sentinel-Token": "s3cret"}
    with TestClient(api.app) as c:
        assert c.post("/api/teammates/onboard", json={"goal": "checkout"}).status_code == 401
        assert c.post("/api/teammates/onboard", headers=h, json={"goal": ""}).status_code == 422
        s = c.post("/api/teammates/onboard", headers=h, json={"goal": "Guard checkout"}).json()
        assert s["reasoning"] and s["inferred"]["thresholds"] and s["draft"]["name"]
        sid = s["sid"]
        assert c.post(f"/api/teammates/onboard/{sid}/confirm", headers=h).status_code == 409
        while not s["done"]:
            s = c.post(f"/api/teammates/onboard/{sid}/answer", headers=h,
                       json={"question_id": s["questions"][0]["id"], "answer": "accept"}).json()
        assert s["summary"]["critical_requires_human"]
        assert c.get(f"/api/teammates/onboard/{sid}").json()["done"]
        r = c.post(f"/api/teammates/onboard/{sid}/confirm", headers=h)
        assert r.status_code == 200 and r.json()["teammate"]["name"]
        tid = r.json()["teammate"]["id"]
        t = c.get(f"/api/teammates/{tid}").json()  # persisted in the fleet registry, on duty, swept
        assert t["status"] == "on_duty" and t["name"] == r.json()["teammate"]["name"]
        assert any(a["kind"] == "sweep" for a in t.get("activity", []))  # first sweep ran at once
        assert c.post("/api/teammates/onboard/nope/answer", headers=h,
                      json={"question_id": "scope", "answer": "x"}).status_code == 404


def test_autonomy_lists_follow_live_policy_tiers(monkeypatch):
    from sentinel.safeguards import load_policy
    auto, human = ob.default_autonomy(["payments", "dbproxy"])
    a, h = " | ".join(auto), " | ".join(human)
    # owner policy: rollback/isolate are MEDIUM -> auto in autonomous mode, not "needs a human"
    assert "rollback (payments)" in auto and "isolate (payments)" in auto
    assert not any(x.startswith(("rollback", "isolate")) for x in human)
    # new catalog actions relevant to the scope are auto-heal; dbproxy-only ones only on dbproxy
    assert "resize_pool (dbproxy)" in auto and "set_config (dbproxy)" in auto
    assert "shed_load (payments)" in a and "circuit_break (payments)" in a and "remediation_plan" not in a
    # restarting the stateful dbproxy stays critical; exempt actions do not
    db_line = next(x for x in human if x.startswith("dbproxy"))
    assert "restart" in db_line and "resize_pool" not in db_line and "set_config" not in db_line
    assert any("scale above 4" in x for x in human) and "confidence" in h
    # the tiers are live: tightening the policy moves actions to the human list
    monkeypatch.setenv("SENTINEL_AUTO_RISKS", "low")
    auto, human = ob.default_autonomy(["payments"], policy=load_policy())
    assert "rollback (payments)" in human and "rollback (payments)" not in auto
    monkeypatch.setenv("SENTINEL_RISK_RESTART", "critical")
    _, human = ob.default_autonomy(["payments"], policy=load_policy())
    assert "restart (payments)" in human
    s = ob.start("watch payments", use_llm=False)
    assert "rollback (payments)" in s["draft"]["critical_requires_human"]


def test_review_everything_answer_is_not_autonomous():
    from sentinel import onboarding as ob
    from sentinel.topology import TOPOLOGY
    for ans in ("review everything", "ask me before you do anything", "I want to approve everything",
                "everything needs approval"):
        s = ob.start("watch inventory", use_llm=False)
        st = ob._SESSIONS[s["sid"]]
        ob._apply(st, "autonomy", ans, TOPOLOGY)
        assert st["draft"]["autonomy"] == "recommend" and st["draft"]["auto_heal"] == [], ans
