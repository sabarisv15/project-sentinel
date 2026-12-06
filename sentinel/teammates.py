"""Fleet of ArcMate teammates: each teammate owns a monitoring scope, gets incidents routed to it, and runs a cheap
proactive baseline sweep on a schedule. Persisted in the brain SQLite DB (tables teammates, teammate_activity,
incident_assignments). All public methods are thread-safe via BrainDB's lock.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from .topology import TOPOLOGY

SCHEMA = """
CREATE TABLE IF NOT EXISTS teammates(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, role TEXT, color TEXT,
  scope_json TEXT, autonomy TEXT, schedule_json TEXT, instructions TEXT, status TEXT, created_ts REAL,
  enabled INTEGER, current_incident_id INTEGER, incidents_handled INTEGER DEFAULT 0, auto_resolved INTEGER DEFAULT 0,
  mttr_total_s REAL DEFAULT 0, successes INTEGER DEFAULT 0, spend_usd REAL DEFAULT 0, last_sweep_ts REAL DEFAULT 0,
  meta_json TEXT);
CREATE TABLE IF NOT EXISTS teammate_activity(id INTEGER PRIMARY KEY AUTOINCREMENT, teammate_id INTEGER, ts REAL,
  kind TEXT, text TEXT, severity TEXT, incident_id INTEGER, data_json TEXT);
CREATE INDEX IF NOT EXISTS ix_tm_act ON teammate_activity(teammate_id, ts);
CREATE TABLE IF NOT EXISTS incident_assignments(incident_id INTEGER, teammate_id INTEGER, role TEXT, ts REAL,
  closed_ts REAL, outcome TEXT, auto INTEGER);
CREATE INDEX IF NOT EXISTS ix_inc_asg ON incident_assignments(incident_id);
"""

STATUSES = ("on_duty", "investigating", "waiting_on_you", "paused")
AUTONOMY = ("autonomous", "recommend")
SIGNALS = ("latency", "errors", "cpu", "memory", "pool", "availability", "deploy", "cost", "capacity")
SWEEP_COST_USD = 0.001
INCIDENT_COST_USD = 0.05
DEFAULT_SCHEDULE = [{"job": "baseline_sweep", "every_s": 300}]

SEED = [
    {"name": "Payments On-call", "role": "On-call engineer for the payments service", "color": "#20808D",
     "scope": {"services": ["payments"], "signals": []}},
    {"name": "Edge & Orders Guardian", "role": "Guards the edge gateway and the orders flow", "color": "#A84B2F",
     "scope": {"services": ["gateway", "orders"], "signals": []}},
    {"name": "Database Guardian", "role": "Owns the database proxy and inventory data paths", "color": "#1B474D",
     "scope": {"services": ["dbproxy", "inventory"], "signals": []}},
    {"name": "Release Guard", "role": "Watches every deploy and rolls back bad releases", "color": "#944454",
     "scope": {"services": [], "signals": ["deploy"]}},
    {"name": "Cost & Capacity Analyst", "role": "Recommends right-sizing and capacity changes", "color": "#6E5A1E",
     "scope": {"services": [], "signals": ["cost", "capacity"]}, "autonomy": "recommend",
     "schedule": [{"job": "baseline_sweep", "every_s": 900}]},
]

# SLO thresholds for the baseline sweep
SLO_P95_MS = 500.0
SLO_ERR = 0.02
RSS_SLOPE_MB_PER_MIN = 5.0


def _loads(s: Any, default: Any) -> Any:
    try:
        return json.loads(s) if s else default
    except (TypeError, ValueError):
        return default


def incident_signals(title: str, anomalies: list[dict] | None = None) -> set[str]:
    t = (title or "").lower() + " " + " ".join(str(a.get("metric", "")) + " " + str(a.get("message", ""))
                                               for a in (anomalies or [])).lower()
    out = set()
    for key, sig in (("latency", "latency"), ("p95", "latency"), ("error", "errors"), ("cpu", "cpu"),
                     ("rss", "memory"), ("memory", "memory"), ("pool", "pool"), ("down", "availability"),
                     ("deploy", "deploy"), ("version", "deploy"), ("release", "deploy"),
                     ("replica", "capacity"), ("capacity", "capacity"), ("cost", "cost")):
        if key in t:
            out.add(sig)
    return out


_FAULT_SIGNALS = {"cpu_spike": ("cpu",), "memory_leak": ("memory",), "latency": ("latency",),
                  "error_burst": ("errors",), "crash": ("availability",), "bad_deploy": ("deploy",),
                  "db_pool_exhaustion": ("pool",), "dependency_timeout": ("latency",)}

def _dn(name: str | None) -> str:
    """The friendly ArcNave name judges see (Payments On-call, Database Guardian...); custom names pass through."""
    try:
        from .plain import display_name
        return display_name(name) or str(name or "")
    except Exception:
        return str(name or "")


def public_ref(ref: dict | None) -> dict | None:
    """Teammate ref for incidents / timeline consumers: ``name`` is the friendly name, ``fleet_name`` the registry one."""
    if not ref:
        return ref
    return ref | {"name": ref.get("display_name") or _dn(ref.get("name")), "fleet_name": ref.get("name")}


SEED_SLUGS = {"Payments On-call": "payments-oncall", "Edge & Orders Guardian": "edge-orders",
              "Database Guardian": "db-guardian", "Release Guard": "release-guard",
              "Cost & Capacity Analyst": "cost-capacity"}


def slug_for(name: str) -> str:
    """Stable human id used by the eval/UI (seeded teammates have fixed slugs)."""
    return SEED_SLUGS.get(name) or re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "teammate"


META_KEYS = ("created_by", "thresholds", "auto_heal", "critical_requires_human", "escalation", "maintenance_window",
             "onboarding_sid")
_DEFAULT: "Fleet | None" = None
_CONSULT_LOCK = threading.Lock()


def get_registry() -> "Fleet":
    """The process-wide fleet (the engine's, once it has started). Used by sentinel/onboarding.py."""
    global _DEFAULT
    if _DEFAULT is None:
        from .brain_db import BrainDB
        _DEFAULT = Fleet(BrainDB())
    return _DEFAULT


def create_teammate(body: dict) -> dict:
    """Module-level create used by the onboarding adapter: persists to SQLite and runs the first sweep."""
    return get_registry().create(body)


def _arcmate_enabled() -> bool:
    return os.environ.get("SENTINEL_TEAMMATE_ARCMATE", "1") != "0"


class Fleet:
    def __init__(self, db, bus=None, ask_fn=None, consult_fn=None, register: bool = False):
        global _DEFAULT
        self.db = db
        self.activity_hooks: list = []
        # availability_fn(teammate_id) -> False when the matching ArcMate is paused, archived or deleted in ArcNave
        # (sentinel.arcnave installs it); routing then skips it and open incidents are handed to the next best
        self.availability_fn = None
        self.bus = bus
        self.ask_fn = ask_fn
        self.consult_fn = consult_fn  # (question, session_id) -> answer dict | None; default: ArcMate session
        with db._lock:
            db._conn.executescript(SCHEMA)
            cols = {r[1] for r in db._conn.execute("PRAGMA table_info(teammates)")}
            if "meta_json" not in cols:
                db._conn.execute("ALTER TABLE teammates ADD COLUMN meta_json TEXT")
            db._conn.commit()
        self.seed()
        if register:
            _DEFAULT = self

    # ------------------------------------------------------------------ helpers
    def _publish(self, kind: str, data: dict) -> None:
        if self.bus is not None:
            try:
                self.bus.publish(kind, data)
            except Exception:
                pass

    def _row(self, r: dict) -> dict:
        n = r["incidents_handled"] or 0
        return {"id": int(r["id"]), "slug": slug_for(r["name"]), "name": r["name"], "role": r["role"] or "", "color": r["color"] or "#20808D",
                "scope": _loads(r["scope_json"], {"services": [], "signals": []}),
                "autonomy": r["autonomy"] or "autonomous", "schedule": _loads(r["schedule_json"], []),
                "instructions": r["instructions"] or "", "status": r["status"], "enabled": bool(r["enabled"]),
                "created_ts": r["created_ts"], "current_incident_id": r["current_incident_id"],
                "current_incident": f"INC-{r['current_incident_id']}" if r["current_incident_id"] else None,
                "stats": {"incidents_handled": n, "auto_resolved": r["auto_resolved"] or 0,
                          "mttr_s": round(r["mttr_total_s"] / n, 1) if n else None,
                          "success_rate": round((r["successes"] or 0) / n, 3) if n else None,
                          "spend_usd": round(r["spend_usd"] or 0.0, 4)},
                "meta": _loads(r.get("meta_json"), {})}

    def seed(self) -> None:
        if self.db.q("SELECT COUNT(*) n FROM teammates")[0]["n"]:
            return
        for s in SEED:
            self.create(s, sweep=False)

    @staticmethod
    def validate(body: dict, partial: bool = False) -> dict:
        out: dict[str, Any] = {}
        if not partial or "name" in body:
            name = str(body.get("name") or "").strip()
            if not name:
                raise ValueError("name required")
            out["name"] = name[:80]
        for k in ("role", "instructions", "color"):
            if k in body:
                out[k] = str(body[k] or "")[:2000]
        if "scope" in body:
            sc = body["scope"] or {}
            if not isinstance(sc, dict):
                raise ValueError("scope must be an object")
            svcs = [str(s) for s in sc.get("services") or []]
            bad = [s for s in svcs if s not in TOPOLOGY.nodes]
            if bad:
                raise ValueError(f"unknown services: {bad}")
            sigs = [str(s) for s in sc.get("signals") or []]
            if [s for s in sigs if s not in SIGNALS]:
                raise ValueError(f"signals must be among {list(SIGNALS)}")
            out["scope"] = {"services": svcs, "signals": sigs}
        if "autonomy" in body:
            if body["autonomy"] not in AUTONOMY:
                raise ValueError("autonomy must be autonomous|recommend")
            out["autonomy"] = body["autonomy"]
        if "schedule" in body:
            sch = body["schedule"] or []
            if not isinstance(sch, list):
                raise ValueError("schedule must be a list")
            out["schedule"] = [{"job": str(j.get("job") or "baseline_sweep"),
                                "every_s": max(10, int(j.get("every_s") or 300))} for j in sch]
        if "enabled" in body:
            out["enabled"] = bool(body["enabled"])
        meta = {k: body[k] for k in META_KEYS if k in body}
        if meta:
            out["meta"] = meta
        return out

    def available(self, tid: int) -> bool:
        fn = self.availability_fn
        if fn is None:
            return True
        try:
            return bool(fn(int(tid)))
        except Exception:
            return True  # never let an ArcNave hiccup stop incident routing

    def _active(self) -> list[dict]:
        return [t for t in self.list() if t["enabled"] and t["status"] != "paused" and self.available(t["id"])]

    def handoff_unavailable(self) -> list[dict]:
        """Open incidents whose owner became unavailable (ArcMate paused/archived/deleted) go to the next-best
        available teammate; with none left the incident is unowned (the mirror posts it to the Overview)."""
        moved = []
        rows = self.db.q("SELECT a.incident_id, a.teammate_id FROM incident_assignments a JOIN incidents i "
                         "ON i.id = a.incident_id WHERE a.role='owner' AND a.closed_ts IS NULL AND i.status IN "
                         "('open','mitigating','investigating')")
        for r in rows:
            iid, tid = r["incident_id"], r["teammate_id"]
            old = self.get(tid)
            if old is not None and old["enabled"] and old["status"] != "paused" and self.available(tid):
                continue
            inc = self.db.get_incident(iid) or {}
            services = inc.get("services") or []
            head = (inc.get("title") or "").split(":", 1)[0].strip()
            root = (inc.get("rca") or {}).get("root_cause_service") or (head if head in services else None) or (
                services[0] if services else None)
            active = [t for t in self._active() if t["id"] != tid]
            best, score = self._best(active, root, incident_signals(inc.get("title") or "", None))
            if best is None:  # next best: anyone scoped to one of the incident's services
                best = next((t for t in active if set(t["scope"].get("services") or []) & set(services)), None)
            self.db.x("UPDATE incident_assignments SET role='consult' WHERE incident_id=? AND teammate_id=?",
                      (iid, tid))
            why = f"{old['name'] if old else 'the owner'} is unavailable"
            if best is None:
                self.db.add_timeline(iid, "fleet", "unowned", f"INC-{iid} is unowned: {why} and no other ArcMate "
                                                             "covers it", {"from_teammate_id": tid})
                moved.append({"incident_id": iid, "from": tid, "to": None})
                continue
            if self.db.q("SELECT 1 FROM incident_assignments WHERE incident_id=? AND teammate_id=?", (iid, best["id"])):
                self.db.x("UPDATE incident_assignments SET role='owner' WHERE incident_id=? AND teammate_id=?",
                          (iid, best["id"]))
            else:
                self.db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES(?,?,?,?)",
                          (iid, best["id"], "owner", time.time()))
            self.db.add_timeline(iid, "fleet", "assigned", f"assigned to {_dn(best['name'])} ({why})",
                                 {"teammate_id": best["id"], "from_teammate_id": tid})
            self.activity_add(best["id"], "assigned", f"Took over INC-{iid}: {why}", "warn", iid)
            self.set_status(best["id"], "investigating", iid)
            moved.append({"incident_id": iid, "from": tid, "to": best["id"]})
        return moved

    # ------------------------------------------------------------------ CRUD
    def list(self) -> list[dict]:
        return [self._row(r) for r in self.db.q("SELECT * FROM teammates ORDER BY id")]

    def get(self, tid: int) -> dict | None:
        rows = self.db.q("SELECT * FROM teammates WHERE id=?", (tid,))
        return self._row(rows[0]) if rows else None

    def create(self, body: dict, sweep: bool = True) -> dict:
        v = self.validate(body)
        now = time.time()
        tid = self.db.x("INSERT INTO teammates(name, role, color, scope_json, autonomy, schedule_json, instructions,"
                        " status, created_ts, enabled, last_sweep_ts, meta_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (v["name"], v.get("role", ""), v.get("color") or "#20808D",
                         json.dumps(v.get("scope", {"services": [], "signals": []})), v.get("autonomy", "autonomous"),
                         json.dumps(v.get("schedule", DEFAULT_SCHEDULE)), v.get("instructions", ""), "on_duty", now,
                         1, now if sweep else 0, json.dumps(v.get("meta", {}), default=str)))
        self.activity_add(tid, "status", "On duty", "info")
        if sweep:
            self.sweep(tid, now)
        t = self.get(tid)
        self._publish("teammate", t)
        return t

    def update(self, tid: int, body: dict) -> dict | None:
        if self.get(tid) is None:
            return None
        v = self.validate(body, partial=True)
        cols, args = [], []
        for k, val in v.items():
            if k in ("scope", "schedule", "meta"):
                k, val = k + "_json", json.dumps(val, default=str)
            elif k == "enabled":
                val = 1 if val else 0
            cols.append(f"{k}=?")
            args.append(val)
        if "enabled" in v:
            cols.append("status=?")
            args.append("on_duty" if v["enabled"] else "paused")
        if cols:
            self.db.x(f"UPDATE teammates SET {', '.join(cols)} WHERE id=?", (*args, tid))
        t = self.get(tid)
        self._publish("teammate", t)
        return t

    def delete(self, tid: int) -> bool:
        if self.get(tid) is None:
            return False
        self.db.x("UPDATE teammates SET enabled=0 WHERE id=?", (tid,))
        try:
            self.handoff_unavailable()  # its open incidents go to the next best ArcMate (or unowned) first
        except Exception:
            pass
        self.db.x("DELETE FROM teammates WHERE id=?", (tid,))
        self.db.x("DELETE FROM teammate_activity WHERE teammate_id=?", (tid,))
        return True

    def set_status(self, tid: int, status: str, incident_id: int | None = None, text: str | None = None) -> None:
        t = self.get(tid)
        if t is None or (t["status"] == "paused" and status != "on_duty"):
            return
        if t["status"] == status and t["current_incident_id"] == incident_id:
            return
        self.db.x("UPDATE teammates SET status=?, current_incident_id=? WHERE id=?", (status, incident_id, tid))
        if text:
            self.activity_add(tid, "status", text, "info", incident_id)
        self._publish("teammate", self.get(tid))

    def pause(self, tid: int) -> dict | None:
        if self.get(tid) is None:
            return None
        self.db.x("UPDATE teammates SET status='paused', enabled=0 WHERE id=?", (tid,))
        self.activity_add(tid, "status", "Paused", "info")
        try:
            self.handoff_unavailable()
        except Exception:
            pass
        t = self.get(tid)
        self._publish("teammate", t)
        return t

    def resume(self, tid: int) -> dict | None:
        if self.get(tid) is None:
            return None
        self.db.x("UPDATE teammates SET status='on_duty', enabled=1, current_incident_id=NULL WHERE id=?", (tid,))
        self.activity_add(tid, "status", "Back on duty", "info")
        t = self.get(tid)
        self._publish("teammate", t)
        return t

    # ------------------------------------------------------------------ activity
    def activity_add(self, tid: int, kind: str, text: str, severity: str = "info", incident_id: int | None = None,
                     data: dict | None = None) -> dict:
        ts = time.time()
        aid = self.db.x("INSERT INTO teammate_activity(teammate_id, ts, kind, text, severity, incident_id, data_json)"
                        " VALUES(?,?,?,?,?,?,?)", (tid, ts, kind, text, severity, incident_id,
                                                   json.dumps(data or {}, default=str)))
        a = {"id": aid, "teammate_id": tid, "ts": ts, "kind": kind, "text": text, "severity": severity,
             "incident_id": incident_id, "data": data or {}}
        self._publish("activity", a)
        for h in list(getattr(self, "activity_hooks", ())):  # ArcNave chat mirror (insights)
            try:
                h(a)
            except Exception:
                pass
        return a

    def activity(self, tid: int, limit: int = 50) -> list[dict]:
        rows = self.db.q("SELECT * FROM teammate_activity WHERE teammate_id=? ORDER BY id DESC LIMIT ?",
                         (tid, max(1, min(int(limit), 500))))
        for r in rows:
            r["data"] = _loads(r.pop("data_json", None), {})
        return rows

    def incidents(self, tid: int, limit: int = 50) -> list[dict]:
        out = []
        for a in self.db.q("SELECT * FROM incident_assignments WHERE teammate_id=? ORDER BY ts DESC LIMIT ?",
                           (tid, limit)):
            inc = self.db.get_incident(a["incident_id"]) or {}
            out.append({"incident_id": a["incident_id"], "role": a["role"], "title": inc.get("title"),
                        "status": inc.get("status"), "severity": inc.get("severity"),
                        "opened_ts": inc.get("opened_ts"), "closed_ts": inc.get("closed_ts")})
        return out

    def detail(self, tid: int) -> dict | None:
        t = self.get(tid)
        if t is None:
            return None
        return t | {"activity": self.activity(tid, 50), "incidents": self.incidents(tid)}

    # ------------------------------------------------------------------ routing
    def _score(self, t: dict, svc: str, signals: set[str]) -> int:
        sc = t["scope"]
        svcs, sigs = sc.get("services") or [], set(sc.get("signals") or [])
        if svcs and svc not in svcs:
            return 0
        if sigs and not (sigs & signals):
            return 0
        # a narrower (single-service) scope wins a tie: a user-created "Inventory Sentry" owns inventory incidents,
        # the broader built-in stays the fallback (built-in scopes don't overlap, so their routing is unchanged)
        return (4 if svcs else 1) + (2 if sigs else 0) + (1 if len(svcs) == 1 else 0)

    @staticmethod
    def _consult_match(t: dict, services: list[str], sigs: set[str]) -> bool:
        tsv = t["scope"].get("services") or []
        tsig = set(t["scope"].get("signals") or [])
        # service-scoped teammates whose services are touched, plus signal-only teammates (Release Guard on a
        # deploy, Cost & Capacity on capacity) whose signals match: a single-service bad deploy still gets a
        # second opinion from Release Guard
        return bool((tsv and set(tsv) & set(services)) or (not tsv and tsig and tsig & sigs))

    def _best(self, active: list[dict], root: str | None, sigs: set[str]) -> tuple[dict | None, int]:
        owner, best = None, 0
        for t in active:
            s = self._score(t, root, sigs) if root else 0
            if s > best:
                owner, best = t, s
        return owner, best

    def preview(self, root: str, signals: set[str], services: list[str] | None = None) -> tuple[dict | None, list]:
        """No-write routing preview: who would own (and be consulted on) an incident on ``root`` with ``signals``.
        Used by the judge chaos catalog to show the expected owner ArcMate per service x fault."""
        active = self._active()
        owner, _ = self._best(active, root, set(signals))
        consults = [t for t in active if (not owner or t["id"] != owner["id"])
                    and self._consult_match(t, services or [root], set(signals))]
        return owner, consults

    def route(self, incident_id: int, services: list[str], title: str = "", anomalies: list[dict] | None = None,
              root: str | None = None) -> dict:
        if self.db.q("SELECT 1 FROM incident_assignments WHERE incident_id=? LIMIT 1", (incident_id,)):
            return self.assignment(incident_id)
        # the incident title names the likely root ("inventory: latency (+2 impacted)"); the first anomaly is often
        # an upstream symptom (gateway/orders), so prefer the title's service when it is part of the incident
        head = (title or "").split(":", 1)[0].strip()
        if head in services:
            root = head
        root = root or (services[0] if services else None)
        sigs = incident_signals(title, anomalies)
        active = self._active()
        owner, _ = self._best(active, root, sigs)
        if owner is None and any(not self.available(t["id"]) for t in self.list()):
            # the natural owner's ArcMate is paused/archived/deleted: next best is anyone covering these services
            owner = next((t for t in active if set(t["scope"].get("services") or []) & set(services)), None)
        now = time.time()
        if owner is None and self.list():
            self.db.add_timeline(incident_id, "fleet", "unowned", f"INC-{incident_id} is unowned: no available "
                                                                 "ArcMate covers it", None)
        if owner:
            self.db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES(?,?,?,?)",
                      (incident_id, owner["id"], "owner", now))
            self.db.add_timeline(incident_id, "fleet", "assigned", f"assigned to {_dn(owner['name'])}",
                                 {"teammate_id": owner["id"]})
            self.activity_add(owner["id"], "assigned", f"Assigned INC-{incident_id}: {title}", "warn", incident_id)
            self.db.x("UPDATE teammates SET spend_usd=spend_usd+? WHERE id=?", (INCIDENT_COST_USD, owner["id"]))
            self.set_status(owner["id"], "investigating", incident_id)
        self._add_consult_rows(incident_id, active, services, sigs, title, owner, now)
        return self.assignment(incident_id)

    def _add_consult_rows(self, incident_id: int, active: list[dict], services: list[str], sigs: set[str],
                          title: str, owner: dict | None, now: float, skip: set[int] | None = None) -> list[dict]:
        consults = []
        for t in active:
            if (owner and t["id"] == owner["id"]) or (skip and t["id"] in skip):
                continue
            if self._consult_match(t, services, sigs):
                consults.append(t)
                self.db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES(?,?,?,?)",
                          (incident_id, t["id"], "consult", now))
                self.db.add_timeline(incident_id, "fleet", "consult", f"consulting {_dn(t['name'])}",
                                     {"teammate_id": t["id"]})
                self.activity_add(t["id"], "consult", f"Consulted on INC-{incident_id}: {title}", "info",
                                  incident_id)
        return consults

    def add_consults(self, incident_id: int, services: list[str], title: str = "",
                     anomalies: list[dict] | None = None, arcmate: bool = True, reown: bool = True) -> list[dict]:
        """Re-evaluate consults once an incident's scope or title has grown (correlated services, RCA naming a
        bad deploy). Idempotent: only teammates not yet on the incident are added, and only they are consulted."""
        head = (title or "").split(":", 1)[0].strip()
        inc = self.db.get_incident(incident_id) or {}
        if reown and head in services and not inc.get("rca"):
            # pre-RCA the title's service is the likely root: hand ownership to the best-scoped teammate for it
            self.on_rca(incident_id, {"root_cause_service": head, "fault": ""})
        with _CONSULT_LOCK:  # RCA can be posted from several threads; never add the same teammate twice
            rows = self.db.q("SELECT teammate_id FROM incident_assignments WHERE incident_id=?", (incident_id,))
            if not rows:
                return []
            have = {r["teammate_id"] for r in rows}
            owner = self.assignment(incident_id).get("owner") or None
            active = self._active()
            new = self._add_consult_rows(incident_id, active, services, incident_signals(title, anomalies), title,
                                         owner, time.time(), skip=have)
        if not new:
            return []
        return self.consult(incident_id, title, arcmate, only={t["id"] for t in new})

    def assignment(self, incident_id: int) -> dict:
        owner, consults = None, []
        for a in self.db.q("SELECT * FROM incident_assignments WHERE incident_id=? ORDER BY ts", (incident_id,)):
            t = self.get(a["teammate_id"])
            if t is None:
                continue
            ref = {"id": t["id"], "slug": t["slug"], "name": t["name"], "color": t["color"],
                   "display_name": _dn(t["name"])}
            if a["role"] == "owner":
                owner = ref
            else:
                consults.append(ref)
        return {"owner": owner, "consults": consults}

    def _add_consult(self, incident_id: int, t: dict, why: str) -> None:
        self.db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES(?,?,?,?)",
                  (incident_id, t["id"], "consult", time.time()))
        self.db.add_timeline(incident_id, "fleet", "consult", f"consulting {_dn(t['name'])}",
                             {"teammate_id": t["id"], "why": why})
        self.activity_add(t["id"], "consult", f"Consulted on INC-{incident_id}: {why}", "info", incident_id)

    def on_rca(self, incident_id: int, rca: dict, arcmate: bool = False) -> dict:
        """Once the root cause is known: the root-cause service's owner leads (reassign if needed), and a deploy
        fault (bad_deploy / rollback) brings in the deploy-signal teammates (Release Guard) as consults."""
        root = rca.get("root_cause_service")
        fault = str(rca.get("fault") or "")
        rows = self.db.q("SELECT * FROM incident_assignments WHERE incident_id=?", (incident_id,))
        if not rows:
            return self.assignment(incident_id)
        on_it = {r["teammate_id"]: r["role"] for r in rows}
        cur = next((r["teammate_id"] for r in rows if r["role"] == "owner"), None)
        active = self._active()
        if root:
            # score with the incident's signals so a teammate scoped to (root, signal) beats a broader one that only
            # lists the service; ties keep the current owner, then the oldest teammate
            inc = self.db.get_incident(incident_id) or {}
            sigs = incident_signals(f"{inc.get('title') or ''} {fault}",
                                    [{"metric": e.get("metric", "")} for e in (rca.get("evidence") or [])
                                     if isinstance(e, dict)])

            def sc(t: dict) -> int:
                if not (t["scope"].get("services") and root in t["scope"]["services"]):
                    return 0
                return self._score(t, root, sigs) or self._score(t, root, set())

            best = max(active, key=lambda t: (sc(t), t["id"] == cur, -t["id"]), default=None)
            cur_t = next((t for t in active if t["id"] == cur), None)
            better = best is not None and sc(best) > 0 and (cur_t is None or sc(best) > sc(cur_t))
            if better and best["id"] != cur:
                if cur is not None:
                    self.db.x("UPDATE incident_assignments SET role='consult' WHERE incident_id=? AND teammate_id=?",
                              (incident_id, cur))
                    t = self.get(cur)
                    if t and t["current_incident_id"] == incident_id:
                        self.set_status(cur, "on_duty", None)
                if best["id"] in on_it:
                    self.db.x("UPDATE incident_assignments SET role='owner' WHERE incident_id=? AND teammate_id=?",
                              (incident_id, best["id"]))
                else:
                    self.db.x("INSERT INTO incident_assignments(incident_id, teammate_id, role, ts) VALUES(?,?,?,?)",
                              (incident_id, best["id"], "owner", time.time()))
                    on_it[best["id"]] = "owner"
                self.db.add_timeline(incident_id, "fleet", "assigned",
                                     f"assigned to {_dn(best['name'])} (root cause on {root})",
                                     {"teammate_id": best["id"], "from_teammate_id": cur, "root_cause_service": root})
                self.activity_add(best["id"], "assigned", f"Took over INC-{incident_id}: root cause on {root}",
                                  "warn", incident_id)
                self.set_status(best["id"], "investigating", incident_id)
        if "deploy" in fault or "rollback" in fault or "release" in fault:
            # deploy-signal teammates (Release Guard) join as consults and get a consult message (idempotent)
            inc = self.db.get_incident(incident_id) or {}
            svcs = list(dict.fromkeys((inc.get("services") or []) + ([root] if root else [])))
            self.add_consults(incident_id, svcs, inc.get("title") or f"{root}: {fault}", [{"metric": fault}], arcmate,
                              reown=False)
        return self.assignment(incident_id)

    def waiting(self, incident_id: int, waiting: bool = True) -> None:
        """Policy (#17): a teammate is only waiting_on_you when a CRITICAL action needs a human."""
        if waiting and not any(a.get("risk") == "critical" for a in self.db.list_actions(incident_id)
                               if a.get("status") in ("pending_approval", "pending")):
            return
        for a in self.db.q("SELECT * FROM incident_assignments WHERE incident_id=? AND role='owner'", (incident_id,)):
            self.set_status(a["teammate_id"], "waiting_on_you" if waiting else "investigating", incident_id,
                            f"Waiting on your approval for INC-{incident_id}" if waiting else None)

    def close(self, incident_id: int, outcome: str = "success") -> None:
        rows = self.db.q("SELECT * FROM incident_assignments WHERE incident_id=? AND closed_ts IS NULL",
                         (incident_id,))
        if not rows:
            return
        inc = self.db.get_incident(incident_id) or {}
        now = time.time()
        dur = max(0.0, (inc.get("closed_ts") or now) - (inc.get("opened_ts") or now))
        ok = outcome in ("success", "self-recovered", "transient")
        humans = [a for a in self.db.list_actions(incident_id)
                  if a.get("approved_by") and not str(a["approved_by"]).startswith("policy")]
        auto = ok and not humans
        for a in rows:
            self.db.x("UPDATE incident_assignments SET closed_ts=?, outcome=?, auto=? WHERE incident_id=? AND "
                      "teammate_id=?", (now, outcome, 1 if auto else 0, incident_id, a["teammate_id"]))
            if a["role"] != "owner":
                continue
            tid = a["teammate_id"]
            self.db.x("UPDATE teammates SET incidents_handled=incidents_handled+1, auto_resolved=auto_resolved+?,"
                      " mttr_total_s=mttr_total_s+?, successes=successes+? WHERE id=?",
                      (1 if auto else 0, dur, 1 if ok else 0, tid))
            self.activity_add(tid, "resolved", f"INC-{incident_id} closed ({outcome}) in {dur:.0f}s"
                              + (" - auto-resolved" if auto else ""), "info", incident_id,
                              {"outcome": outcome, "duration_s": dur, "auto": auto})
            t = self.get(tid)
            if t and t["status"] != "paused" and t["current_incident_id"] in (incident_id, None):
                self.set_status(tid, "on_duty", None)
        # anyone else still "working on" this incident (consults, a previous owner) goes back on duty too, so the
        # sidebar never keeps showing a resolved incident
        for r in self.db.q("SELECT id, status FROM teammates WHERE current_incident_id=?", (incident_id,)):
            if r["status"] != "paused":
                self.set_status(int(r["id"]), "on_duty", None)

    def brief(self, tid: int) -> str:
        """Session brief for the teammate's own ArcMate session (tm-<id>): role, scope, autonomy, instructions."""
        t = self.get(tid)
        if t is None:
            return ""
        svcs = ", ".join(t["scope"].get("services") or []) or "all services"
        sigs = ", ".join(t["scope"].get("signals") or []) or "all signals"
        auto = ("act autonomously within policy; wait for a human only on critical actions"
                if t["autonomy"] == "autonomous" else "recommend only; never execute actions yourself")
        return (f"You are {t['name']}, a Sentinel ArcMate teammate. Role: {t['role']}. Scope: services [{svcs}], "
                f"signals [{sigs}]. Autonomy: {auto}. Session {self.session_id(tid)} is yours: keep memory of your "
                f"scope across incidents. Instructions: {t['instructions'] or 'none'}")

    def consult(self, incident_id: int, title: str = "", arcmate: bool = True,
                only: set[int] | None = None) -> list[dict]:
        """Send the incident to each consulted teammate's own session; replies land in the incident timeline.
        ArcMate replies arrive asynchronously; without ArcMate a builtin scoped check answers (labelled)."""
        asg = self.assignment(incident_id)
        owner = (asg.get("owner") or {}).get("name", "the owner")
        out = []
        for c in asg.get("consults") or []:
            if only is not None and c["id"] not in only:
                continue
            q = (f"{self.brief(c['id'])}\n\nConsult request: INC-{incident_id} \"{title}\" is owned by {owner}. "
                 f"From your scope only, what do you see and what should {owner} know? Reply in 2-3 sentences.")
            if arcmate and _arcmate_enabled():
                th = threading.Thread(target=self._consult_one, args=(incident_id, c, q), daemon=True,
                                      name=f"consult-{incident_id}-{c['id']}")
                th.start()
                out.append({"teammate_id": c["id"], "async": True, "thread": th})
            else:
                out.append({"teammate_id": c["id"], "async": False, **self._consult_builtin(incident_id, c)})
        return out

    def _consult_one(self, incident_id: int, c: dict, q: str) -> None:
        ans = None
        try:
            if self.consult_fn is not None:
                ans = self.consult_fn(q, self.work_session_id(c["id"]))
            else:
                from .agents import arcmate_backend  # type: ignore
                ans = arcmate_backend.ask(q, session_hint=self.work_session_id(c["id"]), timeout_s=90)
        except Exception:
            ans = None
        if not ans or not ans.get("answer"):
            self._consult_builtin(incident_id, c)
            return
        text = str(ans["answer"])[:1500]
        self.db.add_timeline(incident_id, f"teammate:{c['name']}", "consult_reply", f"{c['name']}: {text}",
                             {"teammate_id": c["id"], "session": self.session_id(c["id"]),
                              "source": ans.get("source", "arcmate")})
        self.activity_add(c["id"], "reply", text, "info", incident_id, {"source": ans.get("source", "arcmate")})

    def _consult_builtin(self, incident_id: int, c: dict) -> dict:
        t = self.get(c["id"]) or {}
        findings = self._check(t) if t else []
        text = ("; ".join(f["text"] for f in findings[:4]) or "nothing abnormal in my scope") + \
            " (builtin check, ArcMate unavailable)"
        self.db.add_timeline(incident_id, f"teammate:{c['name']}", "consult_reply", f"{c['name']}: {text}",
                             {"teammate_id": c["id"], "source": "builtin"})
        self.activity_add(c["id"], "reply", text, "info", incident_id, {"source": "builtin"})
        return {"text": text}

    # ------------------------------------------------------------------ proactive loop
    def sweep(self, tid: int, now: float | None = None) -> list[dict]:
        """Cheap baseline sweep over the teammate's services -> insight activity records."""
        t = self.get(tid)
        if t is None:
            return []
        now = now or time.time()
        svcs = t["scope"].get("services") or list(TOPOLOGY.nodes)
        latest = self.db.latest_metrics(window_s=60)
        findings = self._check(t, now, latest)
        for f in findings:
            self.activity_add(tid, "insight", f["text"], f["severity"], None, f | {"source": "builtin-sweep"})
        checked = [s for s in svcs if s in latest]
        summary = (f"Baseline sweep: {len(checked)}/{len(svcs)} services reporting, "
                   + (f"{len(findings)} finding(s)" if findings else "all within SLO"))
        self.activity_add(tid, "sweep", summary, "warn" if findings else "info", None,
                          {"services": svcs, "findings": len(findings), "source": "builtin-sweep"})
        self.db.x("UPDATE teammates SET last_sweep_ts=?, spend_usd=spend_usd+? WHERE id=?",
                  (now, SWEEP_COST_USD, tid))
        return findings

    def _check(self, t: dict, now: float | None = None, latest: dict | None = None) -> list[dict]:
        """Deterministic scoped health check (no writes)."""
        now = now or time.time()
        svcs = t["scope"].get("services") or list(TOPOLOGY.nodes)
        sigs = set(t["scope"].get("signals") or [])
        latest = latest if latest is not None else self.db.latest_metrics(window_s=60)
        findings: list[dict] = []

        def add(svc, sev, text, **data):
            findings.append({"svc": svc, "severity": sev, "text": text, **data})

        for s in svcs:
            m = latest.get(s)
            if not m:
                continue
            if (not sigs or "availability" in sigs) and (m.get("up", 1) < 0.5 or m.get("health", 1) < 1):
                add(s, "crit" if m.get("up", 1) < 0.5 else "warn", f"{s} health is degraded", health=m.get("health"))
            p95 = m.get("latency_p95_ms")
            if p95 is not None and (not sigs or "latency" in sigs) and p95 > SLO_P95_MS:
                add(s, "warn", f"{s} p95 {p95:.0f}ms is above the {SLO_P95_MS:.0f}ms SLO", p95_ms=p95)
            er = m.get("error_rate")
            if er is not None and (not sigs or "errors" in sigs) and er > SLO_ERR:
                add(s, "warn", f"{s} error rate {er:.1%} is above {SLO_ERR:.0%}", error_rate=er)
            if not sigs or sigs & {"memory", "capacity"}:
                ser = self.db.metric_series(s, "rss_mb", now - 600)
                if len(ser) >= 5:
                    dt = (ser[-1]["ts"] - ser[0]["ts"]) / 60
                    slope = (ser[-1]["value"] - ser[0]["value"]) / dt if dt > 0 else 0
                    if slope > RSS_SLOPE_MB_PER_MIN:
                        add(s, "warn", f"{s} memory rising {slope:.1f} MB/min (possible leak)", rss_slope=slope)
            if sigs & {"cost", "capacity"}:
                cpu = m.get("cpu")
                if cpu is not None and cpu < 5 and (m.get("replicas") or 1) > 1:
                    add(s, "info", f"{s} is idle at {cpu:.1f}% CPU with spare replicas - consider scaling down",
                        cpu=cpu)
        return findings

    def tick(self, now: float | None = None) -> int:
        now = now or time.time()
        ran = 0
        for r in self.db.q("SELECT id, schedule_json, last_sweep_ts, enabled, status FROM teammates"):
            if not r["enabled"] or r["status"] == "paused" or not self.available(int(r["id"])):
                continue
            every = min([int(j.get("every_s") or 300) for j in _loads(r["schedule_json"], [])] or [0])
            if every and now - (r["last_sweep_ts"] or 0) >= every:
                self.sweep(int(r["id"]), now)
                ran += 1
        return ran

    # ------------------------------------------------------------------ chat + summary
    @staticmethod
    def work_session_id(tid: int) -> str:
        """Hidden ArcMate session for incident work (briefs, helpers, consults, scratch files): never shown in the
        ArcMate's chat (tm-<id>), which only gets Sentinel's plain-language cards. Viewable for debugging via the
        ArcMate sessions API (GET /v1/sessions/work-tm-<id>/messages)."""
        return "work-" + Fleet.session_id(tid)

    @staticmethod
    def session_id(tid: int) -> str:
        """Each teammate chats/investigates in its own ArcMate session inside arc-harness."""
        try:  # the ArcNave teammate id (same number unless the ArcMate build assigned its own)
            from .arcnave import arc_id
            return f"tm-{arc_id(tid)}"
        except Exception:
            return f"tm-{tid}"

    def scoped_question(self, tid: int, text: str) -> str | None:
        t = self.get(tid)
        if t is None:
            return None
        svcs = ", ".join(t["scope"].get("services") or []) or "all services"
        sigs = ", ".join(t["scope"].get("signals") or []) or "all signals"
        return (f"{self.brief(tid)}\nAnswer only about your scope (services [{svcs}], signals [{sigs}]).\n"
                f"Question: {text}")

    def message(self, tid: int, text: str) -> dict | None:
        q = self.scoped_question(tid, text)
        if q is None:
            return None
        self.activity_add(tid, "message", text[:1000], "info")
        ans = self.ask_fn(q, self.session_id(tid)) if self.ask_fn else {"answer": "", "evidence": [], "source": "none"}
        self.activity_add(tid, "reply", str(ans.get("answer", ""))[:2000], "info", None,
                          {"evidence": ans.get("evidence", [])})
        return {"answer": ans.get("answer", ""), "evidence": ans.get("evidence", []),
                "source": ans.get("source", "rules"), "teammate_id": tid, "session": self.session_id(tid)}

    def summary(self, now: float | None = None) -> dict:
        now = now or time.time()
        ts = self.list()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        auto = self.db.q("SELECT COUNT(*) n FROM incident_assignments WHERE role='owner' AND auto=1 AND closed_ts>=?",
                         (midnight,))[0]["n"]
        cnt = {s: sum(1 for t in ts if t["status"] == s) for s in STATUSES}
        return {"on_duty": cnt["on_duty"], "investigating": cnt["investigating"],
                "waiting_on_you": cnt["waiting_on_you"], "paused": cnt["paused"], "total": len(ts),
                "auto_resolved_today": auto}
