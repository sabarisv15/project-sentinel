"""An ArcMate created through onboarding owns the faults on the services/signals it chose."""
from __future__ import annotations

import os
import random
import time

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import onboarding as ob  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.safeguards import load_policy  # noqa: E402
from sentinel.synth import write_tick  # noqa: E402


class _Exec:
    def __init__(self, state):
        self.state = state

    def _do(self, kind, svc):
        self.state["fault"] = None
        return {"ok": True, "detail": f"{kind} {svc}"}

    def restart(self, svc): return self._do("restart", svc)
    def rollback(self, svc): return self._do("rollback", svc)
    def scale(self, svc, replicas): return self._do("scale", svc)
    def isolate(self, svc): return self._do("isolate", svc)
    def unisolate(self, svc): return {"ok": True, "detail": "unisolate"}
    def clear_cache(self, svc): return self._do("clear_cache", svc)
    def status(self, svc): return {"ok": True, "detail": "fake"}

    def __getattr__(self, name):  # extended catalog primitives
        return lambda svc, *a, **k: self._do(name, svc)


@pytest.fixture
def clock(monkeypatch):
    c = {"now": 1_700_000_000.0}
    monkeypatch.setattr(time, "time", lambda: c["now"])
    return c


def _onboard(fleet, goal):
    s = ob.start(goal, use_llm=False)
    for _ in range(12):
        if s["done"]:
            break
        s = ob.answer(s["sid"], s["questions"][0]["id"], "accept", use_llm=False)
    return ob.confirm(s["sid"], create=fleet.create)["teammate"]


def test_onboarded_arcmate_owns_inventory_latency(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("SENTINEL_AGENT_BACKEND", "arcmate")
    from sentinel.agents import arcmate_backend
    from sentinel.bus import Bus
    from sentinel.engine import Engine

    calls = []

    def fake(iid, ctx, timeout_s=None, on_event=None, session_id=None, brief_prefix="", require_new=False):
        calls.append({"iid": iid, "session_id": session_id, "brief": brief_prefix})
        return {"root_cause_service": "inventory", "fault": "latency", "confidence": 0.9,
                "summary": "inventory latency", "evidence": [{"metric": "latency_p95_ms", "value": 900}],
                "source": "arcmate"}

    monkeypatch.setattr(arcmate_backend, "investigate_incident", fake)
    db = BrainDB(str(tmp_path / "own.db"))
    state = {"fault": None}
    pol = load_policy()
    pol["verification"] = {"grace_s": 0, "window_s": 20, "healthy_samples": 3, "max_attempts": 3}
    eng = Engine(db=db, bus=Bus(), executor=_Exec(state), policy=pol, settle_s=2)
    eng.validate_rca = lambda rca, ctx=None: rca

    tm = _onboard(eng.fleet, "Watch inventory latency")
    assert tm["scope"]["services"] == ["inventory"] and "latency" in tm["scope"]["signals"]
    sid = f"work-tm-{tm['id']}"

    rnd = random.Random(5)
    t = clock["now"]
    for _ in range(60):
        write_tick(db, t, None, None, 0, rnd)
        t += 2
        clock["now"] = t
    eng.tick(t)
    state["fault"], fstart = "latency", t
    iid = None
    for _ in range(40):
        t += 2
        clock["now"] = t
        write_tick(db, t, state["fault"], "inventory", t - fstart, rnd)
        eng.tick(t)
        eng.pool.shutdown(wait=True)
        from concurrent.futures import ThreadPoolExecutor
        eng.pool = ThreadPoolExecutor(max_workers=2)
        incs = db.list_incidents()
        if incs and calls:
            iid = incs[0]["id"]
            break
    assert iid is not None, "no incident opened for inventory latency"
    owner = eng.fleet.assignment(iid)["owner"]
    assert owner and owner["id"] == tm["id"], f"owner was {owner}"
    assert eng._inc_event(iid)["owner_teammate"]["id"] == tm["id"]
    # the investigation runs in the new teammate's own ArcMate chat
    assert calls[0]["session_id"] == sid and tm["name"] in calls[0]["brief"]
    # the RCA (root cause on inventory) keeps the new teammate as owner (no takeover by a broader seed)
    assert eng.fleet.assignment(iid)["owner"]["id"] == tm["id"]
    acts = eng.fleet.activity(tm["id"])
    assert any(a["kind"] == "assigned" and a["incident_id"] == iid for a in acts)
