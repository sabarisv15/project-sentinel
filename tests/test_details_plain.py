"""Incident cards carry a plain-English "What happened" text (data.details_plain) and no /ops deep links."""
import re

from sentinel import arcnave, plain
from sentinel.brain_db import BrainDB
from sentinel.teammates import Fleet


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    db = BrainDB(str(tmp_path / "t.db"))
    fl = Fleet(db)
    iid = db.create_incident("payments: dependency timeout (+1 impacted)", "sev2", ["payments", "dbproxy", "orders"], 50)
    fl.route(iid, ["payments"], "payments: dependency timeout")
    return db, iid


def _clean(text):
    n = len(re.findall(r"[.!?](\s|$)", text))
    assert 3 <= n <= 5, text
    assert "INC-" not in text and "_" not in text and "=" not in text and not re.search(r"\d+\.\d", text)


def test_details_plain_on_cards_and_no_ops_links(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    for n, (k, actor) in enumerate([("detected", "router"), ("finding", "arcmate"), ("spawn", "arcmate"),
                                    ("verified", "verifier")]):
        txt = "spawned helper /root/metrics_analyst: x" if k == "spawn" else k
        for tid, ev in m.translate({"incident_id": iid, "actor": actor, "kind": k, "text": txt, "ts": 1.0 + n}):
            m._send(tid, ev)
    for tid, ev in m.flush(force=True):
        m._send(tid, ev)
    mine = [e for e in sent if e.get("incident_id") == f"INC-{iid}"]
    assert mine and all("/ops" not in str(e) for e in sent)
    steps = {e["data"].get("step") for e in mine if e["data"].get("details_plain")}
    assert {"detected", "finding", "investigating"} <= steps
    for e in mine:
        if e["data"].get("details_plain"):
            _clean(e["data"]["details_plain"])
    d = mine[0]["data"]["details_plain"]
    assert d.startswith("Payments calls to the database are hanging.") and "orders" in d and "isn't fixed" in d


def test_details_plain_resolved(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    db.update_incident(iid, status="resolved", closed_ts=db.get_incident(iid)["opened_ts"] + 300)
    d = plain.details(db, iid, "resolved")
    _clean(d)
    assert "fixed now" in d and "5 min" in d
