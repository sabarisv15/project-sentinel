"""Regression: a user-created ArcMate and its chat must survive snapshot -> fresh boot (restore + seed + sync).

Live incident (rev 00042 -> 00043): "New Helper" disappeared. Not a storage bug: it was deleted in the ArcNave UI
at 05:18:34Z (DELETE /v1/teammates/new-helper-9518 -> tombstone; its session messages removed), and every snapshot
held what the harness had committed (WAL mode: the main file's mtime stays at harness start). These tests pin that
down with the real binary (rows committed after boot are in the snapshot), keep the API-export belt-and-braces
(var/arcmate_export.json merged before the harness starts; tombstones respected), and cover the offline rebuild.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tarfile
import time
from pathlib import Path

import pytest
import requests

from sentinel import statesync as ss
from sentinel.statesync import DirBackend, StateSync

REPO = Path(__file__).resolve().parent.parent


def fake_harness_db(p: Path, pad_mb: int) -> None:
    """arcmate.sqlite shaped like arc-harness's (teammates + messages), padded past the per-file limit."""
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE teammates (id TEXT PRIMARY KEY, workspace TEXT, profile TEXT, created REAL, updated REAL)")
    c.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session TEXT, text TEXT)")
    c.execute("CREATE TABLE trace (id INTEGER PRIMARY KEY, blob BLOB)")
    c.execute("INSERT INTO teammates VALUES ('new-helper-1', 'default', ?, 1, 1)",
              (json.dumps({"name": "New Helper", "role": "mail"}),))
    c.execute("INSERT INTO messages(session, text) VALUES ('tm-new-helper-1', 'summarise my inbox please')")
    for _ in range(pad_mb):
        c.execute("INSERT INTO trace(blob) VALUES (?)", (os.urandom(1 << 20),))
    c.commit()
    c.close()


def test_big_sqlite_is_never_skipped_and_mate_survives_fresh_boot_with_seed(tmp_path, monkeypatch):
    from sentinel.brain_db import BrainDB
    from sentinel.teammates import Fleet

    var = tmp_path / "a" / "var"
    fake_harness_db(var / "arcmate" / "arcmate.sqlite", pad_mb=3)
    (var / "arcmate" / "big.log").write_bytes(b"x" * (2 << 20))  # big non-db file: skipped, and reported
    fleet = Fleet(BrainDB(str(var / "sentinel.db")))  # seeds the 5 built-ins
    seeded = len(fleet.list())
    mate = fleet.create({"name": "New Helper", "role": "mail", "scope": {"services": ["payments"]}}, sweep=False)

    store = tmp_path / "bucket"
    a = StateSync(DirBackend(store), roots={"var": var}, instance_id="A", max_file_mb=1)
    a.boot()
    r = a.snapshot()
    assert r["detail"] == "uploaded"

    # fresh container: restore first, then the services start and seed
    var2 = tmp_path / "b" / "var"
    b = StateSync(DirBackend(store), roots={"var": var2}, instance_id="B", handoff_wait_s=0.2, poll_s=0.05)
    m = b.boot()
    fleet2 = Fleet(BrainDB(str(var2 / "sentinel.db")))
    names = [t["name"] for t in fleet2.list()]
    assert len(names) == seeded + 1 and "New Helper" in names
    assert fleet2.get(mate["id"])["role"] == "mail"
    h = sqlite3.connect(var2 / "arcmate" / "arcmate.sqlite")
    assert json.loads(h.execute("SELECT profile FROM teammates").fetchone()[0])["name"] == "New Helper"
    assert h.execute("SELECT text FROM messages WHERE session='tm-new-helper-1'").fetchone()[0] == \
        "summarise my inbox please"
    assert "var/arcmate/arcmate.sqlite" in m["sqlite"] and "var/arcmate/arcmate.sqlite" in a.last_manifest["sqlite"]
    assert a.last_manifest["skipped"] == ["var/arcmate/big.log"]


def _arc_bin() -> str | None:
    for c in (os.environ.get("SENTINEL_ARC_BIN", ""), str(REPO / "vendor" / "arc" / "arc-rc1"), "/opt/arc/arc-rc1",
              "/tmp/arcbin/arc-rc1"):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Harness:
    def __init__(self, binary: str, home: Path, tmp: Path):
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        (tmp / "h").mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "HOME": str(tmp / "h"), "ARCMATE_HOME": str(home), "ARCNAVE_ROOT": str(Path(binary).parent),
               "ARCMATE_PORT": str(self.port), "QWEN_API_KEY": "placeholder", "ARCNAVE_SANDBOX_BACKEND": "unsafe",
               "ARCNAVE_ALLOW_UNSAFE_SANDBOX": "1"}
        env.pop("ARCMATE_TOKEN", None)
        self.p = subprocess.Popen([binary, "arcmate", "serve", "--config", str(REPO / "arcmate" / "sentinel.yaml")],
                                  cwd=str(Path(binary).parent), env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if requests.get(self.url + "/health", timeout=1).status_code == 200:
                    return
            except requests.RequestException:
                time.sleep(0.2)
        self.stop()
        pytest.skip("arc-harness did not start")

    def teammates(self) -> dict[str, dict]:
        r = requests.get(self.url + "/v1/teammates?all=1&archived=1", timeout=5).json()
        return {t["name"]: t for t in r["teammates"]}

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()


@pytest.mark.skipif(_arc_bin() is None, reason="arc-harness binary not available (scripts/fetch_arc.sh)")
def test_real_harness_mate_and_chat_survive_snapshot_restore_and_seed(tmp_path, monkeypatch):
    """Real arc-harness: seed sync, user creates a mate (with its first chat message), live snapshot, fresh boot
    (restore -> harness -> Sentinel seed + sync_teammates) -> the mate and its chat are still there."""
    from sentinel import arcnave
    from sentinel.brain_db import BrainDB
    from sentinel.teammates import Fleet

    binary = _arc_bin()
    store = tmp_path / "bucket"

    def boot(name: str):
        var = tmp_path / name / "var"
        monkeypatch.setenv("SENTINEL_VAR", str(var))
        s = StateSync(DirBackend(store), roots={"var": var}, instance_id=name, handoff_wait_s=0.2, poll_s=0.05)
        s.boot()
        h = Harness(binary, var / "arcmate", tmp_path / name)
        monkeypatch.setenv("ARCMATE_URL", h.url)
        arcnave._IDS.clear()
        fleet = Fleet(BrainDB(str(var / "sentinel.db")))  # Sentinel seed
        assert arcnave.sync_teammates(fleet.list())["ok"]
        return s, h, fleet

    a, ha, fleet = boot("a")
    try:
        seeded = set(ha.teammates())
        assert len(seeded) == len(fleet.list())
        r = requests.post(ha.url + "/v1/teammates", json={"name": "New Helper", "role": "mail"}, timeout=10).json()
        tid = r["teammate"]["id"]
        assert r["summary"]["msg_count"] >= 1
        chat_before = requests.get(f"{ha.url}/v1/teammates/{tid}", timeout=5).json()
        assert a.snapshot()["detail"] == "uploaded"  # while the harness is live (WAL), via the backup API
    finally:
        ha.stop()

    b, hb, fleet_b = boot("b")
    try:
        mates = hb.teammates()
        assert "New Helper" in mates and seeded <= set(mates) and len(mates) == len(seeded) + 1
        assert mates["New Helper"]["id"] == tid
        assert mates["New Helper"]["msg_count"] >= 1
        assert (mates["New Helper"].get("last_message") or {}).get("text")
        after = requests.get(f"{hb.url}/v1/teammates/{tid}", timeout=5).json()
        assert json.dumps(after.get("messages") or after.get("summary", {}).get("last_message"), sort_keys=True) == \
            json.dumps(chat_before.get("messages") or chat_before.get("summary", {}).get("last_message"),
                       sort_keys=True)
        # and a second sync (the seed reconcile loop) still leaves it alone
        assert arcnave.sync_teammates(fleet_b.list())["ok"]
        assert "New Helper" in hb.teammates()
    finally:
        hb.stop()
    data = (store / "sentinel-state" / "latest.tar.gz").read_bytes()
    assert "var/arcmate/arcmate.sqlite" in tarfile.open(fileobj=io.BytesIO(data), mode="r:gz").getnames()
    shutil.rmtree(tmp_path / "a", ignore_errors=True)


def _mk_harness_schema(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(db)
    c.executescript("""
CREATE TABLE teammates (id TEXT PRIMARY KEY, workspace TEXT, profile TEXT, created REAL, updated REAL);
CREATE TABLE teammate_tombstones (id TEXT PRIMARY KEY, name TEXT, ts REAL);
CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, project TEXT DEFAULT '', model TEXT DEFAULT '',
  created REAL, updated REAL, status TEXT DEFAULT 'idle');
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, role TEXT, kind TEXT, text TEXT,
  files TEXT DEFAULT '[]', ts REAL, status TEXT DEFAULT '');
INSERT INTO teammates VALUES ('sre-1', 'default', '{"id":"sre-1","name":"SRE"}', 1, 1);
INSERT INTO teammate_tombstones VALUES ('gone-1', 'Gone', 2);
INSERT INTO messages(session,role,kind,text,ts) VALUES ('tm-sre-1','assistant','final','hi',1.5);
""")
    c.commit()
    c.close()


def test_reconcile_adds_missing_mates_and_messages_only(tmp_path):
    from sentinel import arcmate_export as ax

    var = tmp_path / "var"
    home = var / "arcmate"
    _mk_harness_schema(home / "arcmate.sqlite")
    exp = {"deleted": [], "teammates": [
        {"teammate": {"id": "sre-1", "name": "SRE"}, "session": None,
         "messages": [{"role": "assistant", "kind": "final", "text": "hi", "ts": 1.5},
                      {"role": "user", "kind": "text", "text": "and later", "ts": 3.0}]},
        {"teammate": {"id": "new-helper-9518", "workspace": "default", "name": "New Helper", "role": "mail",
                      "created": 10.0, "updated": 11.0},
         "session": {"id": "tm-new-helper-9518", "title": "New Helper", "created": 10.0, "updated": 12.0},
         "messages": [{"role": "assistant", "kind": "final", "text": "Hi, I'm New Helper", "ts": 10.5,
                       "files": [], "status": ""},
                      {"role": "user", "kind": "text", "text": "summarise my inbox", "ts": 11.0}]},
        {"teammate": {"id": "gone-1", "name": "Gone"}, "session": None, "messages": []}]}
    (var / ax.EXPORT_NAME).write_text(json.dumps(exp))
    r = ax.reconcile(var, home)
    assert r["teammates"] == ["new-helper-9518"] and r["messages"] == 3
    c = sqlite3.connect(home / "arcmate.sqlite")
    ids = {x[0] for x in c.execute("SELECT id FROM teammates")}
    assert ids == {"sre-1", "new-helper-9518"}  # tombstoned mate not resurrected
    prof = json.loads(c.execute("SELECT profile FROM teammates WHERE id='new-helper-9518'").fetchone()[0])
    assert prof["name"] == "New Helper" and prof["role"] == "mail"
    assert [x[0] for x in c.execute("SELECT text FROM messages WHERE session='tm-new-helper-9518' ORDER BY id")] == \
        ["Hi, I'm New Helper", "summarise my inbox"]
    assert c.execute("SELECT count(*) FROM messages WHERE session='tm-sre-1'").fetchone()[0] == 2  # no duplicate
    assert c.execute("SELECT title FROM sessions WHERE id='tm-new-helper-9518'").fetchone()[0] == "New Helper"
    c.close()
    assert ax.reconcile(var, home) == {"teammates": [], "messages": 0}  # idempotent


def test_export_is_kept_when_harness_is_down_and_reset_drops_it(tmp_path, monkeypatch):
    from sentinel import arcmate_export as ax

    monkeypatch.setenv("ARCMATE_URL", f"http://127.0.0.1:{_free_port()}")  # nothing listens
    var = tmp_path / "var"
    (var / "arcmate").mkdir(parents=True)
    (var / ax.EXPORT_NAME).write_text('{"teammates": [{"teammate": {"id": "x"}}]}')
    s = StateSync(DirBackend(tmp_path / "b"), roots={"var": var}, instance_id="A")
    s.boot()
    assert s.snapshot()["detail"] == "uploaded"
    assert s.last_export == {"live": False}
    assert json.loads((var / ax.EXPORT_NAME).read_text())["teammates"][0]["teammate"]["id"] == "x"
    s.reset()
    assert not (var / ax.EXPORT_NAME).exists()


@pytest.mark.skipif(_arc_bin() is None, reason="arc-harness binary not available (scripts/fetch_arc.sh)")
def test_real_harness_stale_disk_db_is_rebuilt_from_live_export(tmp_path, monkeypatch):
    """The 00042 symptom with the real binary: the live harness serves New Helper, but arcmate.sqlite on disk is an
    older file (here: replaced under the running process, as a wipe/restore would do; the harness keeps writing to
    the unlinked inode). The file copy is stale; the API export is not. Fresh boot: restore -> reconcile ->
    harness -> New Helper and its chat are back."""
    from sentinel import arcmate_export as ax

    binary = _arc_bin()
    store = tmp_path / "bucket"
    var = tmp_path / "a" / "var"
    home = var / "arcmate"
    monkeypatch.setenv("SENTINEL_VAR", str(var))
    monkeypatch.setenv("ARCMATE_HOME", str(home))
    a = StateSync(DirBackend(store), roots={"var": var}, instance_id="a", handoff_wait_s=0.2, poll_s=0.05)
    a.boot()
    ha = Harness(binary, home, tmp_path / "a")
    monkeypatch.setenv("ARCMATE_URL", ha.url)
    try:
        requests.post(ha.url + "/v1/teammates", json={"name": "Old Mate", "role": "sre"}, timeout=10).raise_for_status()
        old = tmp_path / "old.sqlite"
        ss.sqlite_backup(home / "arcmate.sqlite", old)
        r = requests.post(ha.url + "/v1/teammates", json={"name": "New Helper", "role": "mail"}, timeout=10).json()
        tid = r["teammate"]["id"]
        chat = requests.get(f"{ha.url}/v1/sessions/tm-{tid}/messages", timeout=5).json()
        assert chat, "the harness greets a new mate with a first message"
        # the disk DB goes stale under the running harness
        for sfx in ("-wal", "-shm"):
            (home / f"arcmate.sqlite{sfx}").unlink(missing_ok=True)
        os.replace(old, home / "arcmate.sqlite")
        assert "New Helper" in ha.teammates()  # still served live
        assert tid not in (ax.disk_ids(home / "arcmate.sqlite") or set())
        d = ax.diagnose(home)
        assert ha.p.pid in d["serve_pids"] and any(f.startswith(f"{ha.p.pid}:") for f in d["stale_fds"])
        assert a.snapshot()["detail"] == "uploaded"
        assert a.last_export["missing_on_disk"] == [tid]
        assert "arcmate_procs" in a.status()
    finally:
        ha.stop()

    var2 = tmp_path / "b" / "var"
    home2 = var2 / "arcmate"
    monkeypatch.setenv("SENTINEL_VAR", str(var2))
    monkeypatch.setenv("ARCMATE_HOME", str(home2))
    b = StateSync(DirBackend(store), roots={"var": var2}, instance_id="b", handoff_wait_s=0.2, poll_s=0.05)
    m = b.boot()  # restore + reconcile, BEFORE the harness starts
    assert m["reconciled"]["teammates"] == [tid]
    hb = Harness(binary, home2, tmp_path / "b")
    try:
        mates = hb.teammates()
        assert {"Old Mate", "New Helper"} <= set(mates) and mates["New Helper"]["id"] == tid
        assert mates["New Helper"]["role"] == "mail" if "role" in mates["New Helper"] else True
        got = requests.get(f"{hb.url}/v1/sessions/tm-{tid}/messages", timeout=5).json()
        assert [(x["role"], x["text"]) for x in got] == [(x["role"], x["text"]) for x in chat]
    finally:
        hb.stop()


@pytest.mark.skipif(_arc_bin() is None, reason="arc-harness binary not available (scripts/fetch_arc.sh)")
def test_real_harness_row_committed_after_boot_is_in_the_snapshot(tmp_path):
    """The WAL is never checkpointed at this size, so arcmate.sqlite's mtime stays at harness start (the 00042 red
    herring); the backup API still sees every committed row."""
    var = tmp_path / "var"
    home = var / "arcmate"
    h = Harness(_arc_bin(), home, tmp_path)
    try:
        db = home / "arcmate.sqlite"
        m0 = db.stat().st_mtime_ns
        time.sleep(1.1)
        tid = requests.post(h.url + "/v1/teammates", json={"name": "Late Mate", "role": "qa"}, timeout=10).json()[
            "teammate"]["id"]
        data, _, man = ss.build_snapshot({"var": var})
        assert db.stat().st_mtime_ns == m0 and (home / "arcmate.sqlite-wal").stat().st_size > 0
    finally:
        h.stop()
    t = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    (tmp_path / "s.db").write_bytes(t.extractfile("var/arcmate/arcmate.sqlite").read())
    c = sqlite3.connect(tmp_path / "s.db")
    assert tid in {r[0] for r in c.execute("SELECT id FROM teammates")}
    assert c.execute("SELECT count(*) FROM messages WHERE session=?", (f"tm-{tid}",)).fetchone()[0] >= 1
    c.close()


@pytest.mark.skipif(_arc_bin() is None, reason="arc-harness binary not available (scripts/fetch_arc.sh)")
def test_rebuild_script_brings_back_a_ui_deleted_mate_offline(tmp_path):
    """New Helper was deleted in the UI (tombstone + session messages removed). scripts/rebuild_arcmate.py rebuilds it
    from arcnave_sync.json + its trajectory into an offline DB copy; a harness started on it serves it again."""
    import importlib.util

    var = tmp_path / "var"
    home = var / "arcmate"
    h = Harness(_arc_bin(), home, tmp_path / "1")
    try:
        r = requests.post(h.url + "/v1/teammates", json={"id": "new-helper-9518", "name": "New Helper", "role": "mail"},
                          timeout=10).json()
        assert r["teammate"]["id"] == "new-helper-9518"
        assert requests.delete(h.url + "/v1/teammates/new-helper-9518", timeout=10).status_code == 200
        assert "new-helper-9518" in requests.get(h.url + "/v1/teammates", timeout=5).json()["deleted"]
    finally:
        h.stop()
    (var / "arcnave_sync.json").write_text(json.dumps({"6": {
        "created": 1796533800.0, "state": "deleted", "imported": True, "arc_id": "new-helper-9518",
        "written": {"name": "New Helper", "role": "mail", "scope": {"services": ["gateway"], "signals": []}}}}))
    tr = home / "harness" / "trajectories"
    tr.mkdir(parents=True, exist_ok=True)
    (tr / "tm-new-helper-9518.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"t": 0, "ts": 1796533810.0, "kind": "session_start", "user": "u"},
        {"t": 1, "ts": 1796533811.0, "kind": "task", "text": "summarise my inbox"},
        {"t": 2, "ts": 1796533812.0, "kind": "tool", "name": "mail.search"},
        {"t": 9, "ts": 1796533869.0, "kind": "final", "text": "3 new mails, 1 needs a reply.", "stopped_by": "done"},
    ]) + "\n{\"cut")
    spec = importlib.util.spec_from_file_location("rebuild_arcmate", REPO / "scripts" / "rebuild_arcmate.py")
    rb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rb)
    out = tmp_path / "nh.json"
    assert rb.main(["--var", str(var), "--id", "new-helper-9518", "--out", str(out),
                    "--apply-db", str(home / "arcmate.sqlite")]) == 0
    post = json.loads(out.read_text())["post_body"]
    assert post["restore"] is True and post["name"] == "New Helper" and post["scope"] == "gateway"
    h2 = Harness(_arc_bin(), home, tmp_path / "2")
    try:
        d = requests.get(h2.url + "/v1/teammates", timeout=5).json()
        assert "new-helper-9518" not in d["deleted"]
        assert {t["id"]: t["name"] for t in d["teammates"]}["new-helper-9518"] == "New Helper"
        msgs = requests.get(h2.url + "/v1/sessions/tm-new-helper-9518/messages", timeout=5).json()
        assert [(m["role"], m["text"]) for m in msgs] == [("user", "summarise my inbox"),
                                                          ("assistant", "3 new mails, 1 needs a reply.")]
    finally:
        h2.stop()


def test_live_export_does_not_defeat_unchanged_snapshots(tmp_path, monkeypatch):
    """With a harness answering, two snapshots of the same state must hash the same (no timestamp in the export)."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/v1/teammates/"):
                b = {"teammate": {"id": "m1", "name": "Mate"}}
            elif self.path.endswith("/messages"):
                b = [{"id": 1, "role": "assistant", "kind": "final", "text": "hi", "ts": 1.0}]
            elif self.path.startswith("/v1/sessions/"):
                b = {"session": {"id": "tm-m1", "title": "", "created": 1.0, "updated": 1.0}}
            else:
                b = {"teammates": [{"id": "m1"}], "deleted": []}
            data = json.dumps(b).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("ARCMATE_URL", f"http://127.0.0.1:{srv.server_address[1]}")
        var = tmp_path / "var"
        (var / "arcmate").mkdir(parents=True)
        s = StateSync(DirBackend(tmp_path / "b"), roots={"var": var}, instance_id="A")
        s.boot()
        assert s.snapshot()["detail"] == "uploaded"
        assert s.last_export["live"] and s.last_export["teammates"] == 1
        assert s.snapshot()["detail"] == "unchanged"
    finally:
        srv.shutdown()
