"""SQLite store (WAL) for Sentinel. Schema per CONTRACT.md.

DB path: env SENTINEL_DB (default var/sentinel.db). Every helper opens short-lived
connections or takes an explicit one, so it is safe across processes.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

REPO = Path(__file__).resolve().parent.parent

SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics(ts REAL, svc TEXT, name TEXT, value REAL);
CREATE INDEX IF NOT EXISTS ix_metrics_svc_name_ts ON metrics(svc, name, ts);
CREATE INDEX IF NOT EXISTS ix_metrics_ts ON metrics(ts);
CREATE TABLE IF NOT EXISTS logs(ts REAL, svc TEXT, level TEXT, msg TEXT, json TEXT);
CREATE INDEX IF NOT EXISTS ix_logs_ts ON logs(ts);
CREATE INDEX IF NOT EXISTS ix_logs_svc_ts ON logs(svc, ts);
CREATE TABLE IF NOT EXISTS events(ts REAL, svc TEXT, kind TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS incidents(id TEXT PRIMARY KEY, opened_ts REAL, closed_ts REAL, status TEXT,
  severity TEXT, title TEXT, services_json TEXT, rca_json TEXT, priority_score REAL);
CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, incident_id TEXT, ts REAL, kind TEXT, svc TEXT,
  params_json TEXT, status TEXT, approved_by TEXT, result_json TEXT, risk TEXT);
CREATE TABLE IF NOT EXISTS timeline(incident_id TEXT, ts REAL, actor TEXT, kind TEXT, text TEXT, evidence_json TEXT);
CREATE INDEX IF NOT EXISTS ix_timeline_inc ON timeline(incident_id, ts);
CREATE TABLE IF NOT EXISTS kb(id TEXT PRIMARY KEY, signature TEXT, title TEXT, root_cause TEXT, resolution TEXT,
  outcome TEXT, ts REAL);
"""


def db_path() -> Path:
    return Path(os.environ.get("SENTINEL_DB", REPO / "var" / "sentinel.db"))


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=10.0, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA busy_timeout=10000")
    c.executescript(SCHEMA)
    return c


class Store:
    def __init__(self, path: str | Path | None = None):
        self.conn = connect(path)

    def close(self) -> None:
        self.conn.close()

    # ---- writes ----
    def add_metrics(self, rows: Iterable[tuple[float, str, str, float]]) -> None:
        with self.conn:
            self.conn.executemany("INSERT INTO metrics(ts,svc,name,value) VALUES (?,?,?,?)", list(rows))

    def add_logs(self, rows: Iterable[tuple[float, str, str, str, str]]) -> None:
        with self.conn:
            self.conn.executemany("INSERT INTO logs(ts,svc,level,msg,json) VALUES (?,?,?,?,?)", list(rows))

    def add_event(self, svc: str, kind: str, detail: str | dict, ts: float | None = None) -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail)
        with self.conn:
            self.conn.execute("INSERT INTO events(ts,svc,kind,detail) VALUES (?,?,?,?)",
                              (ts or time.time(), svc, kind, detail))

    def prune(self, retention_s: float) -> None:
        cut = time.time() - retention_s
        with self.conn:
            self.conn.execute("DELETE FROM metrics WHERE ts < ?", (cut,))
            self.conn.execute("DELETE FROM logs WHERE ts < ?", (cut,))

    # ---- reads ----
    def metrics(self, svc: str, name: str, since: float = 0.0, limit: int = 5000) -> list[dict[str, float]]:
        cur = self.conn.execute(
            "SELECT ts, value FROM metrics WHERE svc=? AND name=? AND ts>=? ORDER BY ts DESC LIMIT ?",
            (svc, name, since, limit))
        return [{"ts": r["ts"], "value": r["value"]} for r in reversed(cur.fetchall())]

    def latest(self, svc: str | None = None) -> dict[str, dict[str, float]]:
        """Latest value of every metric, keyed svc -> name -> value (last 60 s)."""
        q = ("SELECT m.svc, m.name, m.value FROM metrics m JOIN (SELECT svc, name, MAX(ts) AS ts FROM metrics "
             "WHERE ts > ? GROUP BY svc, name) x ON m.svc=x.svc AND m.name=x.name AND m.ts=x.ts")
        out: dict[str, dict[str, float]] = {}
        for r in self.conn.execute(q, (time.time() - 60,)):
            if svc and r["svc"] != svc:
                continue
            out.setdefault(r["svc"], {})[r["name"]] = r["value"]
        return out

    def logs(self, svc: str | None = None, since: float = 0.0, levels: Iterable[str] | None = None,
             limit: int = 200) -> list[dict[str, Any]]:
        q = "SELECT ts, svc, level, msg, json FROM logs WHERE ts>=?"
        args: list[Any] = [since]
        if svc:
            q += " AND svc=?"
            args.append(svc)
        if levels:
            lv = list(levels)
            q += f" AND level IN ({','.join('?' * len(lv))})"
            args.extend(lv)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in reversed(self.conn.execute(q, args).fetchall())]

    def events(self, since: float = 0.0, svc: str | None = None, kind: str | None = None,
               limit: int = 200) -> list[dict[str, Any]]:
        q = "SELECT ts, svc, kind, detail FROM events WHERE ts>=?"
        args: list[Any] = [since]
        if svc:
            q += " AND svc=?"
            args.append(svc)
        if kind:
            q += " AND kind=?"
            args.append(kind)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in reversed(self.conn.execute(q, args).fetchall())]
