"""ArcNave front end: read-only proxy, uploads/downloads, incident -> ArcMate chat mirror."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import arcnave  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.teammates import Fleet  # noqa: E402


@pytest.fixture
def var(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    monkeypatch.delenv("ARCMATE_HOME", raising=False)
    return tmp_path


def test_upload_chunks_caps_and_download(var, monkeypatch):
    monkeypatch.setattr(arcnave, "MAX_FILE", 10)
    r = arcnave.save_chunk("tm-2", "../../etc/app.log", b"hello")
    assert r["path"] == "attachments/app.log" and r["size"] == 5
    assert arcnave.save_chunk("tm-2", "app.log", b"world", offset=5)["size"] == 10
    with pytest.raises(ValueError):
        arcnave.save_chunk("tm-2", "app.log", b"x", offset=3)  # out-of-order chunk
    with pytest.raises(OverflowError):
        arcnave.save_chunk("tm-2", "app.log", b"!", offset=10)  # over the per-file cap
    with pytest.raises(ValueError):
        arcnave.upload_dir("../x")
    p = var / "arcmate" / "workspaces" / "tm-2" / "attachments" / "app.log"
    assert p.read_bytes() == b"helloworld"
    note = arcnave.attachment_note([{"name": "app.log"}, {"name": "missing.pdf"}], "tm-2")
    assert "attachments/app.log" in note and "missing.pdf" not in note and "pdftotext" in note


def _client(monkeypatch, var):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "secret")
    app = FastAPI()
    app.include_router(arcnave.build_router())
    return TestClient(app)


def test_proxy_is_read_only_for_anonymous(monkeypatch, var):
    c = _client(monkeypatch, var)
    assert c.post("/v1/sessions/tm-1/messages", json={"text": "hi"}).status_code == 403
    assert c.delete("/v1/teammates/1").status_code == 403
    assert c.get("/v1/sessions/other/trace").status_code == 403  # not on the anonymous allowlist
    assert c.post("/api/arcnave/upload?session=tm-1&name=a.log", content=b"x").status_code == 403
    ok = c.post("/api/arcnave/upload?session=tm-1&name=a.log", content=b"x",
                headers={"Authorization": "Bearer secret"})
    assert ok.status_code == 200 and ok.json()["path"] == "attachments/a.log"
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/app/")


def test_files_listing_and_confinement(monkeypatch, var):
    c = _client(monkeypatch, var)
    wd = var / "arcmate" / "workspaces" / "tm-3"
    (wd / "out").mkdir(parents=True)
    (wd / "out" / "report.csv").write_text("a,b\n1,2\n")
    (wd / ".secret").write_text("no")
    lst = c.get("/api/arcnave/files?session=tm-3").json()["files"]
    assert [f["path"] for f in lst] == ["out/report.csv"]
    assert c.get("/api/arcnave/files?session=tm-3&path=out/report.csv").text == "a,b\n1,2\n"
    assert c.get("/api/arcnave/files?session=tm-3&path=../tm-2/x").status_code == 404
    assert c.get("/api/arcnave/files?session=tm-3&path=.secret").status_code == 404


def test_mirror_routes_steps_consults_and_approvals(tmp_path, monkeypatch, var):
    db = BrainDB(str(tmp_path / "m.db"))
    fl = Fleet(db)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append((aid, ev)) or (201, {}))
    iid = db.create_incident("gateway: down", "sev1", ["gateway"], 89)
    fl.route(iid, ["gateway"], "gateway: bad deploy")  # owner Edge & Orders (2), Release Guard (4) consulted
    for e in db.timeline(iid):
        for tid, ev in m.translate(e):
            m._send(tid, ev)
    rca = {"incident_id": iid, "actor": "arcmate", "kind": "rca", "ts": 1.0,
           "text": "Root cause: bad_deploy on gateway (confidence 0.8, arcmate).",
           "evidence": [{"ref": "E1", "text": "gateway deploy 2.3.1->2.3.2"}]}
    for tid, ev in m.translate(rca) + m.translate(dict(rca, ts=2.0)):  # re-posted RCA -> one card
        m._send(tid, ev)
    db.create_action(iid, "rollback", "gateway", {}, "pending_approval", "critical")
    for tid, ev in m.translate({"incident_id": iid, "actor": "arcmate", "kind": "action_proposed",
                                "text": "rollback gateway proposed (risk=critical) -> pending_approval"}):
        m._send(tid, ev)
    for tid, ev in m.translate({"incident_id": iid, "actor": "teammate:Release Guard", "kind": "consult_reply",
                                "text": "Release Guard: 2.3.2 shipped 1s before the errors"}):
        m._send(tid, ev)
    by = {}
    for aid, ev in sent:
        by.setdefault(aid, []).append(ev)
    owner = by["2"]
    kinds = [e["kind"] for e in owner]
    assert kinds.count("root_cause") == 1 and "approval" in kinds and "info" in kinds
    rc = next(e for e in owner if e["kind"] == "root_cause")
    assert "[E1]" in rc["data"]["full"] and rc["incident_id"] == f"INC-{iid}" and rc["dedupe_key"].startswith(f"INC-{iid}")
    ap = next(e for e in owner if e["kind"] == "approval")
    assert ap["approval"]["approve_url"].startswith("/api/actions/") and ap["approval"]["decline_url"].endswith(
        "/reject") and ap["severity"] == "critical"
    assert any(e["title"].startswith("Consult request") for e in by["4"])
    assert any("My reply" in e["title"] for e in by["4"]) and any("replied" in e["title"] for e in owner)
    assert all("Teammate" not in e["title"] for evs in by.values() for e in evs)  # user-facing naming: ArcMates


def test_insights_rate_limited(tmp_path):
    m = arcnave.Mirror(None, post_fn=lambda a, e: (201, {}))
    a = {"teammate_id": 5, "kind": "insight", "text": "replicas could shrink", "severity": "info", "ts": 1}
    assert len(m.translate_activity(a)) == 1 and m.translate_activity(a) == []


def test_card_summary_complete_sentences():
    raw = ("Errors on payments jumped right after deploy v2.3 at 12:01. The dependency ledger is healthy, so the "
           "errors are payments' own. own_error_excess=0.5385 == error_excess, latency_ms=1830. Rollback is the "
           "safest fix. Extra sentence here.")
    e = arcnave.to_event({"step": "finding", "title": "INC-1: finding", "body": raw, "incident_id": 1})
    head = e["body"].split("\n\n")[0]
    assert "==" not in e["body"] and head.endswith("…") and e["data"]["full"] == raw
    assert "own error excess 0.5385" in e["body"] and "latency ms 1830" in e["body"]
    only = arcnave.to_event({"step": "finding", "body": "svc: a_x=1 == b_y=2, c_z=3", "incident_id": 1})
    assert only["body"].startswith("Key metrics:") and only["data"]["full"]
    short = arcnave.to_event({"step": "finding", "body": "All good.", "incident_id": 1})
    assert short["body"] == "All good." and "full" not in short["data"]


def test_resync_requires_admin(monkeypatch, var):
    c = _client(monkeypatch, var)
    assert c.post("/api/arcnave/resync").status_code == 401


def test_sync_logs_failed_create(monkeypatch, capsys, var):
    calls = []

    def fake(method, path, body=None, timeout=10.0):
        calls.append((method, path))
        if method == "GET":
            return 200, {"teammates": []}
        if method == "POST":
            return 400, {"error": "name: give the teammate a name"}
        return 200, {}
    monkeypatch.setattr(arcnave, "_am", fake)
    res = arcnave.sync_teammates([{"id": 1, "name": "Payments On-call", "scope": {"services": ["payments"]}}])
    out = capsys.readouterr().out
    assert res["ok"] and "POST /v1/teammates id=1 -> 400" in out and "sync done" in out
