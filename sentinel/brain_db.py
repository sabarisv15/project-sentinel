"""Thin SQLite access layer for the Sentinel brain.

Uses exactly the tables defined in CONTRACT.md (owned by infra's ``sentinel/store.py``).
``CREATE TABLE IF NOT EXISTS`` keeps this module usable standalone (tests, fixtures).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics(ts REAL, svc TEXT, name TEXT, value REAL);
CREATE INDEX IF NOT EXISTS ix_metrics ON metrics(svc, name, ts);
CREATE TABLE IF NOT EXISTS logs(ts REAL, svc TEXT, level TEXT, msg TEXT, json TEXT);
CREATE INDEX IF NOT EXISTS ix_logs ON logs(ts);
CREATE TABLE IF NOT EXISTS events(ts REAL, svc TEXT, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS incidents(id TEXT PRIMARY KEY, opened_ts REAL, closed_ts REAL,
  status TEXT, severity TEXT, title TEXT, services_json TEXT, rca_json TEXT, priority_score REAL);
CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, incident_id TEXT, ts REAL, kind TEXT,
  svc TEXT, params_json TEXT, status TEXT, approved_by TEXT, result_json TEXT, risk TEXT);
CREATE TABLE IF NOT EXISTS timeline(incident_id TEXT, ts REAL, actor TEXT, kind TEXT, text TEXT,
  evidence_json TEXT);
CREATE TABLE IF NOT EXISTS kb(id TEXT PRIMARY KEY, signature TEXT, title TEXT, root_cause TEXT,
  resolution TEXT, outcome TEXT, ts REAL);
"""


def default_path() -> str:
    return os.environ.get("SENTINEL_DB", os.path.join("var", "sentinel.db"))


def _loads(s: Any, default: Any) -> Any:
    if s is None or s == "":
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


class BrainDB:
    def __init__(self, path: str | None = None):
        self.timeline_hooks: list = []
        self.path = path or default_path()
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---- low level -------------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            rows = [dict(r) for r in cur.fetchall()]
        for r in rows:  # infra's store declares ids as TEXT; normalise numeric ids back to int
            for k in ("id", "incident_id"):
                v = r.get(k)
                if isinstance(v, str) and v.isdigit():
                    r[k] = int(v)
        return rows

    def _next_id(self, table: str) -> int:
        r = self.q(f"SELECT COALESCE(MAX(CAST(id AS INTEGER)), 0) + 1 AS n FROM {table}")
        return int(r[0]["n"])

    def x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur.lastrowid or 0

    # ---- telemetry -------------------------------------------------------
    def add_metric(self, svc: str, name: str, value: float, ts: float | None = None) -> None:
        self.x("INSERT INTO metrics VALUES(?,?,?,?)", (ts or time.time(), svc, name, float(value)))

    def add_metrics(self, rows: list[tuple[float, str, str, float]]) -> None:
        with self._lock:
            self._conn.executemany("INSERT INTO metrics VALUES(?,?,?,?)", rows)
            self._conn.commit()

    def add_log(self, svc: str, level: str, msg: str, raw: dict | None = None, ts: float | None = None) -> None:
        ts = ts or time.time()
        self.x("INSERT INTO logs VALUES(?,?,?,?,?)", (ts, svc, level, msg, json.dumps(raw or {"msg": msg})))

    def add_event(self, svc: str, kind: str, detail: str, ts: float | None = None) -> None:
        self.x("INSERT INTO events VALUES(?,?,?,?)", (ts or time.time(), svc, kind, detail))

    def metric_series(self, svc: str, name: str, since: float) -> list[dict]:
        return self.q("SELECT ts, value FROM metrics WHERE svc=? AND name=? AND ts>=? ORDER BY ts",
                      (svc, name, since))

    def metrics_since(self, since: float) -> list[dict]:
        return self.q("SELECT ts, svc, name, value FROM metrics WHERE ts>? ORDER BY ts", (since,))

    def latest_metrics(self, window_s: float = 30) -> dict[str, dict[str, float]]:
        rows = self.q(
            "SELECT m.svc, m.name, m.value, m.ts FROM metrics m JOIN (SELECT svc, name, MAX(ts) mts FROM metrics "
            "WHERE ts>=? GROUP BY svc, name) t ON m.svc=t.svc AND m.name=t.name AND m.ts=t.mts",
            (time.time() - window_s,))
        out: dict[str, dict[str, float]] = {}
        for r in rows:
            out.setdefault(r["svc"], {})[r["name"]] = r["value"]
        return out

    def logs_between(self, start: float, end: float, svcs: list[str] | None = None, min_level: str | None = None,
                     limit: int = 200) -> list[dict]:
        sql, args = "SELECT ts, svc, level, msg, json FROM logs WHERE ts>=? AND ts<=?", [start, end]
        if svcs:
            sql += " AND svc IN (%s)" % ",".join("?" * len(svcs))
            args += svcs
        if min_level:
            sql += " AND UPPER(level) IN ('WARN','WARNING','ERROR','FATAL','CRITICAL')"
        sql += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return self.q(sql, args)

    def events_between(self, start: float, end: float) -> list[dict]:
        return self.q("SELECT ts, svc, kind, detail FROM events WHERE ts>=? AND ts<=? ORDER BY ts", (start, end))

    # ---- incidents -------------------------------------------------------
    def _inc(self, r: dict) -> dict:
        r["services"] = _loads(r.pop("services_json", None), [])
        r["rca"] = _loads(r.pop("rca_json", None), None)
        return r

    def create_incident(self, title: str, severity: str, services: list[str], priority: float,
                        ts: float | None = None) -> int:
        with self._lock:
            iid = self._next_id("incidents")
            self.x("INSERT INTO incidents(id, opened_ts, closed_ts, status, severity, title, services_json, rca_json,"
                   " priority_score) VALUES(?,?,?,?,?,?,?,?,?)",
                   (iid, ts or time.time(), None, "open", severity, title, json.dumps(services), None, priority))
        return iid

    def update_incident(self, iid: int, **fields: Any) -> None:
        if not fields:
            return
        cols, args = [], []
        for k, v in fields.items():
            if k == "services":
                k, v = "services_json", json.dumps(v)
            elif k == "rca":
                k, v = "rca_json", json.dumps(v, default=str)
            cols.append(f"{k}=?")
            args.append(v)
        args.append(iid)
        self.x(f"UPDATE incidents SET {', '.join(cols)} WHERE id=?", args)

    def get_incident(self, iid: int) -> dict | None:
        rows = self.q("SELECT * FROM incidents WHERE id=?", (iid,))
        return self._inc(rows[0]) if rows else None

    def list_incidents(self, status: str | None = None, limit: int = 200) -> list[dict]:
        if status:
            sts = [s.strip() for s in status.split(",") if s.strip()]
            if sts == ["active"]:
                sts = ["open", "mitigating"]
            rows = self.q("SELECT * FROM incidents WHERE status IN (%s) ORDER BY CAST(id AS INTEGER) DESC LIMIT ?" % ",".join(
                "?" * len(sts)), (*sts, limit))
        else:
            rows = self.q("SELECT * FROM incidents ORDER BY CAST(id AS INTEGER) DESC LIMIT ?", (limit,))
        return [self._inc(r) for r in rows]

    # ---- actions ---------------------------------------------------------
    def _act(self, r: dict) -> dict:
        r["params"] = _loads(r.pop("params_json", None), {})
        r["result"] = _loads(r.pop("result_json", None), None)
        r["approval_required"] = bool(r["params"].get("approval_required")) if isinstance(r["params"], dict) else False
        r["approval_reason"] = r["params"].get("approval_reason") if isinstance(r["params"], dict) else None
        return r

    def create_action(self, incident_id: int, kind: str, svc: str, params: dict, status: str, risk: str,
                      ts: float | None = None) -> int:
        with self._lock:
            aid = self._next_id("actions")
            self.x("INSERT INTO actions(id, incident_id, ts, kind, svc, params_json, status, approved_by, result_json,"
                   " risk) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (aid, incident_id, ts or time.time(), kind, svc, json.dumps(params, default=str), status, None,
                    None, risk))
        return aid

    def update_action(self, aid: int, **fields: Any) -> None:
        cols, args = [], []
        for k, v in fields.items():
            if k == "params":
                k, v = "params_json", json.dumps(v, default=str)
            elif k == "result":
                k, v = "result_json", json.dumps(v, default=str)
            cols.append(f"{k}=?")
            args.append(v)
        args.append(aid)
        self.x(f"UPDATE actions SET {', '.join(cols)} WHERE id=?", args)

    def get_action(self, aid: int) -> dict | None:
        rows = self.q("SELECT * FROM actions WHERE id=?", (aid,))
        return self._act(rows[0]) if rows else None

    def list_actions(self, incident_id: int | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM actions WHERE 1=1", []
        if incident_id is not None:
            sql += " AND incident_id=?"
            args.append(incident_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        return [self._act(r) for r in self.q(sql + " ORDER BY CAST(id AS INTEGER)", args)]

    def count_actions_for_svc(self, svc: str, since: float) -> int:
        r = self.q("SELECT COUNT(*) n FROM actions WHERE svc=? AND ts>=? AND status IN "
                   "('approved','executing','succeeded','failed')", (svc, since))
        return int(r[0]["n"])

    # ---- timeline --------------------------------------------------------
    def add_timeline(self, incident_id: int, actor: str, kind: str, text: str, evidence: Any = None,
                     ts: float | None = None) -> dict:
        ts = ts or time.time()
        self.x("INSERT INTO timeline VALUES(?,?,?,?,?,?)",
               (incident_id, ts, actor, kind, text, json.dumps(evidence, default=str) if evidence is not None else None))
        entry = {"incident_id": incident_id, "ts": ts, "actor": actor, "kind": kind, "text": text,
                 "evidence": evidence}
        for h in list(getattr(self, "timeline_hooks", ())):  # ArcNave chat mirror; must never break the engine
            try:
                h(entry)
            except Exception:
                pass
        return entry

    def timeline(self, incident_id: int) -> list[dict]:
        rows = self.q("SELECT * FROM timeline WHERE incident_id=? ORDER BY ts, rowid", (incident_id,))
        for r in rows:
            r["evidence"] = _loads(r.pop("evidence_json", None), None)
        return rows

    # ---- kb --------------------------------------------------------------
    def add_kb(self, signature: str, title: str, root_cause: str, resolution: str, outcome: str,
               ts: float | None = None) -> int:
        with self._lock:
            kid = self._next_id("kb")
            self.x("INSERT INTO kb(id, signature, title, root_cause, resolution, outcome, ts) VALUES(?,?,?,?,?,?,?)",
                   (kid, signature, title, root_cause, resolution, outcome, ts or time.time()))
        return kid

    def list_kb(self, limit: int = 500) -> list[dict]:
        return self.q("SELECT * FROM kb ORDER BY CAST(id AS INTEGER) DESC LIMIT ?", (limit,))
