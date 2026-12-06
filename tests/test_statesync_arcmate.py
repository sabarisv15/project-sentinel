"""Regression: a user-created ArcMate and its chat must survive snapshot -> fresh boot (restore + seed + sync).

Live incident (rev 00042 -> 00043): "New Helper" vanished after a redeploy. The harness keeps teammates and chats in
ARCMATE_HOME/arcmate.sqlite, which had grown past SENTINEL_STATE_MAX_FILE_MB (50) and was silently skipped, so
the new instance booted with an empty harness and Sentinel re-created only the 5 seeded ArcMates.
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
