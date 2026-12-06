"""Durable state: snapshot/restore via SQLite backup API, deploy hand-off, fencing, reset, GCS backend."""
from __future__ import annotations

import io
import json
import sqlite3
import tarfile
import gzip
import threading
import time
from pathlib import Path

import pytest

from sentinel import statesync as ss
from sentinel.statesync import DirBackend, GCSBackend, StateSync


def make_state(var: Path, home: Path) -> sqlite3.Connection:
    var.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(var / "sentinel.db")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")  # keep rows in the -wal file: a raw copy would lose them
    c.execute("CREATE TABLE incidents(id INTEGER, title TEXT)")
    c.execute("INSERT INTO incidents VALUES (1, 'db pool exhaustion')")
    c.commit()
    (home / "teammates").mkdir(parents=True)
    (home / "teammates" / "new-helper.json").write_text(json.dumps({"name": "New Helper"}))
    (home / "sessions").mkdir()
    (home / "sessions" / "s1.jsonl").write_text('{"role":"user","text":"hi"}\n')
    (home / "workspaces" / "s1" / "node_modules").mkdir(parents=True)
    (home / "workspaces" / "s1" / "node_modules" / "junk.js").write_text("x")
    (home / "workspaces" / "s1" / "notes.md").write_text("keep me")
    for d in ("run", "logs", "db", "deploy"):
        (var / d).mkdir(exist_ok=True)
        (var / d / "x.txt").write_text("runtime")
    return c


def roots(tmp: Path) -> dict[str, Path]:
    return {"var": tmp / "var", "arcmate": tmp / "home"}


def test_snapshot_roundtrip_uses_backup_api_and_excludes(tmp_path):
    c = make_state(tmp_path / "var", tmp_path / "home")
    assert (tmp_path / "var" / "sentinel.db-wal").stat().st_size > 0
    data, digest, man = ss.build_snapshot(roots(tmp_path), {"ts": 1})
    names = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz").getnames()
    assert "var/sentinel.db" in names and "arcmate/teammates/new-helper.json" in names
    assert "arcmate/workspaces/s1/notes.md" in names
    assert not any(n.endswith(("-wal", "-shm")) or "node_modules" in n or n.startswith(("var/run", "var/logs",
                   "var/db/", "var/deploy")) for n in names)
    assert man["sqlite"] == ["var/sentinel.db"]
    # identical content -> identical hash (drives "unchanged" skips)
    assert ss.build_snapshot(roots(tmp_path), {"ts": 2})[1] == digest
    c.close()

    new = tmp_path / "new"
    m = ss.restore_snapshot(data, roots(new))
    assert m["restored"] == 4
    rows = sqlite3.connect(new / "var" / "sentinel.db").execute("SELECT title FROM incidents").fetchall()
    assert rows == [("db pool exhaustion",)]
    assert json.loads((new / "home" / "teammates" / "new-helper.json").read_text())["name"] == "New Helper"
    assert not any(p.name.startswith("state-staging") for p in (new / "var").iterdir())


def test_restore_rejects_path_traversal(tmp_path):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz, tarfile.open(fileobj=gz, mode="w") as tar:
        for name in ("var/../../evil.txt", "/etc/evil", "var/ok.txt"):
            ti = tarfile.TarInfo(name)
            ti.size = 2
            tar.addfile(ti, io.BytesIO(b"hi"))
    with pytest.raises(Exception):
        ss.restore_snapshot(buf.getvalue(), roots(tmp_path))
    assert not (tmp_path.parent / "evil.txt").exists()


def mk(tmp: Path, store: Path, name: str, **kw) -> StateSync:
    return StateSync(DirBackend(store), roots=roots(tmp), instance_id=name, interval_s=kw.pop("interval_s", 60),
                     poll_s=kw.pop("poll_s", 0.1), handoff_wait_s=kw.pop("handoff_wait_s", 5), **kw)


def test_boot_fresh_snapshot_unchanged_and_fencing(tmp_path):
    store = tmp_path / "bucket"
    a = mk(tmp_path / "a", store, "A")
    assert a.boot()["fresh"]
    make_state(tmp_path / "a" / "var", tmp_path / "a" / "home").close()
    assert a.snapshot()["detail"] == "uploaded"
    assert a.snapshot()["detail"] == "unchanged"
    assert (store / "sentinel-state" / "latest.tar.gz").exists()
    # someone else took the lease -> A must never upload again
    DirBackend(store).put("sentinel-state/lease.json", json.dumps({"owner": "B", "ts": time.time()}).encode())
    assert a.snapshot(force=True)["detail"] == "fenced"


def test_deploy_handoff_carries_latest_writes(tmp_path):
    store = tmp_path / "bucket"
    a = mk(tmp_path / "a", store, "A")
    a.boot()
    c = make_state(tmp_path / "a" / "var", tmp_path / "a" / "home")
    a.snapshot()
    a.start()
    # a write after the last periodic snapshot (the case a plain restore-latest would lose)
    c.execute("INSERT INTO incidents VALUES (2, 'written during deploy')")
    c.commit()
    (tmp_path / "a" / "home" / "teammates" / "late.json").write_text("{}")
    b = mk(tmp_path / "b", store, "B")
    m = b.boot()
    a.stop()
    assert a.fenced and m["restored"] >= 5
    rows = sqlite3.connect(tmp_path / "b" / "var" / "sentinel.db").execute("SELECT id FROM incidents").fetchall()
    assert rows == [(1,), (2,)]
    assert (tmp_path / "b" / "home" / "teammates" / "late.json").exists()
    assert a.final(2)["detail"] == "fenced"  # old instance's SIGTERM must not clobber B
    assert json.loads((store / "sentinel-state" / "lease.json").read_text())["owner"] == "B"
    c.close()


def test_handoff_times_out_when_owner_is_gone(tmp_path):
    store = tmp_path / "bucket"
    a = mk(tmp_path / "a", store, "A")
    a.boot()
    make_state(tmp_path / "a" / "var", tmp_path / "a" / "home").close()
    a.snapshot()  # A "crashes" (no loop running) with a fresh lease
    b = mk(tmp_path / "b", store, "B", handoff_wait_s=1)
    t0 = time.time()
    assert b.boot()["restored"] >= 4 and time.time() - t0 < 5


def test_reset_token_applies_once(tmp_path):
    store = tmp_path / "bucket"
    a = mk(tmp_path / "a", store, "A")
    a.boot()
    make_state(tmp_path / "a" / "var", tmp_path / "a" / "home").close()
    a.snapshot()
    b = mk(tmp_path / "b", store, "B", reset_token="demo-1")
    assert b.boot()["reset"]
    assert not (tmp_path / "b" / "var" / "sentinel.db").exists()
    (tmp_path / "b" / "home" / "teammates").mkdir(parents=True)
    (tmp_path / "b" / "home" / "teammates" / "after-reset.json").write_text("{}")
    b.snapshot()
    c = mk(tmp_path / "c", store, "C", reset_token="demo-1", handoff_wait_s=0.5)  # same token: normal restore
    c.boot()
    assert (tmp_path / "c" / "home" / "teammates" / "after-reset.json").exists()
    assert not (tmp_path / "c" / "home" / "teammates" / "new-helper.json").exists()


def test_runtime_reset_wipes_state_but_not_runtime_dirs(tmp_path):
    store = tmp_path / "bucket"
    a = mk(tmp_path / "a", store, "A")
    a.boot()
    make_state(tmp_path / "a" / "var", tmp_path / "a" / "home").close()
    a.snapshot()
    r = a.reset()
    assert r["ok"] and r["snapshot"]["detail"] == "uploaded"
    assert not (tmp_path / "a" / "var" / "sentinel.db").exists()
    assert not (tmp_path / "a" / "home" / "teammates").exists()
    assert (tmp_path / "a" / "var" / "run" / "x.txt").exists()
    b = mk(tmp_path / "b", store, "B", handoff_wait_s=0.5)
    b.boot()
    assert not (tmp_path / "b" / "var" / "sentinel.db").exists()


def test_restore_failure_disables_uploads(tmp_path):
    class Broken(DirBackend):
        def get(self, name):
            raise RuntimeError("503 backend error")

    s = StateSync(Broken(tmp_path / "b"), roots=roots(tmp_path), instance_id="X")
    s._retry = lambda fn, tries=4: fn()  # no backoff sleeps in the test
    assert "error" in s.boot()
    assert not s.can_upload and s.snapshot(force=True)["ok"] is False
    assert not (tmp_path / "b" / "sentinel-state" / "latest.tar.gz").exists()


class FakeResp:
    def __init__(self, code, content=b""):
        self.status_code, self.content, self.text = code, content, content.decode(errors="replace")


class FakeSession:
    def __init__(self):
        self.objs, self.calls = {}, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, params))
        name = url.rsplit("/o/", 1)[1]
        import urllib.parse
        name = urllib.parse.unquote(name)
        return FakeResp(200, self.objs[name]) if name in self.objs else FakeResp(404, b"nope")

    def post(self, url, params=None, data=None, headers=None, timeout=None):
        self.calls.append(("POST", url, params))
        self.objs[params["name"]] = data
        return FakeResp(200, b"{}")


def test_gcs_backend_urls_and_404(tmp_path):
    sess = FakeSession()
    g = GCSBackend("proj-sentinel-state", session=sess)
    assert g.get("sentinel-state/latest.tar.gz") is None
    assert sess.calls[0][1] == ("https://storage.googleapis.com/storage/v1/b/proj-sentinel-state/o/"
                                "sentinel-state%2Flatest.tar.gz") and sess.calls[0][2] == {"alt": "media"}
    g.put("sentinel-state/lease.json", b"{}", "application/json")
    assert sess.calls[1][1] == "https://storage.googleapis.com/upload/storage/v1/b/proj-sentinel-state/o"
    assert sess.calls[1][2] == {"uploadType": "media", "name": "sentinel-state/lease.json"}
    assert g.get("sentinel-state/lease.json") == b"{}"

    class Err(FakeSession):
        def get(self, url, params=None, timeout=None):
            return FakeResp(403, b"denied")

    with pytest.raises(RuntimeError, match="403"):
        GCSBackend("b", session=Err()).get("x")


def test_from_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SENTINEL_STATE_BUCKET", raising=False)
    monkeypatch.delenv("SENTINEL_STATE_DIR", raising=False)
    assert StateSync.from_env() is None
    monkeypatch.setenv("SENTINEL_STATE_BUCKET", "gs://my-bucket/")
    monkeypatch.setenv("SENTINEL_STATE_RESET", "r1")
    s = StateSync.from_env()
    assert isinstance(s.backend, GCSBackend) and s.backend.bucket == "my-bucket" and s.reset_token == "r1"
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path / "v"))
    monkeypatch.setenv("ARCMATE_HOME", str(tmp_path / "v" / "arcmate"))
    assert set(ss.default_roots()) == {"var"}  # home inside var -> one root
    monkeypatch.setenv("ARCMATE_HOME", str(tmp_path / "elsewhere"))
    assert set(ss.default_roots()) == {"var", "arcmate"}


def test_supervisor_state_endpoints_and_reset(tmp_path, monkeypatch):
    import sys

    from sentinel.supervisor import Supervisor

    monkeypatch.setattr("sentinel.supervisor.VAR", tmp_path / "var")
    a = mk(tmp_path, tmp_path / "bucket", "A")
    a.boot()
    make_state(tmp_path / "var", tmp_path / "home").close()
    spec = {"api": {"cmd": [sys.executable, "-c", "import time; time.sleep(60)"], "kind": "infra"}}
    sup = Supervisor(spec, statesync=a)
    sup.start_all()
    try:
        assert sup.handle("GET", "/state")[1]["backend"].startswith("dir:")
        assert sup.handle("POST", "/state/snapshot")[1]["detail"] == "uploaded"
        pid = sup.procs["api"].status()["pid"]
        code, res = sup.handle("POST", "/state/reset")
        assert code == 202
        deadline = time.time() + 10
        while sup._resetting and time.time() < deadline:
            time.sleep(0.1)
        assert not (tmp_path / "var" / "sentinel.db").exists()
        st = sup.procs["api"].status()
        assert st["state"] == "running" and st["pid"] != pid
    finally:
        sup.stop_all()
    assert Supervisor({}, statesync=None).handle("POST", "/state/reset")[0] == 409


def test_supervisor_sigterm_path_takes_final_snapshot(tmp_path, monkeypatch):
    from sentinel.supervisor import Supervisor

    monkeypatch.setattr("sentinel.supervisor.VAR", tmp_path / "var")
    a = mk(tmp_path, tmp_path / "bucket", "A")
    a.boot()
    sup = Supervisor({}, statesync=a)
    t = threading.Thread(target=sup.run)
    monkeypatch.setattr("signal.signal", lambda *a_, **k: None)  # not main thread
    real_serve = sup.serve
    sup.serve = lambda: real_serve(port=0)  # a live stack may own :8090
    t.start()
    time.sleep(0.5)
    make_state(tmp_path / "var", tmp_path / "home").close()
    sup._stop.set()  # what the SIGTERM handler does
    t.join(10)
    data = (tmp_path / "bucket" / "sentinel-state" / "latest.tar.gz").read_bytes()
    assert "var/sentinel.db" in tarfile.open(fileobj=io.BytesIO(data), mode="r:gz").getnames()


def test_api_state_admin_requires_real_admin_token(monkeypatch):
    from starlette.requests import Request
    from fastapi import HTTPException

    from sentinel.api import require_state_admin

    def req(headers=None, host="1.2.3.4"):
        h = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        return Request({"type": "http", "method": "POST", "path": "/api/admin/state/reset", "headers": h,
                        "query_string": b"", "client": (host, 1)})

    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "s3cret")
    monkeypatch.setenv("SENTINEL_OPEN", "1")
    with pytest.raises(HTTPException) as e:
        require_state_admin(req())
    assert e.value.status_code == 401
    require_state_admin(req({"X-Sentinel-Token": "s3cret"}))
    monkeypatch.delenv("SENTINEL_ADMIN_TOKEN")
    with pytest.raises(HTTPException):
        require_state_admin(req())
    require_state_admin(req(host="127.0.0.1"))
