"""A persistent tm-<id> session shared by two incidents: the older incident's stream must not post the newer
incident's helpers/messages, and a cut-off final report is retried once instead of shown as "[interrupted]"."""
from sentinel.agents import arcmate_backend as ab


def test_stream_ignores_preexisting_helpers_and_yields_to_newer_incident(monkeypatch):
    posted = []
    monkeypatch.setattr(ab, "timeline", lambda iid, text, actor="arcmate", kind="agent", evidence=None:
                        posted.append((str(iid), kind, text)))
    monkeypatch.setattr(ab.time, "sleep", lambda s: None)
    old_helper = {"path": "/root/metrics_analyst", "status": "running", "task": "Sentinel incident 1: metrics"}
    calls = {"n": 0}

    def fake_am(method, path, body=None, timeout=10):
        if path.endswith("/trace"):
            return 200, {"mail": []}
        if "/messages" in path:
            calls["n"] += 1
            if calls["n"] == 2:
                ab.SESSION_OWNER["tm-1"] = "1"  # incident 1 retakes the session (e.g. a report retry)
            return 200, [{"id": calls["n"], "role": "assistant", "kind": "update", "text": f"step {calls['n']}"}]
        return 200, {"agents": [{"path": "/root", "status": "running"}, old_helper]}
    monkeypatch.setattr(ab, "_am", fake_am)
    ab.SESSION_OWNER["tm-1"] = "2"
    ab.PENDING_REPORT.clear()
    r = ab._stream("tm-1", "2", 30, None)
    assert r.get("superseded")
    assert not any("Sentinel incident 1" in t for _, _, t in posted)  # old helper not re-announced under INC-2
    assert all(i == "2" for i, _, _ in posted) and ab.PENDING_REPORT.get("tm-1") == ["2"]


def test_interrupted_final_becomes_pending_and_is_retried_once(monkeypatch):
    posted = []
    monkeypatch.setattr(ab, "timeline", lambda iid, text, actor="arcmate", kind="agent", evidence=None:
                        posted.append((str(iid), kind, text)))
    monkeypatch.setattr(ab.time, "sleep", lambda s: None)
    sent = []
    state = {"msgs": [{"id": 1, "role": "assistant", "kind": "final", "text": "[interrupted]"}]}

    def fake_am(method, path, body=None, timeout=10):
        if method == "POST" and path.endswith("/messages"):
            sent.append(body["text"])
            state["msgs"] = [{"id": 2, "role": "assistant", "kind": "final", "text": "INC-1: bad deploy, rolled back."}]
            return 202, {}
        if "/messages" in path:
            after = int(path.rsplit("=", 1)[1])
            return 200, [m for m in state["msgs"] if m["id"] > after]
        if path.endswith("/trace"):
            return 200, {"mail": []}
        return 200, {"agents": [{"path": "/root", "status": "idle"}]}
    monkeypatch.setattr(ab, "_am", fake_am)
    ab.SESSION_OWNER["tm-3"] = "1"
    ab.PENDING_REPORT.clear()
    ab._RETRIED.clear()
    ab._stream("tm-3", "1", 30, None)
    assert all("[interrupted]" not in t for _, _, t in posted)
    assert any("Incident report pending" in t for _, _, t in posted) and ab.PENDING_REPORT["tm-3"] == ["1"]
    ab._retry_reports("tm-3")
    assert len(sent) == 1 and "INC-1" in sent[0]
    assert any(k == "report" and "rolled back" in t for _, k, t in posted)
    ab._pending("tm-3", "1")  # retried once only
    assert not ab.PENDING_REPORT.get("tm-3")


def test_mirror_retitle_and_interrupted_report(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    from sentinel import arcnave
    from sentinel.brain_db import BrainDB
    from sentinel.teammates import Fleet
    db = BrainDB(str(tmp_path / "t.db"))
    fl = Fleet(db)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append((aid, ev)) or (201, {}))
    iid = db.create_incident("Predicted memory exhaustion ~78s", "sev2", ["payments"], 50)
    fl.route(iid, ["payments"], "payments: memory")
    for e in db.timeline(iid):
        for tid, ev in m.translate(e):
            m._send(tid, ev)
    db.update_incident(iid, title="payments: memory growth")
    for tid, ev in m.translate({"incident_id": iid, "actor": "arcmate:/root", "kind": "report",
                                "text": "[interrupted]", "ts": 3.0}):
        m._send(tid, ev)
    evs = [ev for _, ev in sent]
    assert all(e["incident_id"] == f"INC-{iid}" for e in evs)
    assert any(e["title"].endswith("retitled") and "payments: memory growth" in e["body"] for e in evs)
    pm = [e for e in evs if e["kind"] == "resolved"]
    assert pm and all("[interrupted]" not in e["body"] for e in evs) and "Incident report pending" in pm[-1]["body"]
    assert pm[-1]["data"]["incident_title"] == "payments: memory growth"


def test_user_chat_after_report_is_not_mirrored_as_incident(monkeypatch):
    posted = []
    monkeypatch.setattr(ab, "timeline", lambda iid, text, actor="arcmate", kind="agent", evidence=None:
                        posted.append((str(iid), kind, text)))
    monkeypatch.setattr(ab.time, "sleep", lambda s: None)
    msgs = [{"id": 1, "role": "user", "text": "NEW Sentinel incident INC-4"},
            {"id": 2, "role": "assistant", "kind": "final", "text": "INC-4: bad deploy, rolled back."},
            {"id": 3, "role": "user", "text": "what broke between 1 and 2pm?"},
            {"id": 4, "role": "assistant", "kind": "final", "text": "Between 1 and 2pm: nothing."}]

    def fake_am(method, path, body=None, timeout=10):
        if "/messages" in path:
            return 200, [m for m in msgs if m["id"] > int(path.rsplit("=", 1)[1])]
        if path.endswith("/trace"):
            return 200, {"mail": []}
        return 200, {"agents": [{"path": "/root", "status": "running"}]}
    monkeypatch.setattr(ab, "_am", fake_am)
    ab.SESSION_OWNER["tm-9"] = "4"
    r = ab._stream("tm-9", "4", 30, None)
    assert r.get("superseded") and any("rolled back" in t for _, _, t in posted)
    assert not any("nothing" in t for _, _, t in posted)
