"""ArcNave user edits win: deleted/archived ArcMates are never recreated, user renames/edits are never overwritten,
paused/archived/deleted owners hand incidents to the next best ArcMate, and with none left the incident is unowned."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import arcnave  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.teammates import Fleet  # noqa: E402


class FakeArc:
    """In-memory arc-harness /v1/teammates (+ optional /v1/workspace/events)."""

    def __init__(self, workspace_feed: bool = False):
        self.tm: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.feed: list[dict] = []
        self.chat: dict[str, list] = {}
        self.workspace_feed = workspace_feed

    def __call__(self, method, path, body=None, timeout=10.0):
        self.calls.append((method, path, body))
        p = path.split("?")[0]
        if method == "GET" and p == "/v1/teammates":
            return 200, {"teammates": [dict(t) for t in self.tm.values()]}
        if method == "POST" and p == "/v1/teammates":
            if body["id"] in self.tm:
                return 409, {"error": "exists"}
            self.tm[body["id"]] = dict(body, status="active")
            return 201, {"teammate": self.tm[body["id"]]}
        if method == "PATCH" and p.startswith("/v1/teammates/"):
            self.tm[p.rsplit("/", 1)[1]].update(body)
            return 200, {"teammate": self.tm[p.rsplit("/", 1)[1]]}
        if method == "POST" and p == "/v1/workspace/events":
            if not self.workspace_feed:
                return 404, {"error": "not found"}
            self.feed.append(body)
            return 201, {"message_id": len(self.feed)}
        if method == "POST" and p.endswith("/events"):
            self.chat.setdefault(p.split("/")[3], []).append(body)
            return 201, {"message_id": 1}
        if method == "PUT":
            return 200, {}
        return 404, {}

    def creates(self):
        return [b["id"] for m, p, b in self.calls if m == "POST" and p == "/v1/teammates"]

    def patches(self, aid):
        return [b for m, p, b in self.calls if m == "PATCH" and p == f"/v1/teammates/{aid}"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    arc = FakeArc()
    monkeypatch.setattr(arcnave, "_am", arc)
    monkeypatch.setattr(arcnave, "_IDS", {}, raising=False)
    monkeypatch.setattr(arcnave, "_IDS_MTIME", None, raising=False)
    arcnave._STATES.update(ts=0.0, map=None)
    fleet = Fleet(BrainDB(str(tmp_path / "f.db")))
    return arc, fleet


def _sync(fleet):
    arcnave._STATES.update(ts=0.0, map=None)
    return arcnave.sync_teammates(fleet.list())


def _fleet_api(fleet):
    """The Sentinel /api/teammates routes the sync uses, straight onto a Fleet."""
    def api(method, path, body=None):
        parts = path.strip("/").split("/")
        if method == "POST" and parts == ["teammates"]:
            return 201, fleet.create(body)
        tid = int(parts[1])
        if method == "PATCH":
            return 200, fleet.update(tid, body)
        if method == "DELETE":
            return (200, {"ok": True}) if fleet.delete(tid) else (404, {})
        if parts[-1] == "pause":
            return 200, fleet.pause(tid)
        if parts[-1] == "resume":
            return 200, fleet.resume(tid)
        return 404, {}
    return api


def by_name(fl, name):
    return next(t for t in fl.list() if t["name"] == name)


def test_deleted_never_recreated_archived_untouched(env):
    arc, fleet = env
    assert _sync(fleet)["ok"] and sorted(arc.creates()) == ["1", "2", "3", "4", "5"]
    del arc.tm["2"]                          # user deleted ArcMate 2
    arc.tm["3"]["status"] = "archived"       # and archived ArcMate 3
    fleet.update(by_name(fleet, "Database Guardian")["id"], {"role": "new fleet role"})  # fleet change
    arc.calls.clear()
    r = _sync(fleet)
    assert arc.creates() == []
    assert r["results"]["2"].startswith("deleted") and r["results"]["3"].startswith("archived")
    assert arc.patches("3") == [] and "2" not in arc.tm
    arc.calls.clear()
    _sync(fleet)                             # and again (restart / resync): still not recreated
    assert arc.creates() == []
    assert arcnave.arc_states(force=True) == {"1": "active", "2": "deleted", "3": "archived", "4": "active",
                                               "5": "active"}


def test_user_rename_and_edits_win_but_fleet_changes_flow(env):
    arc, fleet = env
    _sync(fleet)
    arc.tm["1"]["name"] = "Pay Pal"                     # user renamed in ArcNave
    arc.tm["1"]["instructions"] = "my own instructions"  # and edited the profile
    pid = by_name(fleet, "Payments On-call")["id"]
    fleet.update(pid, {"role": "Payments SRE v2"})       # Sentinel-side change to an unedited field
    arc.calls.clear()
    _sync(fleet)
    assert arc.tm["1"]["name"] == "Pay Pal" and arc.tm["1"]["instructions"] == "my own instructions"
    assert [sorted(p) for p in arc.patches("1")] == [["role"]] and arc.tm["1"]["role"] == "Payments SRE v2"
    arc.calls.clear()
    _sync(fleet)                                          # idempotent
    assert arc.patches("1") == []


def test_api_user_edited_marker_respected(env):
    arc, fleet = env
    _sync(fleet)
    arc.tm["2"]["user_edited"] = ["role"]
    fleet.update(by_name(fleet, "Edge & Orders Guardian")["id"], {"role": "changed by fleet"})
    arc.calls.clear()
    _sync(fleet)
    assert arc.patches("2") == []


def test_upgrade_without_sync_record_keeps_user_rename(env):
    arc, fleet = env
    for t in fleet.list():  # ArcMates created by an older Sentinel (no arcnave_sync.json yet)
        arc.tm[str(t["id"])] = dict(arcnave._profile(t), id=str(t["id"]), status="active")
    arc.tm["4"]["name"] = "Ship Cop"
    arc.tm["4"]["role"] = "user role"
    arc.calls.clear()
    _sync(fleet)
    assert arc.creates() == [] and arc.patches("4") == []
    assert arc.tm["4"]["name"] == "Ship Cop" and arc.tm["4"]["role"] == "user role"


def test_paused_owner_hands_to_next_best_then_unowned(env):
    arc, fleet = env
    _sync(fleet)
    fleet.availability_fn = arcnave.available
    db = fleet.db
    dg = by_name(fleet, "Database Guardian")
    iid = db.create_incident("dbproxy: pool", "sev2", ["dbproxy", "payments"], 50)
    assert fleet.route(iid, ["dbproxy", "payments"], "dbproxy pool saturation")["owner"]["name"] == "Database Guardian"
    arc.tm[str(dg["id"])]["status"] = "paused"          # user paused the owner in ArcNave
    arcnave._STATES.update(ts=0.0, map=None)
    moved = fleet.handoff_unavailable()
    assert moved and moved[0]["from"] == dg["id"] and moved[0]["to"] not in (None, dg["id"])
    assert fleet.assignment(iid)["owner"]["id"] == moved[0]["to"]
    # new incidents skip the paused ArcMate too
    iid2 = db.create_incident("dbproxy: pool again", "sev2", ["dbproxy"], 50)
    own = fleet.route(iid2, ["dbproxy"], "dbproxy pool saturation")["owner"]
    assert own is None or own["id"] != dg["id"]
    # everyone archived/deleted -> unowned
    for k in list(arc.tm):
        arc.tm[k]["status"] = "archived"
    arcnave._STATES.update(ts=0.0, map=None)
    iid3 = db.create_incident("payments: down", "sev1", ["payments"], 90)
    assert fleet.route(iid3, ["payments"], "payments: down")["owner"] is None
    assert any(t["kind"] == "unowned" for t in db.timeline(iid3))


def test_arcmate_unreachable_keeps_routing(env, monkeypatch):
    arc, fleet = env
    _sync(fleet)
    fleet.availability_fn = arcnave.available
    monkeypatch.setattr(arcnave, "_am", lambda *a, **k: (0, None))
    arcnave._STATES.update(ts=0.0, map=None)
    iid = fleet.db.create_incident("payments: down", "sev1", ["payments"], 90)
    assert fleet.route(iid, ["payments"], "payments: down")["owner"]["name"] == "Payments On-call"


@pytest.mark.parametrize("feed", [True, False])
def test_unowned_incident_posts_to_overview(env, feed):
    arc, fleet = env
    arc.workspace_feed = feed
    _sync(fleet)
    arc.tm["1"]["status"] = "archived"
    arcnave._STATES.update(ts=0.0, map=None)
    db = fleet.db
    iid = db.create_incident("mystery: down", "sev2", ["mystery"], 10)
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: arc("POST", f"/v1/teammates/{aid}/events", ev))
    for ev in m.translate({"kind": "detected", "incident_id": iid, "actor": "engine", "text": "mystery down",
                           "ts": time.time()}):
        m._send(*ev)
    if feed:
        assert arc.feed and arc.feed[0]["data"]["unowned"] is True and arc.feed[0]["title"].startswith("Unowned")
    else:  # no workspace feed endpoint: first ACTIVE ArcMate (not the archived #1) with data.unowned
        assert "1" not in arc.chat and arc.chat["2"][0]["data"]["unowned"] is True


def test_user_created_arcmate_joins_fleet_and_owns_its_incidents(env):
    arc, fleet = env
    _sync(fleet)
    arc.tm["sentry-1"] = {"id": "sentry-1", "name": "Inventory Sentry", "role": "Watches stock",
                          "watches_label": "Stock and inventory", "status": "active"}
    arc.tm["gone"] = {"id": "gone", "name": "Old", "watches_label": "payments", "archived": True}
    arc.tm["vague"] = {"id": "vague", "name": "Helper", "watches_label": "general stuff", "status": "active"}
    arc.tm["dup"] = {"id": "dup", "name": "Data Keeper", "watches_label": "database", "status": "active"}

    post = _fleet_api(fleet)
    got = arcnave.import_user_arcmates(post, fleet.list())
    assert got == ["sentry-1"]  # archived, unscoped and Sentinel's own (by name) are never imported
    t = by_name(fleet, "Inventory Sentry")
    assert t["scope"]["services"] == ["inventory"] and arcnave.arc_id(t["id"]) == "sentry-1"
    assert arcnave.import_user_arcmates(post, fleet.list()) == []  # once only
    before = dict(arc.tm["sentry-1"])
    _sync(fleet)
    after = arc.tm["sentry-1"]
    assert after["name"] == "Inventory Sentry" and after.get("watches_label") == before["watches_label"]
    assert after.get("role") == "Watches stock"  # the user's profile is never overwritten
    assert "sentry-1" not in arc.creates()
    # an inventory incident is routed to the user's ArcMate (exact scope), built-ins stay the fallback
    iid = fleet.db.create_incident("inventory: memory leak", "sev3", ["inventory"], 50)
    fleet.route(iid, ["inventory"], "inventory: memory leak")
    assert fleet.assignment(iid)["owner"]["name"] == "Inventory Sentry"
    fleet.pause(t["id"])  # paused: the built-in Data Keeper is the fallback
    iid2 = fleet.db.create_incident("inventory: crash", "sev3", ["inventory"], 50)
    fleet.route(iid2, ["inventory"], "inventory: crash")
    assert fleet.assignment(iid2)["owner"]["name"] == "Database Guardian"



def test_imported_arcmate_autonomy_and_arcnave_lifecycle_flow_to_fleet(env):
    arc, fleet = env
    _sync(fleet)
    api = _fleet_api(fleet)
    arc.tm["s1"] = {"id": "s1", "name": "Inventory Sentry", "watches_label": "inventory", "autonomy": "review",
                    "status": "active"}
    arc.tm["s2"] = {"id": "s2", "name": "Pay Bot", "watches_label": "payments", "autonomy": "auto",
                    "status": "active"}
    arc.tm["s3"] = {"id": "s3", "name": "Cart Bot", "watches_label": "orders", "status": "active"}  # no autonomy
    arcnave.import_user_arcmates(api, fleet.list())
    assert by_name(fleet, "Inventory Sentry")["autonomy"] == "recommend"  # review -> a person OKs every fix
    assert by_name(fleet, "Pay Bot")["autonomy"] == "autonomous"
    assert by_name(fleet, "Cart Bot")["autonomy"] == "recommend"  # default is never autonomous
    sid = by_name(fleet, "Inventory Sentry")["id"]
    # a review-mode owner: even a low-risk fix waits for a person
    from sentinel.agents.remediator import Remediator
    iid = fleet.db.create_incident("inventory: memory leak", "sev3", ["inventory"], 50)
    fleet.route(iid, ["inventory"], "inventory: memory leak")
    assert fleet.assignment(iid)["owner"]["id"] == sid
    from types import SimpleNamespace
    assert Remediator._owner_reviews(SimpleNamespace(db=fleet.db), iid)
    # ArcNave changes win for imported ArcMates: rename, autonomy, pause, resume, delete
    arc.tm["s1"].update(name="Stock Sentry", role="Guards stock", autonomy="auto")
    arcnave.import_user_arcmates(api, fleet.list())
    t = fleet.get(sid)
    assert not Remediator._owner_reviews(SimpleNamespace(db=fleet.db), iid)
    assert t["name"] == "Stock Sentry" and t["role"] == "Guards stock" and t["autonomy"] == "autonomous"
    arc.tm["s1"]["status"] = "paused"
    arcnave.import_user_arcmates(api, fleet.list())
    assert fleet.get(sid)["status"] == "paused"
    assert fleet.assignment(iid)["owner"]["name"] == "Database Guardian"  # handed off at once
    arc.tm["s1"]["status"] = "active"
    arcnave.import_user_arcmates(api, fleet.list())
    assert fleet.get(sid)["status"] == "on_duty"
    del arc.tm["s1"]  # deleted in ArcNave (gone from the listing)
    arcnave.import_user_arcmates(api, fleet.list())
    assert fleet.get(sid) is None
    arc.tm["s2"]["archived"] = True
    arcnave.import_user_arcmates(api, fleet.list())
    assert all(t["name"] != "Pay Bot" for t in fleet.list())
    arcnave.import_user_arcmates(api, fleet.list())  # never re-imported
    assert all(t["name"] not in ("Pay Bot", "Stock Sentry") for t in fleet.list())


def _import_sentry(arc, fleet):
    _sync(fleet)
    arc.tm["inventory-sentry-5b7d"] = {"id": "inventory-sentry-5b7d", "name": "Inventory Sentry",
                                       "watches_label": "inventory", "status": "active", "autonomy": "auto"}
    api = arcnave._fleet_api(fleet)

    def call(method, path, body=None):
        if method == "POST" and path == "/teammates":
            return 201, fleet.create(body)
        return api(method, path, body)
    assert arcnave.import_user_arcmates(call, fleet.list()) == ["inventory-sentry-5b7d"]
    return by_name(fleet, "Inventory Sentry")


def test_proxy_write_reflects_to_fleet_right_away(env, monkeypatch):
    arc, fleet = env
    t = _import_sentry(arc, fleet)
    monkeypatch.setattr(arcnave, "_FLEET", fleet)
    ran = []
    monkeypatch.setattr(arcnave.threading, "Thread",
                        lambda target, **kw: type("T", (), {"start": lambda self: ran.append(target()) })())
    arc.tm["inventory-sentry-5b7d"]["name"] = "Stock Sentry"
    arcnave.reflect_soon("v1/teammates/inventory-sentry-5b7d", "PATCH")
    assert fleet.get(t["id"])["name"] == "Stock Sentry"
    arcnave.reflect_soon("v1/teammates/inventory-sentry-5b7d/messages", "POST")  # not a lifecycle write
    arcnave.reflect_soon("v1/teammates/inventory-sentry-5b7d", "GET")
    assert len(ran) == 1
    arc.tm["inventory-sentry-5b7d"]["status"] = "archived"
    arcnave.reflect_soon("v1/teammates/inventory-sentry-5b7d/archive", "POST")
    assert fleet.get(t["id"]) is None


def test_restore_resumes_only_an_arcnave_pause(env):
    arc, fleet = env
    t = _import_sentry(arc, fleet)
    fleet.pause(t["id"])                    # paused on the Sentinel side: ArcNave "active" must not undo it
    arcnave.reflect_now(fleet)
    assert fleet.get(t["id"])["status"] == "paused"
    fleet.resume(t["id"])
    arc.tm["inventory-sentry-5b7d"]["status"] = "paused"   # paused in ArcNave
    arcnave.reflect_now(fleet)
    assert fleet.get(t["id"])["status"] == "paused"
    arc.tm["inventory-sentry-5b7d"]["status"] = "active"   # restored in ArcNave: back on duty
    arcnave.reflect_now(fleet)
    assert fleet.get(t["id"])["status"] == "on_duty"
