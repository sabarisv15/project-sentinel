#!/usr/bin/env python3
"""Rebuild a deleted ArcMate (profile + best-effort chat) from a state snapshot. OFFLINE ONLY.

Example: New Helper (new-helper-9518) was deleted in the UI at 05:18:34Z (DELETE /v1/teammates/... -> tombstone,
session messages removed). What's left in the snapshot tarball:
  var/arcnave_sync.json                                  name, role, instructions, scope (fleet sync record)
  var/arcmate/harness/trajectories/tm-<id>.jsonl         per turn: "task" (user text) and "final" (answer), with ts
  var/arcmate/harness/trajectories/tm-<id>.state.json    agent context (read for the model / extra profile bits)

  # look only (prints what would be rebuilt)
  python scripts/rebuild_arcmate.py --tar g20.tgz --id new-helper-9518
  # write an export file (arcmate_export.json format) and the POST body for /v1/teammates (restore: true)
  python scripts/rebuild_arcmate.py --tar g20.tgz --id new-helper-9518 --out nh.json
  # apply to a COPY of arcmate.sqlite while no harness has it open (removes the tombstone, adds rows)
  python scripts/rebuild_arcmate.py --tar g20.tgz --id new-helper-9518 --apply-db /tmp/arcmate.sqlite

The greeting and any non-final assistant messages are not recoverable (delete_session removed them).
Never run --apply-db against the live harness's DB: the harness holds one open connection and would not see it.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sentinel import arcmate_export as ax  # noqa: E402


class Src:
    """Files from a snapshot tarball (names like var/...) or from a var directory."""

    def __init__(self, tar: str | None, var: str | None):
        self.t = tarfile.open(tar, "r:gz") if tar else None
        self.var = Path(var) if var else None

    def read(self, rel: str) -> bytes | None:
        if self.t is not None:
            try:
                f = self.t.extractfile("var/" + rel)
            except KeyError:
                return None
            return f.read() if f else None
        p = self.var / rel
        return p.read_bytes() if p.is_file() else None


def _json(b: bytes | None) -> object:
    try:
        return json.loads(b) if b else None
    except ValueError:
        return None


def build(src: Src, aid: str) -> dict:
    sync = _json(src.read("arcnave_sync.json")) or {}
    rec = next((r for r in sync.values() if isinstance(r, dict) and r.get("arc_id") == aid), None)
    if rec is None:  # Sentinel-created mates: the key is the fleet id mapped in arcnave_ids.json
        ids = _json(src.read("arcnave_ids.json")) or {}
        fid = next((f for f, a in ids.items() if a == aid), None)
        rec = sync.get(fid) if fid else None
    rec = rec or {}
    w = rec.get("written") or {}
    sid = ax.SESSION_PREFIX + aid
    traj = (src.read(f"arcmate/harness/trajectories/{sid}.jsonl") or b"").decode("utf-8", "replace")
    state = _json(src.read(f"arcmate/harness/trajectories/{sid}.state.json"))
    msgs, ts0, ts1 = [], None, None
    for line in traj.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue  # a line cut by a crash
        ts = r.get("ts")
        if isinstance(ts, (int, float)):
            ts0 = ts if ts0 is None else min(ts0, ts)
            ts1 = ts if ts1 is None else max(ts1, ts)
        text = str(r.get("text") or "").strip()
        if r.get("kind") == "task" and text:
            msgs.append({"role": "user", "kind": "text", "text": text, "ts": ts, "files": [], "status": ""})
        elif r.get("kind") == "final" and text:
            msgs.append({"role": "assistant", "kind": "final", "text": text, "ts": ts, "files": [],
                         "status": "completed"})
    scope = w.get("scope")
    if isinstance(scope, dict):  # Sentinel's fleet scope -> the harness's one-line scope text
        scope = ", ".join(str(x) for k in ("services", "signals") for x in (scope.get(k) or []))
    created = rec.get("created") or ts0
    tm = {"id": aid, "workspace": "default", "name": w.get("name") or aid, "role": w.get("role") or "",
          "instructions": w.get("instructions") or "", "scope": scope or "",
          "created": created, "updated": ts1 or created}
    if isinstance(state, dict) and isinstance(state.get("model"), str):
        tm["model"] = state["model"]
    tm = {k: v for k, v in tm.items() if v not in (None, "")}
    return {"teammate": tm, "session": {"id": sid, "title": tm.get("name", aid), "created": created,
                                        "updated": ts1 or created},
            "messages": msgs, "_found": {"sync_record": bool(rec), "trajectory_lines": len(traj.splitlines()),
                                         "state_json": state is not None}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--tar", help="snapshot tarball (latest.tar.gz or a GCS generation)")
    g.add_argument("--var", help="a var directory (restored snapshot)")
    ap.add_argument("--id", required=True, help="ArcMate id, e.g. new-helper-9518")
    ap.add_argument("--out", help="write {export, post_body} JSON here")
    ap.add_argument("--apply-db", help="offline: merge into this arcmate.sqlite copy (removes the tombstone)")
    ap.add_argument("--force", action="store_true", help="apply even if an `arcmate serve` process has the DB open")
    a = ap.parse_args(argv)
    e = build(Src(a.tar, a.var), a.id)
    found = e.pop("_found")
    if not found["sync_record"] and not found["trajectory_lines"]:
        print(f"nothing found for {a.id} (no arcnave_sync.json record, no trajectory)", file=sys.stderr)
        return 2
    exp = {"teammates": [e], "deleted": []}
    post = {**{k: v for k, v in e["teammate"].items() if k not in ("created", "updated")}, "restore": True}
    print(json.dumps({"found": found, "teammate": e["teammate"], "messages": len(e["messages"]),
                      "first": [m["text"][:80] for m in e["messages"][:4]]}, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps({"export": exp, "post_body": post}, indent=2))
        print(f"wrote {a.out}")
    if a.apply_db:
        db = Path(a.apply_db).resolve()
        users = [f for f in ax.diagnose(db.parent)["serve_pids"]
                 if any(str(db) in t for t in _open_files(f))]
        if users and not a.force:
            print(f"refusing: arcmate serve pid(s) {users} have {db} open; stop the harness or use a copy",
                  file=sys.stderr)
            return 3
        r = ax.merge(exp, db, revive=(a.id,))
        print(f"applied to {db}: {r}")
    return 0


def _open_files(pid: int) -> list[str]:
    import os
    d = Path(f"/proc/{pid}/fd")
    out = []
    try:
        for fd in d.iterdir():
            try:
                out.append(os.readlink(fd))
            except OSError:
                pass
    except OSError:
        pass
    return out


if __name__ == "__main__":
    sys.exit(main())
