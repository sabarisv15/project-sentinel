"""Mirrored chat events carry the original Sentinel event time, stable idempotency keys, and helper noise collapses."""
import time

from sentinel import arcnave
from sentinel.brain_db import BrainDB
from sentinel.teammates import Fleet


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    db = BrainDB(str(tmp_path / "t.db"))
    fl = Fleet(db)
    iid = db.create_incident("payments: bad deploy", "sev2", ["payments"], 50)
    fl.route(iid, ["payments"], "payments: bad deploy")
    return db, iid


def test_original_time_and_stable_keys(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    e = {"incident_id": iid, "actor": "verifier", "kind": "verified", "text": "Recovery verified", "ts": 1796499000.25}
    for tid, ev in m.translate(e):
        m._send(tid, ev)
    ev = sent[-1]
    assert ev["ts"] == 1796499000.25 and ev["created_at"].startswith("2026-")
    assert "ts" not in ev["data"] and "created_at" not in ev["data"]  # time shows in the card header, not a field
    # a fresh mirror (instance restart / resync) produces the same idempotency key for the same Sentinel event
    m2 = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    for tid, ev2 in m2.translate(dict(e)):
        m2._send(tid, ev2)
    assert sent[-1]["dedupe_key"] == ev["dedupe_key"]
    # the same text at a different time is a different event
    assert arcnave.to_event({"step": "verified", "incident_id": iid, "title": "x", "body": "y", "ts": 1.0})[
        "dedupe_key"] != arcnave.to_event({"step": "verified", "incident_id": iid, "title": "x", "body": "y",
                                           "ts": 2.0})["dedupe_key"]


def test_helper_noise_collapses_and_order_is_kept(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    t = 1796499000.0
    evs = [("delegated", "Delegating investigation to ArcMate agents (Payments On-call, session tm-1)"),
           ("escalation", "escalated to ArcMate (session tm-1, model qwen): multi-agent investigation started"),
           ("spawn", "spawned helper /root/metrics_analyst: INC-1 metrics"),
           ("spawn", "spawned helper /root/logs_analyst: INC-1 logs"),
           ("spawn", "spawned helper /root/deps_analyst: INC-1 deps"),
           ("helper_done", "helper /root/logs_analyst finished (4 tool calls)"),
           ("rca", "Root cause: bad_deploy on payments (confidence 0.9)."),
           ("helper_done", "helper /root/deps_analyst finished (4 tool calls)"),
           ("verified", "Recovery verified after rollback payments")]
    for n, (k, txt) in enumerate(evs):
        for tid, ev in m.translate({"incident_id": iid, "actor": "arcmate", "kind": k, "text": txt, "ts": t + n}):
            m._send(tid, ev)
    for tid, ev in m.flush(force=True):
        m._send(tid, ev)
    mine = [e for e in sent if e.get("incident_id") == f"INC-{iid}"]
    titles = [e["title"] for e in mine]
    inv = [e for e in mine if "investigating" in e["title"]]
    assert len(inv) == 1 and inv[0]["title"] == f"INC-{iid}: investigating with 3 helpers"
    assert inv[0]["body"].endswith("I'm checking with 3 helpers.") and "INC-" not in inv[0]["body"]
    assert not any("Helper" in x or "helper finished" in e["body"] for x, e in zip(titles, mine))
    assert "session tm-1" not in " ".join(e["body"] for e in mine)
    ts = [e["ts"] for e in mine]
    assert ts == sorted(ts) and inv[0]["ts"] == t  # card time = when the investigation started


def test_worker_posts_in_original_time_order(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    t = 1796499000.0
    m.on_timeline({"incident_id": iid, "actor": "verifier", "kind": "verified", "text": "verified", "ts": t + 5})
    m.on_timeline({"incident_id": iid, "actor": "arcmate", "kind": "rca", "text": "Root cause: crash.", "ts": t + 1})
    end = time.time() + 5
    while time.time() < end and len([e for e in sent if e.get("incident_id") == f"INC-{iid}"]) < 2:
        time.sleep(0.05)
    mine = [e["ts"] for e in sent if e.get("incident_id") == f"INC-{iid}"]
    assert mine[:2] == [t + 1, t + 5]


def test_one_assigned_and_detected_card_and_plain_start(tmp_path, monkeypatch):
    db, iid = _setup(tmp_path, monkeypatch)
    sent = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: sent.append(ev) or (201, {}))
    for n, k in enumerate(["detected", "assigned", "assigned", "detected"]):
        for tid, ev in m.translate({"incident_id": iid, "actor": "router", "kind": k, "text": k, "ts": 1.0 + n}):
            m._send(tid, ev)
    bodies = [e["body"] for e in sent if e.get("incident_id") == f"INC-{iid}"]
    assert bodies.count("I'm the owner of this incident.") == 1
    starts = [b for b in bodies if b.endswith("I'm on it.")]
    assert len(starts) == 1 and not starts[0].startswith("INC-")


def test_chaos_owner_name_is_friendly():
    from sentinel import plain
    assert plain.display_name("Payments On-call") == "Payments Buddy"
    assert plain.display_name("My Own Mate") == "My Own Mate"
