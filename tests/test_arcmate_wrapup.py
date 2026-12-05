"""Post-resolution cap: once Sentinel resolves an incident, ArcMate stops and writes a short report within the cap;
a stuck model call is cancelled and retried once; ArcMate cannot propose actions on a resolved incident; finding
cards carry a short data.summary for the Overview feed."""
from __future__ import annotations

import os

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import arcnave  # noqa: E402
from sentinel.agents import arcmate_backend as ab  # noqa: E402


class Sess:
    def __init__(self, reply_to_wrapup: bool = True, stuck: bool = False):
        self.msgs = [{"id": 1, "role": "assistant", "kind": "update", "text": "checking dbproxy"}]
        self.sent, self.interrupts = [], []
        self.root_busy = True
        self.reply = reply_to_wrapup
        self.stuck = stuck

    def am(self, method, path, body=None, timeout=10):
        if method == "POST" and path.endswith("/interrupt"):
            self.interrupts.append(body)
            if body["agent"] == "/root":
                self.msgs.append({"id": len(self.msgs) + 1, "role": "assistant", "kind": "final",
                                  "text": "[interrupted]"})
                self.stuck = False
            return 200, {}
        if method == "POST" and path.endswith("/messages"):
            self.sent.append(body["text"])
            self.msgs.append({"id": len(self.msgs) + 1, "role": "user", "kind": "message", "text": body["text"]})
            if self.reply and body["text"].startswith("Sentinel has resolved"):
                self.msgs.append({"id": len(self.msgs) + 1, "role": "assistant", "kind": "final",
                                  "text": "dbproxy's pool was exhausted; a restart fixed it in 2 minutes."})
                self.root_busy = False
            return 202, {}
        if "/messages" in path:
            after = int(path.rsplit("=", 1)[1])
            return 200, [m for m in self.msgs if m["id"] > after]
        if path.endswith("/trace"):
            return 200, {"mail": []}
        act = {"phase": "model", "since_heartbeat_s": 400} if self.stuck else {"phase": "tool"}
        return 200, {"agents": [{"path": "/root", "status": "running" if self.root_busy else "idle", "turns": 1,
                                 "activity": act},
                                {"path": "/root/logs_analyst", "status": "running" if self.root_busy else "done"}]}


def _setup(monkeypatch, sess, status="resolved"):
    posted = []
    monkeypatch.setattr(ab, "timeline", lambda iid, text, actor="arcmate", kind="agent", evidence=None:
                        posted.append((str(iid), kind, text)))
    monkeypatch.setattr(ab.time, "sleep", lambda s: None)
    monkeypatch.setattr(ab, "_am", sess.am)
    monkeypatch.setattr(ab, "_api", lambda m, p, b=None, timeout=15: (200, {
        "status": status, "title": "dbproxy: pool", "timeline": [
            {"kind": "reporting", "text": "Incident resolved: resolved by restart dbproxy"}]}))
    ab.SESSION_OWNER["tm-3"] = "1"
    ab.PENDING_REPORT.clear()
    ab._RETRIED.clear()
    return posted


def test_resolved_while_busy_asks_short_report(monkeypatch):
    s = Sess()
    posted = _setup(monkeypatch, s)
    ab._stream("tm-3", "1", 300, None)
    assert any(t.startswith("Sentinel has resolved INC-1") and "restart dbproxy" in t for t in s.sent)
    assert {"agent": "/root/logs_analyst", "close": True} in s.interrupts
    assert any(k == "report" and "restart fixed it" in t for _, k, t in posted)
    assert not any("[interrupted]" in t or "pending" in t.lower() for _, _, t in posted)
    assert ("tm-3", "1") in ab._RETRIED and not ab.PENDING_REPORT.get("tm-3")


def test_report_cap_cuts_off_and_sentinel_report_stands(monkeypatch):
    s = Sess(reply_to_wrapup=False)
    posted = _setup(monkeypatch, s)
    t = {"now": 1000.0}

    def fake_time():
        t["now"] += 5
        return t["now"]
    monkeypatch.setattr(ab.time, "time", fake_time)
    ab._stream("tm-3", "1", 900, None)
    assert t["now"] < 1000 + 300  # capped near REPORT_CAP_S, not the 900 s stream budget
    assert any("did not arrive within 60s" in x for _, _, x in posted)
    assert not ab.PENDING_REPORT.get("tm-3")


def test_open_incident_is_not_wrapped_up(monkeypatch):
    s = Sess()
    _setup(monkeypatch, s, status="open")
    t = {"now": 1000.0}
    monkeypatch.setattr(ab.time, "time", lambda: t.__setitem__("now", t["now"] + 10) or t["now"])
    ab._stream("tm-3", "1", 60, None)
    assert not any(x.startswith("Sentinel has resolved") for x in s.sent)


def test_stuck_model_call_cancelled_and_retried_once(monkeypatch):
    s = Sess(stuck=True)
    _setup(monkeypatch, s, status="open")
    retried: set = set()
    agents = s.am("GET", "/v1/sessions/tm-3")[1]["agents"]
    ab._watch_model_calls("tm-3", agents, retried, None)
    ab._watch_model_calls("tm-3", agents, retried, None)  # same turn: not again
    assert s.interrupts == [{"agent": "/root", "close": False}]
    assert len([x for x in s.sent if x.startswith("Your last model call hung")]) == 1


def test_arcmate_cannot_act_on_resolved_incident(tmp_path):
    import pytest
    from sentinel.brain_db import BrainDB
    from sentinel.engine import Engine
    eng = Engine(db=BrainDB(str(tmp_path / "e.db")))
    iid = eng.db.create_incident("dbproxy: pool", "sev1", ["dbproxy"], 90)
    eng.db.update_incident(iid, status="resolved")
    with pytest.raises(ValueError, match="already resolved"):
        eng.propose(iid, "restart", "dbproxy", {}, "again", None, "arcmate")


def test_finding_card_has_short_summary():
    ev = arcnave.to_event({"incident_id": 2, "step": "finding", "title": "INC-2: finding", "ts": 1796501300.0,
                           "body": "Metrics analyst: 1. First degrader: dbproxy, metric pool_util — 0 → 1.0 (climb "
                                   "0.375→0.875→1.0, onset ~ts1796501200). 2. More detail here."})
    s = ev["data"]["summary"]
    assert s.startswith("Metrics analyst: First degrader: dbproxy") and len(s) <= 80
    assert arcnave.feed_summary("x " * 100).endswith("…") and len(arcnave.feed_summary("x " * 100)) <= 80
