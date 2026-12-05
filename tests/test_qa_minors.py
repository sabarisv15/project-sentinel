"""QA minors: resolved incidents withdraw pending approvals; only the owner carries the incident chip."""
from __future__ import annotations

import time

import pytest

from sentinel import arcnave
from sentinel.brain_db import BrainDB
from sentinel.teammates import Fleet


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path / "var"))
    return Fleet(BrainDB(str(tmp_path / "f.db")))


def _mirror(db):
    posts = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: posts.append((aid, ev)) or (200, {}))
    return m, posts


def _step(m, iid, kind, text, actor="engine"):
    for tid, ev in m.translate({"kind": kind, "incident_id": iid, "actor": actor, "text": text, "ts": time.time()}):
        m._send(tid, ev)


def test_consulted_mate_gets_no_incident_chip_only_the_owner_does(fleet):
    db = fleet.db
    iid = db.create_incident("payments: down", "sev1", ["payments"], 90)
    owner = fleet.route(iid, ["payments"], "payments: down")["owner"]["id"]
    helper = next(t["id"] for t in fleet.list() if t["id"] != owner)
    db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES (?,?,?,?)",
               (iid, helper, "consult", time.time()))
    m, posts = _mirror(db)
    _step(m, iid, "detected", "payments down")
    _step(m, iid, "consult", f"consulting {db.q('SELECT name FROM teammates WHERE id=?', (helper,))[0]['name']}",
          actor="fleet")
    to_owner = [ev for aid, ev in posts if aid == arcnave.arc_id(owner)]
    to_helper = [ev for aid, ev in posts if aid == arcnave.arc_id(helper)]
    assert to_owner and all(ev.get("incident_id") == f"INC-{iid}" for ev in to_owner)
    assert to_helper and all("incident_id" not in ev for ev in to_helper)  # no "Working on" / "Last incident"
    assert "asked for my view" in to_helper[0]["body"]


def test_resolve_withdraws_pending_approval_and_card_says_no_longer_needed(fleet):
    from sentinel.engine import Engine as E
    db = fleet.db
    iid = db.create_incident("payments: down", "sev1", ["payments"], 90)
    owner = fleet.route(iid, ["payments"], "payments: down")["owner"]["id"]
    aid = db.create_action(iid, "restart", "payments", {}, "pending_approval", "high")
    done_aid = db.create_action(iid, "scale", "payments", {}, "succeeded", "low")
    m, posts = _mirror(db)
    _step(m, iid, "action_proposed", "restart payments")
    assert any(ev["kind"] == "approval" for _, ev in posts)

    class _Board:
        def post(self, *a, **k):
            db.add_timeline(a[0], a[1], a[2], a[3])

    class _Bus:
        def publish(self, *a, **k):
            pass

    fake = type("F", (), {"db": db, "board": _Board(), "bus": _Bus(), "NO_LONGER_NEEDED": E.NO_LONGER_NEEDED})()
    assert E._withdraw_pending(fake, iid) == [aid]
    assert db.get_action(aid)["status"] == "cancelled" and db.get_action(done_aid)["status"] == "succeeded"
    assert E._withdraw_pending(fake, iid) == []  # idempotent
    posts.clear()
    _step(m, iid, "verified", "payments healthy again")
    card = [ev for a, ev in posts if ev["kind"] == "approval"]
    assert len(card) == 1 and card[0]["title"].startswith("No longer needed")
    assert card[0]["replace"] is True and card[0]["dedupe_key"] == f"INC-{iid}-approval-{aid}"
    assert posts[0][0] == arcnave.arc_id(owner)
    _step(m, iid, "reporting", "Incident resolved")
    assert len([ev for a, ev in posts if ev["kind"] == "approval"]) == 1  # sent once
