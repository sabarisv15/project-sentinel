"""Durable state for the single-instance Cloud Run deployment.

The container's state (Sentinel's SQLite under $SENTINEL_VAR plus $ARCMATE_HOME: teammates, sessions,
workspaces, schedules) lives on local disk, which a redeploy throws away. This module snapshots it to a
GCS bucket (or to a directory, e.g. a Cloud Run gcsfuse volume) and restores it on boot, before any
process starts.

* SQLite files are copied with the online backup API (consistent even while being written), never raw.
  SQLite never runs live on the bucket / gcsfuse; only finished snapshot tarballs land there.
* Snapshot = one tar.gz object `<prefix>/latest.tar.gz` (atomic replace; enable bucket versioning for
  history). Uploaded about every 60 s when the content changed, and on SIGTERM (Cloud Run gives 10 s).
* Deploy hand-off: during a redeploy the new instance starts while the old one still serves. The new one
  writes `<prefix>/handoff.json`; the old one sees it within ~5 s, uploads a final snapshot, says "done"
  and stops uploading (fenced). The new one then restores and takes the lease (`<prefix>/lease.json`).
  No fresh lease (cold start, crash) -> restore immediately.
* Reset for a clean demo: env SENTINEL_STATE_RESET=<any new value> (applied once per value: the value is
  recorded in `<prefix>/reset.json`), or POST /api/admin/state/reset (admin token) at runtime.

Env: SENTINEL_STATE_BUCKET (gs bucket name) or SENTINEL_STATE_DIR (directory backend),
     SENTINEL_STATE_PREFIX (default "sentinel-state"), SENTINEL_STATE_INTERVAL_S (60),
     SENTINEL_STATE_HANDOFF_WAIT_S (25), SENTINEL_STATE_MAX_FILE_MB (50), SENTINEL_STATE_MAX_MB (1024),
     SENTINEL_STATE_RESET.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from . import arcmate_export

SQLITE_MAGIC = b"SQLite format 3\x00"
# runtime-only / regenerated / demo-app data that must not be carried across deploys
EXCLUDE_TOP = {"run", "logs", "db", "deploy", "chaos", "loadgen.json", "tmp", "state-staging"}
EXCLUDE_NAMES = {"node_modules", "__pycache__", ".cache", ".venv", ".npm", ".pip-cache"}
EXCLUDE_SUFFIXES = ("-wal", "-shm", "-journal", ".sock", ".pid", ".lock", ".tmp", ".out")


def log(msg: str) -> None:
    print(f"[statesync] {msg}", flush=True)


# ------------------------------------------------------------------ backends
class DirBackend:
    """Objects as files in a directory (tests, or a gcsfuse / NFS volume mount). Atomic replace."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def get(self, name: str) -> bytes | None:
        p = self.root / name
        try:
            return p.read_bytes()
        except FileNotFoundError:
            return None

    def put(self, name: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp{os.getpid()}")
        tmp.write_bytes(data)
        os.replace(tmp, p)

    def describe(self) -> str:
        return f"dir:{self.root}"


class GCSBackend:
    """GCS JSON API via google-auth (metadata-server credentials on Cloud Run)."""

    API = "https://storage.googleapis.com"

    def __init__(self, bucket: str, session: Any = None, timeout: float = 30.0):
        self.bucket = bucket
        self._session = session
        self.timeout = timeout

    @property
    def session(self) -> Any:
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
            self._session = AuthorizedSession(creds)
        return self._session

    def get(self, name: str) -> bytes | None:
        url = f"{self.API}/storage/v1/b/{self.bucket}/o/{urllib.parse.quote(name, safe='')}"
        r = self.session.get(url, params={"alt": "media"}, timeout=self.timeout)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError(f"GCS GET {name}: HTTP {r.status_code} {r.text[:200]}")
        return r.content

    def put(self, name: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        url = f"{self.API}/upload/storage/v1/b/{self.bucket}/o"
        r = self.session.post(url, params={"uploadType": "media", "name": name}, data=data,
                              headers={"Content-Type": content_type}, timeout=max(self.timeout, 60))
        if r.status_code >= 400:
            raise RuntimeError(f"GCS PUT {name}: HTTP {r.status_code} {r.text[:200]}")

    def describe(self) -> str:
        return f"gs://{self.bucket}"


# ------------------------------------------------------------------ snapshot / restore
def is_sqlite(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def sqlite_backup(src: Path, dst: Path, timeout: float = 10.0) -> None:
    """Consistent copy of a (possibly live, WAL-mode) SQLite db using the online backup API."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=timeout)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
        d.execute("PRAGMA journal_mode=DELETE")  # self-contained file, no -wal needed on restore
        d.commit()
    finally:
        d.close()
        s.close()


def _excluded(rel: Path, top_level_excludes: bool) -> bool:
    parts = rel.parts
    if top_level_excludes and parts and (parts[0] in EXCLUDE_TOP or parts[0].startswith("state-staging")):
        return True
    if any(p in EXCLUDE_NAMES for p in parts):
        return True
    return rel.name.endswith(EXCLUDE_SUFFIXES) or ".tmp" in rel.suffixes


def collect(roots: dict[str, Path], max_file: int, skipped: list[str] | None = None) -> list[tuple[str, Path, Path]]:
    """-> [(archive name, absolute path, rel path)] sorted; skips symlinks, excluded and oversized files.
    SQLite databases are never skipped for size: they hold the ArcMates, chats and incidents (the harness's
    arcmate.sqlite easily passes 50 MB with traces and FTS indexes; skipping it silently lost every user ArcMate)."""
    out = []
    for key, root in roots.items():
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            reld = dp.relative_to(root)
            dirnames[:] = sorted(d for d in dirnames
                                 if not _excluded(reld / d, key == "var") and not (dp / d).is_symlink())
            for fn in sorted(filenames):
                p = dp / fn
                rel = reld / fn
                if p.is_symlink() or not p.is_file() or _excluded(rel, key == "var"):
                    continue
                try:
                    if p.stat().st_size > max_file and not is_sqlite(p):
                        log(f"skip {key}/{rel}: larger than {max_file >> 20} MB")
                        if skipped is not None:
                            skipped.append(f"{key}/{rel.as_posix()}")
                        continue
                except FileNotFoundError:
                    continue
                out.append((f"{key}/{rel.as_posix()}", p, rel))
    return out


def _file_digest(p: Path) -> bytes:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.digest()


def build_snapshot(roots: dict[str, Path], meta: dict[str, Any] | None = None, max_file_mb: int = 50,
                   max_total_mb: int = 1024) -> tuple[bytes, str, dict[str, Any]]:
    """Build a tar.gz of the state roots. Returns (bytes, content hash, manifest). Files are streamed into the
    archive (only the compressed result is held in memory)."""
    skipped: list[str] = []
    files = collect(roots, max_file_mb << 20, skipped)
    h = hashlib.sha256()
    manifest: dict[str, Any] = {"files": 0, "sqlite": [], "bytes": 0, "skipped": skipped, **(meta or {})}
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="statesync-") as td, \
            gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, compresslevel=6) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for i, (arc, p, _rel) in enumerate(files):
            try:
                st = p.stat()
                src = p
                if is_sqlite(p):
                    src = Path(td) / f"db{i}"
                    sqlite_backup(p, src)
                    manifest["sqlite"].append(arc)
                elif st.st_size <= 8 << 20:  # small file: copy first so size and content can't diverge
                    src = Path(td) / f"f{i}"
                    src.write_bytes(p.read_bytes())
                else:
                    src = Path(td) / f"f{i}"
                    shutil.copyfile(p, src)
            except FileNotFoundError:
                continue  # deleted while we walked
            size = src.stat().st_size
            manifest["bytes"] += size
            if manifest["bytes"] > max_total_mb << 20:
                raise RuntimeError(f"state larger than {max_total_mb} MB; refusing a partial snapshot")
            h.update(arc.encode() + b"\0" + _file_digest(src))
            ti = tarfile.TarInfo(arc)
            ti.size = size
            ti.mtime = int(st.st_mtime)
            ti.mode = 0o644
            with open(src, "rb") as f:
                tar.addfile(ti, f)
            src.unlink()
            manifest["files"] += 1
        mbytes = json.dumps(manifest, sort_keys=True).encode()
        ti = tarfile.TarInfo("MANIFEST.json")
        ti.size = len(mbytes)
        tar.addfile(ti, io.BytesIO(mbytes))
    digest = h.hexdigest()
    manifest["hash"] = digest
    return buf.getvalue(), digest, manifest


def restore_snapshot(data: bytes, roots: dict[str, Path]) -> dict[str, Any]:
    """Extract a snapshot into the roots (replacing entries that exist in the snapshot)."""
    manifest: dict[str, Any] = {}
    restored = 0
    for key, root in roots.items():
        root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="state-staging-", dir=str(next(iter(roots.values())))))
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            members = []
            for m in tar.getmembers():
                if m.name == "MANIFEST.json":
                    f = tar.extractfile(m)
                    manifest = json.loads(f.read()) if f else {}
                    continue
                key = m.name.split("/", 1)[0]
                if key not in roots or not m.isfile():
                    continue
                members.append(m)
            tar.extractall(staging, members=members, filter="data")
        for key, root in roots.items():
            src = staging / key
            if not src.exists():
                continue
            for dirpath, _dirs, files in os.walk(src):
                for fn in files:
                    sp = Path(dirpath) / fn
                    rel = sp.relative_to(src)
                    dp = root / rel
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    for suf in ("-wal", "-shm", "-journal"):
                        try:
                            (dp.parent / (dp.name + suf)).unlink()
                        except FileNotFoundError:
                            pass
                    os.replace(sp, dp)
                    restored += 1
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    manifest["restored"] = restored
    return manifest


def wipe(roots: dict[str, Path]) -> int:
    """Delete everything a snapshot would contain (used by reset). Runtime dirs are left alone."""
    n = 0
    for key, root in roots.items():
        if not root.exists():
            continue
        for child in list(root.iterdir()):
            rel = Path(child.name)
            if key == "var" and (child.name in EXCLUDE_TOP or child.name.startswith("state-staging")):
                continue
            if child.name in EXCLUDE_NAMES and key == "var":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except FileNotFoundError:
                    pass
            n += 1
            del rel
    return n


# ------------------------------------------------------------------ orchestration
def default_roots() -> dict[str, Path]:
    repo = Path(__file__).resolve().parent.parent
    var = Path(os.environ.get("SENTINEL_VAR") or (repo / "var")).resolve()
    home = Path(os.environ.get("ARCMATE_HOME") or (var / "arcmate")).resolve()
    roots = {"var": var}
    try:
        home.relative_to(var)  # inside var -> already covered
    except ValueError:
        roots["arcmate"] = home
    return roots


class StateSync:
    def __init__(self, backend: Any, roots: dict[str, Path] | None = None, prefix: str = "sentinel-state",
                 interval_s: float = 60.0, handoff_wait_s: float = 25.0, poll_s: float = 5.0,
                 instance_id: str | None = None, reset_token: str | None = None,
                 max_file_mb: int = 50, max_total_mb: int = 1024):
        self.backend = backend
        self.roots = roots or default_roots()
        self.prefix = prefix.strip("/")
        self.interval_s = interval_s
        self.handoff_wait_s = handoff_wait_s
        self.poll_s = poll_s
        self.instance = instance_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.reset_token = reset_token or None
        self.max_file_mb, self.max_total_mb = max_file_mb, max_total_mb
        self.started_ts = time.time()
        self.var = Path(self.roots.get("var") or default_roots()["var"])
        self.arcmate_home = Path(os.environ.get("ARCMATE_HOME") or (self.var / "arcmate")).resolve()
        self.export_enabled = os.environ.get("SENTINEL_STATE_ARCMATE_EXPORT", "1") != "0"
        self.last_export: dict[str, Any] | None = None
        self.last_reconcile: dict[str, Any] | None = None
        self.fenced = False  # another instance owns the state now -> never upload again
        self.can_upload = True  # False if restore failed (never overwrite good remote state with empty)
        self.last_hash: str | None = None
        self.last_upload_ts: float | None = None
        self.last_error: str | None = None
        self.last_restore: dict[str, Any] | None = None
        self.uploads = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -------- names
    def _n(self, leaf: str) -> str:
        return f"{self.prefix}/{leaf}"

    def _get_json(self, leaf: str) -> dict[str, Any] | None:
        raw = self.backend.get(self._n(leaf))
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def _put_json(self, leaf: str, obj: dict[str, Any]) -> None:
        self.backend.put(self._n(leaf), json.dumps(obj).encode(), "application/json")

    @classmethod
    def from_env(cls) -> "StateSync | None":
        bucket = os.environ.get("SENTINEL_STATE_BUCKET", "").strip()
        sdir = os.environ.get("SENTINEL_STATE_DIR", "").strip()
        if bucket:
            backend: Any = GCSBackend(bucket.removeprefix("gs://").strip("/"))
        elif sdir:
            backend = DirBackend(sdir)
        else:
            return None
        e = os.environ.get
        return cls(backend, prefix=e("SENTINEL_STATE_PREFIX", "sentinel-state"),
                   interval_s=float(e("SENTINEL_STATE_INTERVAL_S", "60")),
                   handoff_wait_s=float(e("SENTINEL_STATE_HANDOFF_WAIT_S", "25")),
                   reset_token=e("SENTINEL_STATE_RESET") or None,
                   max_file_mb=int(e("SENTINEL_STATE_MAX_FILE_MB", "50")),
                   max_total_mb=int(e("SENTINEL_STATE_MAX_MB", "1024")))

    # -------- boot
    def _retry(self, fn: Callable[[], Any], tries: int = 4) -> Any:
        delay = 1.0
        for i in range(tries):
            try:
                return fn()
            except Exception as e:
                if i == tries - 1:
                    raise
                log(f"retry after error: {e}")
                time.sleep(delay)
                delay *= 2

    def boot(self) -> dict[str, Any]:
        """Hand-off from a still-running previous instance, then restore. Call before starting processes."""
        t0 = time.time()
        try:
            lease = self._retry(lambda: self._get_json("lease.json"))
            if lease and lease.get("owner") != self.instance and time.time() - float(lease.get("ts", 0)) < \
                    max(3 * self.interval_s, 90):
                self._put_json("handoff.json", {"requester": self.instance, "ts": time.time(), "done": False})
                log(f"live owner {lease.get('owner')}; waiting up to {self.handoff_wait_s:.0f}s for its final snapshot")
                deadline = time.time() + self.handoff_wait_s
                while time.time() < deadline:
                    h = self._get_json("handoff.json") or {}
                    if h.get("requester") == self.instance and h.get("done"):
                        log(f"hand-off done by {h.get('by')}")
                        break
                    time.sleep(1.0)
                else:
                    log("hand-off timed out; restoring the last periodic snapshot")
            reset = self._get_json("reset.json") or {}
            if self.reset_token and reset.get("token") != self.reset_token:
                log(f"SENTINEL_STATE_RESET={self.reset_token!r} is new: starting with a clean state")
                self._take_lease()
                self._put_json("reset.json", {"token": self.reset_token, "ts": time.time(), "by": self.instance})
                self.last_restore = {"reset": True, "restored": 0}
                self.snapshot(force=True, reason="reset")
                return self.last_restore
            data = self._retry(lambda: self.backend.get(self._n("latest.tar.gz")))
            if data is None:
                log(f"no snapshot in {self.backend.describe()}/{self.prefix} yet; starting fresh")
                self.last_restore = {"restored": 0, "fresh": True}
            else:
                m = restore_snapshot(data, self.roots)
                self.last_hash = m.get("hash")
                log(f"restored {m.get('restored')} files ({len(data) >> 10} KiB, taken {m.get('ts_iso', '?')} by "
                    f"{m.get('instance', '?')}) in {time.time() - t0:.1f}s; sqlite: {', '.join(m.get('sqlite') or []) or 'none'}")
                self.last_restore = m
                if self.export_enabled:
                    # the restored file may be staler than what the harness served: merge the API export
                    self.last_reconcile = arcmate_export.reconcile(self.var, self.arcmate_home)
                    m["reconciled"] = self.last_reconcile
            self._take_lease()
        except Exception as e:
            # never let an unreachable bucket overwrite good remote state with an empty one
            self.can_upload = False
            self.last_error = f"restore failed: {e}"
            self.last_restore = {"error": str(e)}
            log(f"RESTORE FAILED ({e}); continuing without persistence for this instance")
        return self.last_restore or {}

    def _take_lease(self) -> None:
        self._put_json("lease.json", {"owner": self.instance, "ts": time.time()})

    # -------- snapshot
    def _owner_ok(self) -> bool:
        if self.fenced or not self.can_upload:
            return False
        lease = self._get_json("lease.json") or {}
        if lease.get("owner") not in (None, self.instance):
            self.fenced = True
            log(f"lease taken by {lease.get('owner')}; this instance stops uploading")
            return False
        return True

    def snapshot(self, force: bool = False, reason: str = "periodic") -> dict[str, Any]:
        with self._lock:
            if not self._owner_ok():
                return {"ok": False, "detail": "fenced" if self.fenced else "uploads disabled (restore failed)"}
            t0 = time.time()
            try:
                meta = {"instance": self.instance, "ts": t0, "reason": reason,
                        "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))}
                if self.export_enabled and reason != "reset":  # a reset must not re-import the old harness
                    try:
                        self.last_export = arcmate_export.write_export(self.var, self.arcmate_home)
                    except Exception as e:  # never block the file snapshot on the export
                        self.last_export = {"error": str(e)}
                data, digest, manifest = build_snapshot(self.roots, meta, self.max_file_mb, self.max_total_mb)
                if digest == self.last_hash and not force:
                    self._take_lease()  # heartbeat
                    return {"ok": True, "detail": "unchanged", "hash": digest}
                self.backend.put(self._n("latest.tar.gz"), data, "application/gzip")
                self._take_lease()
                self.last_hash, self.last_upload_ts, self.last_error = digest, time.time(), None
                self.uploads += 1
                self.last_manifest = {"files": manifest["files"], "sqlite": manifest["sqlite"],
                                      "bytes": manifest["bytes"], "skipped": manifest["skipped"],
                                      "gz_bytes": len(data)}
                log(f"{reason} snapshot: {manifest['files']} files ({len(manifest['sqlite'])} sqlite: "
                    f"{', '.join(manifest['sqlite'])}), {len(data) >> 10} KiB in {time.time() - t0:.1f}s"
                    + (f"; skipped {manifest['skipped']}" if manifest["skipped"] else ""))
                return {"ok": True, "detail": "uploaded", "hash": digest, "bytes": len(data),
                        "files": manifest["files"]}
            except Exception as e:
                self.last_error = f"{reason} snapshot failed: {e}"
                log(self.last_error)
                return {"ok": False, "detail": self.last_error}

    def _check_handoff(self) -> None:
        if self.fenced:
            return
        h = self._get_json("handoff.json") or {}
        if h.get("requester") and h.get("requester") != self.instance and not h.get("done") and \
                float(h.get("ts", 0)) > self.started_ts:
            log(f"hand-off requested by {h['requester']}: final snapshot")
            r = self.snapshot(force=False, reason="handoff")
            self.fenced = True
            self._put_json("handoff.json", {**h, "done": True, "by": self.instance, "ok": r.get("ok"),
                                            "done_ts": time.time()})

    def loop(self) -> None:
        next_snap = time.time() + self.interval_s
        while not self._stop.wait(self.poll_s):
            try:
                self._check_handoff()
                if not self.fenced and time.time() >= next_snap:
                    next_snap = time.time() + self.interval_s
                    self.snapshot()
            except Exception as e:
                self.last_error = f"loop: {e}"
                log(self.last_error)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self.loop, name="statesync", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def final(self, budget_s: float = 6.0) -> dict[str, Any]:
        """SIGTERM path: one last snapshot within the time budget (Cloud Run grants 10 s)."""
        self.stop()
        res: dict[str, Any] = {"ok": False, "detail": "timed out"}

        def go() -> None:
            res.update(self.snapshot(reason="sigterm"))

        t = threading.Thread(target=go, daemon=True)
        t.start()
        t.join(budget_s)
        log(f"final snapshot: {res.get('detail')}")
        return res

    def reset(self) -> dict[str, Any]:
        """Wipe local state and upload the empty snapshot (caller stops/starts the processes)."""
        n = wipe(self.roots)
        (self.var / arcmate_export.EXPORT_NAME).unlink(missing_ok=True)
        self.fenced = False
        self.can_upload = True
        self._take_lease()
        r = self.snapshot(force=True, reason="reset")
        log(f"reset: wiped {n} entries; {r.get('detail')}")
        return {"ok": r.get("ok", False), "wiped": n, "snapshot": r}

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "backend": self.backend.describe(), "prefix": self.prefix,
                "instance": self.instance, "interval_s": self.interval_s, "fenced": self.fenced,
                "uploads_enabled": self.can_upload, "uploads": self.uploads,
                "last_upload_ts": self.last_upload_ts, "last_hash": self.last_hash,
                "last_error": self.last_error, "last_restore": {k: v for k, v in (self.last_restore or {}).items()
                                                                if k != "sqlite"},
                "last_snapshot": getattr(self, "last_manifest", None),
                "arcmate_export": self.last_export, "arcmate_reconcile": self.last_reconcile,
                "arcmate_procs": arcmate_export.diagnose(self.arcmate_home),
                "roots": {k: str(v) for k, v in self.roots.items()}}
