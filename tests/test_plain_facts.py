"""Plain incident chat stays true to the facts: model rewrites are checked against the incident's structured facts
(service, fault, action, target, who approved, time to fix) and fall back to the template; the ArcMate never says it
approved anything; the owner's final reply is the incident's last event, carries structured data and attaches
incident-<N>-trajectory.md."""
import time

import pytest

from sentinel import plain


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    monkeypatch.setenv("ARCMATE_HOME", str(tmp_path / "arcmate"))
    from sentinel.brain_db import BrainDB
    from sentinel.teammates import Fleet
    plain._CACHE.clear()
    db = BrainDB(str(tmp_path / "f.db"))
    return db, Fleet(db), tmp_path


def _incident(db, title, svc, fault, kind, target, approved_by="policy:autonomous", dur=125):
    t0 = time.time() - 600
    iid = db.create_incident(title, "sev2", [svc], 50, ts=t0)
    db.add_timeline(iid, "detector", "detected", f"{title} detected", ts=t0)
    db.update_incident(iid, rca={"root_cause_service": svc, "fault": fault, "confidence": 0.9,
                                 "evidence": [{"ref": "m1", "text": f"{svc} p95 latency 2400ms"}]})
    db.add_timeline(iid, "rca", "rca", f"{svc} {fault}", [{"ref": "m1", "text": f"{svc} p95 latency 2400ms"}],
                    ts=t0 + 30)
    aid = db.create_action(iid, kind, target, {"reasons": ["low risk", "service in incident"],
                                               "approval_required": not approved_by.startswith("policy:")},
                           "approved", "low", ts=t0 + 40)
    db.update_action(aid, approved_by=approved_by)
    db.add_timeline(iid, "arcmate:/root", "action_proposed",
                    f"{kind} {target} proposed (risk=low) -> approved: low risk", {"action_id": aid}, ts=t0 + 40)
    db.update_action(aid, status="succeeded", result={"verification": {"ok": True, "detail": "3/3 healthy",
                                                                       "checks": [{"text": "p95 180ms ok"}]}})
    db.add_timeline(iid, "verifier", "verified", "Recovery verified", [{"text": "p95 180ms ok"}], ts=t0 + 100)
    db.update_incident(iid, status="resolved", closed_ts=t0 + dur)
    return iid, aid


def test_gateway_restart_claim_for_an_orders_fix_is_rejected(env, monkeypatch):
    db, _, _ = env
    iid, _ = _incident(db, "orders: latency", "orders", "latency", "restart", "orders")
    f = plain.facts(db, iid)
    bad = "The orders service was running slowly. I restarted the gateway to fix it."
    assert plain.check(bad, f, final=True)
    monkeypatch.setattr(plain, "_llm", lambda p, t, c: bad)
    out = plain.final_reply(db, iid, "resolved by restart orders")
    assert "gateway" not in out and "restarted orders" in out and "Fixed in 2 min 5 s" in out
    assert "no approval needed" in out


def test_crash_is_not_called_slowness(env, monkeypatch):
    db, _, _ = env
    iid, _ = _incident(db, "orders: crash", "orders", "crash", "restart", "orders")
    f = plain.facts(db, iid)
    assert plain.check("I restarted the orders service to fix its slowness.", f)
    assert not plain.check("Orders crashed. I restarted orders.", f, final=True)


def test_arcmate_never_approves_and_auto_fix_wording(env, monkeypatch):
    db, _, _ = env
    iid, aid = _incident(db, "payments bad deploy", "payments", "bad_deploy", "rollback", "payments")
    f = plain.facts(db, iid)
    assert plain.check("I approved a rollback of payments.", f)
    assert plain.check("I've signed off on the rollback.", {})
    ev = {"incident_id": iid, "actor": "arcmate:/root", "kind": "action_proposed",
          "text": f"rollback payments proposed (risk=low) -> approved: low risk", "evidence": {"action_id": aid}}
    title, body = plain.action_card(db, "action_proposed", ev["text"], ev["evidence"])
    assert title == "Auto-fix" and body == "I rolled back the bad release of payments (safe, no approval needed)."
    # the mirror never sends action steps through the model
    monkeypatch.setattr(plain, "_llm", lambda p, t, c: "Suggested fix: I approved a rollback.")
    from sentinel import arcnave
    m = arcnave.Mirror(db, post_fn=lambda a, e: (201, {}))
    out = m.translate(ev | {"ts": time.time()})
    cards = [e for _, e in out if e.get("kind") == "incident_step"]
    assert cards and all("approved" not in e["body"].lower() for e in cards)


def test_human_approval_is_named_and_auto_wording_rejected(env):
    db, _, _ = env
    iid, _ = _incident(db, "payments bad deploy", "payments", "bad_deploy", "rollback", "payments",
                       approved_by="Sabari")
    f = plain.facts(db, iid)
    assert f["approved_by"] == "Sabari"
    assert plain.check("I rolled back payments automatically.", f, final=True)
    out = plain.template(db, iid)
    assert "after Sabari's OK" in out and "no approval needed" not in out
    assert not plain.check(out, f, final=True)


def test_wrong_duration_is_rejected(env):
    db, _, _ = env
    iid, _ = _incident(db, "orders: latency", "orders", "latency", "restart", "orders")
    f = plain.facts(db, iid)
    assert plain.check("I restarted orders. Fixed in 10 minutes.", f, final=True)
    assert not plain.check("I restarted orders. Fixed in 2 min 5 s.", f, final=True)
    assert plain.check("I restarted orders. Fixed in 3 min 37 s.", f, final=True)
    assert plain.dur_words(217) == "3 min 37 s" and plain.dur_words(49) == "49 s" and plain.dur_words(120) == "2 min"


def test_template_passes_its_own_check_for_every_fault(env):
    db, _, _ = env
    for fault, kind in (("latency", "restart"), ("crash", "restart"), ("memory_leak", "restart"),
                        ("bad_deploy", "rollback"), ("db_pool_exhaustion", "resize_pool"),
                        ("cache_corruption", "clear_cache"), ("traffic_spike", "scale"), ("cpu_spike", "scale")):
        iid, _ = _incident(db, f"orders: {fault}", "orders", fault, kind, "orders")
        t = plain.template(db, iid)
        assert not plain.check(t, plain.facts(db, iid), final=True), (fault, t)


def test_final_reply_is_last_with_structured_data_and_trajectory(env, monkeypatch):
    db, fl, tmp = env
    monkeypatch.setattr(plain, "_llm", lambda p, t, c: None)
    from sentinel import arcnave
    iid, _ = _incident(db, "payments: memory", "payments", "memory_leak", "restart", "payments")
    fl.route(iid, ["payments"], "payments: memory")
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda a, e: sent.append((a, e)) or (201, {}))
    now = time.time()
    for e in ({"incident_id": iid, "actor": "engine", "kind": "reporting", "text": "Incident resolved", "ts": now},
              # a helper's reply that arrives late, after the fix
              {"incident_id": iid, "actor": "teammate:Someone", "kind": "consult_reply", "ts": now + 5,
               "text": "Someone: payments memory kept growing, restart is right"}):
        for tid, ev in m.translate(e):
            m._send(tid, ev)
    evs = [e for _, e in sent]
    finals = [e for e in evs if e.get("dedupe_key") == f"INC-{iid}-final"]
    assert finals and evs[-1] is finals[-1]  # the final reply is the incident's last event
    late = [e for e in evs if e["title"].endswith("replied")]
    assert late and late[0]["ts"] < finals[-1]["ts"]
    assert late[0]["data"]["seq"] < finals[-1]["data"]["seq"]
    d = finals[-1]["data"]
    assert d["incident_id"] == iid and d["approved_by"] is None and d["duration_s"] == 125
    assert d["as_reply"] is True and d["report_url"] == f"/api/incidents/{iid}/report.md"
    assert "memory" in d["what_broke"].lower() and d["what_i_did"].startswith("I restarted payments")
    body = finals[-1]["body"]
    assert "restarted payments" in body and "no approval needed" in body and "Fixed in 2 min 5 s" in body
    assert 2 <= body.count(".") <= 5 and "I approved" not in body
    (att,) = d["attachments"]
    assert att["name"] == f"incident-{iid}-trajectory.md" and att["mime"] == "text/markdown"
    assert att["url"].endswith(f"/files/incidents/incident-{iid}-trajectory.md")
    p = next((tmp / "arcmate" / "workspaces").glob(f"tm-*/incidents/incident-{iid}-trajectory.md"))
    md = p.read_text()
    for s in ("## Timeline", "**Spotted**", "**Root cause (RCA)**", "evidence: [m1]", "**Policy decision**",
              "reason: low risk", "**Verification**", "sample: p95 180ms ok", "Approved by: nobody needed",
              "## Incident report", f"/api/incidents/{iid}/report.md", "UTC"):
        assert s in md, s


def test_trajectory_download_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    monkeypatch.setenv("SENTINEL_LLM_DISABLED", "1")
    from fastapi.testclient import TestClient
    from sentinel import api
    api.ENGINE = None
    with TestClient(api.app) as c:
        iid, _ = _incident(api.db(), "orders: latency", "orders", "latency", "restart", "orders")
        r = c.get(f"/api/incidents/{iid}/trajectory.md")
        assert r.status_code == 200 and f"incident-{iid}-trajectory.md" in r.headers["content-disposition"]
        assert r.text.startswith(f"# Incident {iid} trajectory")
        assert c.get("/api/incidents/9999/trajectory.md").status_code == 404


def test_owner_handoff_note_and_closing_in_every_chat(env, monkeypatch):
    """INC opens as "orders: latency" (Edge & Orders Guardian), the cause is in payments (Payments On-call takes
    over): the old owner hears about the handoff right away and every chat that took part gets a closing reply;
    only the owner's carries the trajectory file, and nothing lands after it."""
    db, fl, _ = env
    monkeypatch.setattr(plain, "_llm", lambda p, t, c: None)
    from sentinel import arcnave
    t0 = time.time() - 600
    iid = db.create_incident("orders: latency", "sev2", ["orders", "payments"], 50, ts=t0)
    fl.route(iid, ["orders", "payments"], "orders: latency")
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda a, e: sent.append((a, e)) or (201, {}))
    names = {r["id"]: r["name"] for r in db.q("SELECT id, name FROM teammates")}
    edge = next(k for k, v in names.items() if v == "Edge & Orders Guardian")
    pay = next(k for k, v in names.items() if v == "Payments On-call")

    def pump():
        for e in db.timeline(iid):
            for tid, ev in m.translate(e):
                sent.append((tid, ev))
    pump()
    assert edge in {t for t, _ in sent}
    db.update_incident(iid, title="payments: cpu spike",
                       rca={"root_cause_service": "payments", "fault": "cpu_spike", "confidence": 0.9})
    fl.on_rca(iid, {"root_cause_service": "payments", "fault": "cpu_spike"})
    pump()
    hand = [ev for t, ev in sent if t == edge and ev["title"] == "Handed over"]
    assert hand and hand[0]["body"] == "Handed to Payments On-call: the real cause is in payments."
    assert any(t == pay and "taken over from Edge & Orders Guardian" in ev["body"] for t, ev in sent)
    aid = db.create_action(iid, "scale", "payments", {"reasons": ["low risk"]}, "approved", "low", ts=t0 + 60)
    db.update_action(aid, approved_by="policy:autonomous", status="succeeded")
    db.update_incident(iid, status="resolved", closed_ts=t0 + 217)
    m._collect(iid, "spawn", "spawned helper /root/metrics", time.time())  # a late helper round
    sent.clear()
    for e in ({"incident_id": iid, "actor": "engine", "kind": "reporting", "text": "Incident resolved",
               "ts": t0 + 217},
              {"incident_id": iid, "actor": "verifier", "kind": "verification_failed", "ts": t0 + 218,
               "text": "scale payments did not restore health"}):
        for tid, ev in m.translate(e):
            sent.append((tid, ev))
    sent += m._order(m.flush(force=True))
    by = {}
    for t, ev in sent:
        by.setdefault(t, []).append(ev)
    assert set(by) >= {edge, pay}
    own = by[pay][-1]
    assert own["title"] == "Fixed" and own["attachments"][0]["name"] == f"incident-{iid}-trajectory.md"
    assert "Fixed in 3 min 37 s" in own["body"] and "added capacity to payments" in own["body"]
    close = by[edge][-1]
    assert close["title"] == "Fixed" and close["as_reply"] and "attachments" not in close
    assert close["body"].startswith(f"Incident {iid} is fixed by Payments On-call: payments had a problem (the CPU was maxed out).")
    assert "Payments On-call added capacity to payments (safe, no approval needed)" in close["body"]
    assert not any(ev["title"] in ("Still not healthy", "Looking into it", "Looking again")
                   for _, ev in sent)  # nothing after closure
    d = arcnave.to_event(close)["data"]
    assert d["as_reply"] and d["approved_by"] is None and d["duration_s"] == 217 and "attachments" not in d
