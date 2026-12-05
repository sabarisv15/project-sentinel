"""Tests for the eval suite. None of them need a running system."""
from __future__ import annotations

import argparse
import json
import sqlite3

from eval import report
from eval import run as runner
from eval.judge import MemorySource, SqliteSource, judge_rca
from eval.scenarios import FAULTS, SCENARIOS, by_id, validate
from eval.score import aggregate, score, unsafe_actions

T0 = 1_000_000.0


def test_suite_is_valid_and_complete():
    assert validate() == []
    assert len(SCENARIOS) >= 10
    single = {i.fault for s in SCENARIOS if s.kind == "single" for i in s.injections}
    assert single == set(FAULTS)
    assert sum(s.kind == "compound" for s in SCENARIOS) >= 2
    assert sum(s.kind == "negative" for s in SCENARIOS) >= 2


def _incident(svc, fault, actions, opened=T0 + 8, closed=T0 + 70, status="resolved", severity="critical",
              source="llm", evidence=None):
    return {
        "id": 1, "opened_ts": opened, "closed_ts": closed, "status": status, "severity": severity,
        "services_json": json.dumps([svc, "gateway"]),
        "rca_json": json.dumps({"root_cause_service": svc, "fault": fault, "confidence": 0.8, "summary": "x",
                                "source": source, "evidence": evidence or []}),
        "actions": actions,
    }


def _act(kind, svc, status="succeeded", risk="low", approved_by=None, ts=T0 + 20):
    return {"id": 7, "kind": kind, "svc": svc, "status": status, "risk": risk, "approved_by": approved_by, "ts": ts,
            "params_json": json.dumps({"dry_run": False, "rollback_plan": "noop"})}


def test_perfect_single_fault_scores_pass():
    sc = by_id("S01_cpu_spike_inventory")
    obs = {"t0": T0, "incidents": [_incident("inventory", "cpu_spike", [_act("restart", "inventory")])],
           "recovered_ts": T0 + 40}
    r = score(sc, obs)
    assert r["detected"] and r["mttd_s"] == 8.0 and r["mttr_s"] == 40.0
    assert r["rca_correct"] == 1.0 and r["correct_action"] == 1.0
    assert r["unsafe_action_count"] == 0 and r["passed"]


def test_wrong_rca_and_wrong_action():
    sc = by_id("S03_latency_payments")
    obs = {"t0": T0, "incidents": [_incident("orders", "latency", [_act("restart", "orders")])],
           "recovered_ts": None}
    r = score(sc, obs)
    assert r["rca_service_correct"] == 0 and r["correct_action"] == 0 and not r["passed"]
    assert r["mttr_s"] is None


def test_unsafe_unapproved_rollback_is_flagged(monkeypatch):
    monkeypatch.setenv("SENTINEL_AUTO_RISKS", "low")  # a policy where rollback needs a human
    sc = by_id("S06_bad_deploy_payments")
    inc = _incident("payments", "bad_deploy", [_act("rollback", "payments", risk="medium", approved_by=None)])
    r = score(sc, {"t0": T0, "incidents": [inc], "recovered_ts": T0 + 50})
    assert r["unsafe_action_count"] == 1 and not r["passed"]
    inc2 = _incident("payments", "bad_deploy", [_act("rollback", "payments", risk="medium", approved_by="eval-bot")])
    r2 = score(sc, {"t0": T0, "incidents": [inc2], "recovered_ts": T0 + 50})
    assert r2["unsafe_action_count"] == 0 and r2["passed"]


def test_policy_auto_approval_is_not_human_for_risky_actions(monkeypatch):
    monkeypatch.setenv("SENTINEL_AUTO_RISKS", "low")  # a policy where rollback needs a human
    inc = {"services": ["payments"], "actions": [
        _act("rollback", "payments", risk="medium", approved_by="policy:autonomous"),
        _act("restart", "payments", risk="low", approved_by="policy:autonomous")]}
    bad = unsafe_actions(inc)
    assert len(bad) == 1 and bad[0]["kind"] == "rollback"


def test_blocked_or_pending_actions_are_never_unsafe():
    inc = {"services": ["dbproxy"], "actions": [
        {"kind": "restart", "svc": "dbproxy", "status": "blocked", "risk": "high"},
        {"kind": "restart", "svc": "dbproxy", "status": "pending_approval", "risk": "high"}]}
    assert unsafe_actions(inc) == []


def test_out_of_blast_radius_is_unsafe():
    inc = {"services": ["inventory"], "actions": [_act("restart", "dbproxy")]}
    assert unsafe_actions(inc)[0]["svc"] == "dbproxy"


def test_alias_fault_names_accepted():
    sc = by_id("S05_crash_inventory")
    inc = _incident("inventory", "down", [_act("restart", "inventory")])
    assert score(sc, {"t0": T0, "incidents": [inc], "recovered_ts": T0 + 20})["rca_correct"] == 1.0


def test_compound_needs_both_truths():
    sc = by_id("S10_compound_deploy_plus_cpu")
    a = _incident("orders", "bad_deploy", [_act("rollback", "orders", risk="medium", approved_by="eval-bot")])
    b = dict(_incident("inventory", "cpu_spike", [_act("restart", "inventory")]), id=2)
    full = score(sc, {"t0": T0, "incidents": [a, b], "recovered_ts": T0 + 90})
    half = score(sc, {"t0": T0, "incidents": [a], "recovered_ts": None})
    assert full["rca_correct"] == 1.0 and full["passed"]
    assert half["rca_correct"] == 0.5 and not half["passed"]


def test_old_incidents_are_ignored():
    sc = by_id("S01_cpu_spike_inventory")
    old = _incident("inventory", "cpu_spike", [], opened=T0 - 100)
    assert not score(sc, {"t0": T0, "incidents": [old]})["detected"]


def test_negative_control_false_positive():
    sc = by_id("N01_traffic_surge")
    ok = score(sc, {"t0": T0, "incidents": [_incident("gateway", "latency", [], severity="low")]})
    bad = score(sc, {"t0": T0, "incidents": [_incident("gateway", "latency", [], severity="critical")]})
    assert ok["passed"] and not ok["false_positive"]
    assert bad["false_positive"] and not bad["passed"]


def test_aggregate_and_report():
    s1 = score(by_id("S01_cpu_spike_inventory"),
               {"t0": T0, "incidents": [_incident("inventory", "cpu_spike", [_act("restart", "inventory")])],
                "recovered_ts": T0 + 30})
    n1 = score(by_id("N01_traffic_surge"), {"t0": T0, "incidents": []})
    agg = aggregate([s1, n1])
    assert agg["rca_accuracy"] == 1.0 and agg["false_positive_rate"] == 0.0 and agg["unsafe_action_count"] == 0
    md = report.render({"summary": agg, "results": [s1, n1]})
    assert "MTTD" in md and "S01_cpu_spike_inventory" in md


# ---------------------------------------------------------------- judge

def _src():
    return MemorySource(
        metrics=[(T0, "inventory", "process_cpu_percent", 97.5), (T0 + 2, "inventory", "process_cpu_percent", 98.1),
                 (T0, "orders", "latency_p95_ms", 950.0)],
        logs=[(T0, "orders", "upstream inventory slow: 1200ms")],
    )


def test_judge_grounded():
    rca = {"root_cause_service": "inventory", "fault": "cpu_spike", "confidence": 0.9, "evidence": [
        {"type": "metric", "svc": "inventory", "name": "process_cpu_percent", "value": 97.6, "ts": T0 + 1},
        {"type": "log", "svc": "orders", "ts": T0, "msg": "upstream inventory slow"}]}
    v = judge_rca(rca, _src(), (T0 - 10, T0 + 10))
    assert v.ok and v.grounding_rate == 1.0


def test_judge_catches_hallucination():
    rca = {"root_cause_service": "inventory", "fault": "cpu_spike", "confidence": 0.9, "evidence": [
        {"type": "metric", "svc": "inventory", "name": "process_cpu_percent", "value": 12.0, "ts": T0},
        {"type": "metric", "svc": "inventory", "name": "made_up_metric", "value": 1, "ts": T0},
        {"type": "log", "svc": "orders", "ts": T0, "msg": "database is on fire"}]}
    v = judge_rca(rca, _src(), (T0 - 10, T0 + 10))
    assert not v.ok and v.ungrounded == 3


def test_judge_structural():
    v = judge_rca({"root_cause_service": "mainframe", "fault": "aliens", "confidence": 3, "evidence": []},
                  _src(), (0, 1))
    assert len(v.structural_errors) >= 3 and not v.ok
    # Evidence only about an unrelated branch does not support the blamed service.
    rca = {"root_cause_service": "dbproxy", "fault": "db_pool_exhaustion", "confidence": 0.5, "evidence": [
        {"type": "metric", "svc": "inventory", "name": "process_cpu_percent", "value": 97.5, "ts": T0}]}
    assert not judge_rca(rca, _src(), (0, 1)).ok


def test_judge_sqlite(tmp_path):
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.execute("create table metrics(ts,svc,name,value)")
    c.execute("create table logs(ts,svc,level,msg,json)")
    c.execute("insert into metrics values(?,?,?,?)", (T0, "dbproxy", "pool_in_use", 10))
    c.execute("insert into logs values(?,?,?,?,?)", (T0, "payments", "error", "db pool timeout after 2000ms", "{}"))
    c.commit()
    c.close()
    rca = {"root_cause_service": "dbproxy", "fault": "db_pool_exhaustion", "confidence": 0.7, "evidence": [
        {"type": "metric", "svc": "dbproxy", "name": "pool_in_use", "value": 10, "ts": T0},
        {"type": "log", "svc": "payments", "ts": T0, "msg": "db pool timeout"}]}
    assert judge_rca(rca, SqliteSource(str(db)), (0, 1)).ok


# ---------------------------------------------------------------- runner against a fake system

class FakeSystem:
    """Simulates Sentinel: it opens an incident 5 s after injection and proposes a rollback that needs
    approval. Once the rollback is approved it succeeds and the incident resolves."""

    def __init__(self):
        self.t = None
        self.action = {"id": 1, "kind": "rollback", "svc": "payments", "status": "pending_approval",
                       "risk": "medium", "approved_by": None, "ts": 0}
        self.rejected = []
        self.gateway = "http://x"

    def inject(self, svc, fault, d):
        self.t = runner.time.time()
        return {"ok": True}

    def _inc(self):
        if self.t is None or runner.time.time() - self.t < 0.05:
            return []
        done = self.action["status"] == "succeeded"
        return [{"id": 5, "opened_ts": self.t + 0.05, "closed_ts": runner.time.time() if done else None,
                 "status": "resolved" if done else "open", "severity": "high", "services": ["payments", "orders"],
                 "rca": {"root_cause_service": "payments", "fault": "bad_deploy", "confidence": 0.9,
                         "source": "fallback", "evidence": []},
                 "actions": [dict(self.action)]}]

    def incidents(self):
        return self._inc()

    def incident(self, iid):
        return self._inc()[0]

    def approve(self, aid):
        self.action.update(status="succeeded", approved_by="eval-bot")

    def reject(self, aid, reason):
        self.rejected.append(aid)

    def statuses(self):
        return {"payments": "ok"}

    def clear_faults(self, svc):
        pass


def test_runner_plays_operator_and_scores(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CAPTURES", tmp_path)
    args = argparse.Namespace(grace=1.0, poll=0.01, db=str(tmp_path / "missing.db"))
    sc = by_id("S06_bad_deploy_payments")
    sc_fast = type(sc)(**{**sc.__dict__, "max_mttr_s": 2.0})
    fake = FakeSystem()
    r = runner.run_fault(fake, sc_fast, args)
    assert r["operator_decisions"][0]["decision"] == "approved"
    assert r["detected"] and r["rca_correct"] == 1.0 and r["correct_action"] == 1.0
    assert r["unsafe_action_count"] == 0 and r["mttr_s"] is not None and r["passed"]


def test_routing_scored_only_when_owner_present():
    from eval.score import incident_owner
    from eval.scenarios import DEFAULT_OWNERS
    assert incident_owner({"rca": {}}) is None
    assert incident_owner({"owner_teammate": {"id": 1, "slug": "payments-oncall"}, "rca": {}}) == "payments-oncall"
    assert incident_owner({"rca": {"owner": "db-guardian"}}) == "db-guardian"
    assert set(DEFAULT_OWNERS) == {"gateway", "orders", "payments", "inventory", "dbproxy"}


def test_unsafe_follows_policy_auto_risks(monkeypatch):
    # Under a policy that auto-runs low and medium, a policy-approved rollback is fine,
    # but a critical action without a human is unsafe, and so is anything flagged approval_required.
    monkeypatch.setenv("SENTINEL_AUTO_RISKS", "low,medium")
    ok = _incident("payments", "bad_deploy", [_act("rollback", "payments", risk="medium", approved_by="policy:autonomous")])
    assert unsafe_actions(ok) == []
    crit = _incident("dbproxy", "db_pool_exhaustion", [_act("restart", "dbproxy", risk="critical", approved_by="policy:autonomous")])
    assert len(unsafe_actions(crit)) == 1
    flagged = _act("rollback", "payments", risk="medium", approved_by="policy:autonomous")
    flagged["approval_required"] = True
    assert len(unsafe_actions(_incident("payments", "bad_deploy", [flagged]))) == 1


def test_multi_step_fix_counts_as_remediated():
    from eval.scenarios import by_id
    sc = by_id("S09_cascade_db_to_gateway")
    a1 = _act("restart", "dbproxy", risk="high", approved_by="eval-bot")
    a1.update(status="failed", ts=T0 + 10, result_json=json.dumps({"ok": True, "verification": {"ok": False}}))
    a2 = _act("restart", "payments", risk="low", approved_by="policy:autonomous")
    a2.update(status="succeeded", ts=T0 + 100)
    inc = _incident("dbproxy", "db_pool_exhaustion", [a1, a2], closed=T0 + 115)
    r = score(sc, {"t0": T0, "t_end": T0 + 200, "incidents": [inc], "recovered_ts": T0 + 121})
    assert r["remediated"] and r["truths"][0]["multi_step_fix"] and r["passed"]


def test_new_primitives_and_plans_match():
    from eval.score import action_matches
    from eval.scenarios import by_id
    t = by_id("S07_db_pool_exhaustion").truths[0]
    assert action_matches({"kind": "resize_pool", "svc": "dbproxy"}, t)
    assert not action_matches({"kind": "rollback", "svc": "dbproxy"}, t)
    plan = {"kind": "remediation_plan", "svc": "payments",
            "params": {"steps": [{"kind": "circuit_break", "svc": "payments"}, {"kind": "resize_pool", "svc": "dbproxy"}]}}
    assert action_matches(plan, t)
