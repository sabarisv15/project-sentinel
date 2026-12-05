"""Sentinel engine: the self-healing control loop.

    telemetry -> Monitor (detect) -> Correlator (incident) -> Investigator (RCA) -> Remediator (policy-gated
    action) -> Verifier (recovery check; on failure try the next runbook) -> Reporter (incident report + KB)

Each incident has a blackboard record shared by the agents. Slow work (LLM, executor calls) runs in a worker
pool so the loop keeps detecting while an incident is being handled.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import llm
from .agents.blackboard import Blackboard, IncidentBoard
from .agents.investigator import RCAOut, build_context, finalize, investigate, signals
from .agents.monitor import Monitor
from .agents.remediator import Remediator
from .agents.reporter import Reporter
from .agents.verifier import Verifier
from .brain_db import BrainDB
from .bus import BUS, Bus
from .correlate import Correlator, priority, severity, title_for
from .detect import Detector
from .kb import KnowledgeBase
from .safeguards import Safeguards, load_policy
from .topology import TOPOLOGY

log = logging.getLogger("sentinel.engine")


def agent_backend() -> str:
    return os.environ.get("SENTINEL_AGENT_BACKEND", "builtin").lower()


def failure_reason(v: dict, need: int, window_s: float, res: dict) -> str:
    """Why verification failed. Never just echo the latest sample: it can be healthy (recovery came too late or was
    flapping), which produced the contradictory "did not restore health: all checks healthy"."""
    best = int(v.get("best_streak", v.get("healthy", 0)))
    parts = [f"only {best}/{need} consecutive healthy samples within {window_s:.0f}s"]
    if v.get("last_bad"):
        parts.append(f"last failing check: {v['last_bad']}")
    elif not res.get("ok"):
        parts.append(res.get("detail", ""))
    if res.get("ok"):
        parts.append("latest sample healthy (recovery late or flapping)")
    return "; ".join(p for p in parts if p)


class Engine:
    def __init__(self, db: BrainDB | None = None, bus: Bus = BUS, executor=None, policy: dict | None = None,
                 tick_s: float = 1.0, settle_s: float | None = None):
        self.db = db or BrainDB()
        self.bus = bus
        self.topo = TOPOLOGY
        self.policy = policy or load_policy()
        self.safe = Safeguards(self.policy, self.topo, self.db)
        self.kb = KnowledgeBase(self.db)
        self.detector = Detector()
        self.correlator = Correlator(self.topo)
        self.monitor = Monitor(self.db, bus, self.detector, self.correlator, self.topo)
        self.remediator = Remediator(self.db, bus, self.safe, executor, self.kb)
        self.verifier = Verifier(self.db, self.detector)
        self.reporter = Reporter(self.db, self.kb)
        self.board = Blackboard(self.db, bus)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sentinel-agent")
        self.tick_s = tick_s
        self.settle_s = float(os.environ.get("SENTINEL_SETTLE_S", settle_s if settle_s is not None else 4.0))
        vp = self.policy.get("verification", {})
        self.verify_grace = float(vp.get("grace_s", 4))
        self.verify_window = float(vp.get("window_s", 40))
        self.verify_n = int(vp.get("healthy_samples", 3))
        self.max_attempts = int(vp.get("max_attempts", 3))
        self.approval_timeout = float(self.policy.get("approval", {}).get("timeout_s", 900))
        self.recovered_quiet_s = float(os.environ.get("SENTINEL_AWAIT_RECOVERED_S", "60"))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_tick: float | None = None
        self.tick_errors = 0
        self._lock = threading.RLock()
        self.fleet = None
        try:
            from .teammates import Fleet
            self.fleet = Fleet(self.db, bus, register=True)
        except Exception:
            log.exception("fleet init failed")

    # ------------------------------------------------------------------ lifecycle
    def close_orphans(self) -> int:
        """Incidents left open by a previous engine process have no blackboard: close them."""
        n = 0
        for inc in self.db.list_incidents(status="open,mitigating"):
            if inc["id"] not in self.board.boards:
                self.db.update_incident(inc["id"], status="closed", closed_ts=time.time())
                self.db.add_timeline(inc["id"], "engine", "closed", "Closed on engine restart (stale incident)")
                self._fleet("close", inc["id"], "closed")
                n += 1
        return n

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.close_orphans()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="sentinel-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.tick()
            except Exception:
                self.tick_errors += 1
                log.exception("engine tick failed")
            self._stop.wait(max(0.05, self.tick_s - (time.time() - t0)))

    # ------------------------------------------------------------------ main loop
    def tick(self, now: float | None = None) -> None:
        with self._lock:
            now = now or time.time()
            self.last_tick = now
            for a in self.monitor.tick(now):
                self._correlate(a.to_dict())
            for b in list(self.board.active()):
                self._advance(b, now)
            self._fleet("tick", now)

    def _inc_event(self, iid: int) -> dict:
        """Incident payload for SSE: includes owner_teammate/consulted_teammates so list views stay in sync."""
        inc = self.db.get_incident(iid) or {}
        a = self._fleet("assignment", iid) if inc else None
        if a is not None:
            from .teammates import public_ref
            inc |= {"assignment": a, "owner_teammate": public_ref(a["owner"]),
                    "consulted_teammates": [public_ref(c) for c in a["consults"]]}
        return inc

    def _fleet(self, method: str, *args):
        """Call a Fleet hook; fleet failures must never break the engine loop."""
        if self.fleet is None:
            return None
        try:
            return getattr(self.fleet, method)(*args)
        except Exception:
            log.exception("fleet %s failed", method)
            return None

    DEPLOY_HORIZON_S = 300.0

    def _independent_root(self, ad: dict) -> str | None:
        """A service's own root signal that topology cannot explain: a deploy/version change on it shortly before its
        errors/outage. Such a service gets its own incident instead of being folded into another as "impacted"."""
        if ad.get("kind") in ("recovered", "predictive") or ad.get("metric") not in (
                "error_rate", "up", "health", "log_errors"):
            return None
        svc, ts = ad["svc"], ad.get("ts") or time.time()
        try:
            for e in self.db.events_between(ts - self.DEPLOY_HORIZON_S, ts + 5):
                if e["svc"] == svc and e["kind"] == "deploy":
                    return f"deploy {e['detail']}"
        except Exception:
            pass
        from .agents.investigator import _deploy_state
        d = _deploy_state(svc)
        dts = d.get("deployed_ts")
        if dts and ts - self.DEPLOY_HORIZON_S <= float(dts) <= ts + 5 and d.get("version") != d.get("previous"):
            return f"deploy {d.get('previous')}->{d.get('version')}"
        return None

    def _correlate(self, ad: dict) -> None:
        why = self._independent_root(ad)
        if why:
            ad = dict(ad, independent_root=why)
        g, new = self.correlator.ingest(ad)
        if g is None:
            if ad["kind"] != "recovered":
                # suppressed (post-resolution cooldown): forget the onset so it re-fires if it persists
                st = self.detector.states.get((ad["svc"], ad["metric"]))
                if st is not None:
                    st.active, st.streak, st.predicted = False, 0, False
            return
        sev = severity(g.anomalies)
        pr = priority(sev, g.services, g.anomalies, self.topo)
        title = title_for(g.anomalies, self.topo)
        if new:
            iid = self.db.create_incident(title, sev, list(g.services), pr, ts=ad["ts"])
            g.incident_id = iid
            b = IncidentBoard(iid, g.key, ad["ts"], services=list(g.services), severity=sev)
            self.board.boards[iid] = b
            self.board.post(iid, "monitor", "detected", f"Anomaly detected: {ad['message']}", [ad])
            self._fleet("route", iid, list(g.services), title, list(g.anomalies), ad.get("svc"))
            self._fleet("consult", iid, title, agent_backend() == "arcmate")
            self.bus.publish("incident", self._inc_event(iid) | {"phase": b.phase})
            self.safe.record("incident", "monitor", f"INC-{iid} opened: {title} ({sev}, priority {pr})")
            return
        b = self.board.get(g.incident_id) if g.incident_id else None
        if b is None:
            return
        changed = set(g.services) != set(b.services) or sev != b.severity
        b.services, b.severity = list(g.services), sev
        seen = b.notes.setdefault("seen", set())
        key = (ad["svc"], ad["metric"], ad["kind"])
        if ad["kind"] != "recovered" and key not in seen:
            seen.add(key)
            self.board.post(b.incident_id, "monitor", "correlated", f"Correlated: {ad['message']}", [ad])
        if changed:
            fields = {"services": b.services, "severity": sev, "priority_score": pr}
            if b.rca is None:
                fields["title"] = title
            self.db.update_incident(b.incident_id, **fields)
            self._fleet("add_consults", b.incident_id, list(b.services), fields.get("title") or title,
                        list(g.anomalies), agent_backend() == "arcmate")
            self.bus.publish("incident", self._inc_event(b.incident_id) | {"phase": b.phase})

    def _set_phase(self, b: IncidentBoard, phase: str, text: str | None = None, actor: str = "engine") -> None:
        prev = b.phase
        b.set_phase(phase)
        if phase == "awaiting_approval" and prev != phase:
            self._fleet("waiting", b.incident_id, True)
        elif prev == "awaiting_approval" and phase != prev:
            self._fleet("waiting", b.incident_id, False)
        if text:
            self.board.post(b.incident_id, actor, phase, text)
        status = {"remediating": "mitigating", "awaiting_approval": "mitigating", "executing": "mitigating",
                  "verifying": "mitigating"}.get(phase)
        if status:
            inc = self.db.get_incident(b.incident_id)
            if inc and inc["status"] == "open":
                self.db.update_incident(b.incident_id, status=status)
        self.bus.publish("incident", self._inc_event(b.incident_id) | {"phase": phase})

    def _submit(self, b: IncidentBoard, fn, *args) -> None:
        b.busy = True

        def run():
            try:
                fn(b, *args)
            except Exception as e:
                log.exception("agent job failed")
                self.board.post(b.incident_id, "engine", "error", f"agent error: {type(e).__name__}: {e}")
                if b.phase in ("investigating",):
                    b.set_phase("escalated")
            finally:
                b.busy = False
        self.pool.submit(run)

    def _group(self, b: IncidentBoard):
        return self.correlator.groups.get(b.group_key)

    def _all_recovered(self, b: IncidentBoard, quiet_s: float = 0) -> bool:
        g = self._group(b)
        if g is None:
            return False
        act = {(s, m) for s, m in self.detector.active() if s in g.services}
        if act:
            return False
        return time.time() - g.last_ts >= quiet_s

    def _advance(self, b: IncidentBoard, now: float) -> None:
        if b.busy:
            return
        if b.phase == "detecting":
            if self._all_recovered(b, quiet_s=6) and now - b.opened_ts > 8 and not any(
                    a["kind"] == "predictive" for a in (self._group(b).anomalies if self._group(b) else [])):
                return self._resolve(b, "self-recovered before investigation (transient)", outcome="transient")
            if now - b.opened_ts >= self.settle_s or b.severity == "sev1":
                self._set_phase(b, "investigating", "Investigator started root-cause analysis", "investigator")
                self._submit(b, self._job_investigate)
            return
        if b.phase in ("remediating", "awaiting_approval", "escalated"):
            if self._follow_actions(b, now):
                if b.phase == "awaiting_approval" and not b.busy:
                    self._awaiting_step(b)
                return
        if b.phase == "remediating":
            return self._next_option(b)
        if b.phase == "awaiting_approval":
            return self._awaiting_step(b)
        if b.phase == "verifying":
            return self._verify_step(b, now)
        if b.phase == "escalated":
            if self._all_recovered(b, quiet_s=20):
                self._resolve(b, "metrics recovered after escalation", outcome="self-recovered")
            return

    # ------------------------------------------------------------------ agents
    def _arcmate_rca(self, b: IncidentBoard, ctx: dict, rediagnose: bool = False) -> dict | None:
        """Ask ArcMate for an RCA, in the owning teammate's tm-<id> session when the incident has an owner.
        Returns a validated RCA or None (caller falls back to the builtin investigator)."""
        if agent_backend() != "arcmate":
            return None
        owner = (self._fleet("assignment", b.incident_id) or {}).get("owner")
        # the hidden work session: the brief, context JSON, helpers and scratch files never show in the ArcMate chat
        sid = self.fleet.work_session_id(owner["id"]) if owner and self.fleet is not None else (
            f"work-tm-{owner['id']}" if owner else None)
        from .teammates import _dn
        who = f" ({_dn(owner['name'])}, session {sid})" if owner else ""
        what = "re-diagnosis" if rediagnose else "investigation"
        self.board.post(b.incident_id, "engine", "delegated", f"Delegating {what} to ArcMate agents{who}")
        rca = None
        try:
            from .agents import arcmate_backend  # type: ignore
            prefix = (self._fleet("brief", owner["id"]) or "") if owner else ""
            if rediagnose:
                prefix += ("\n\nRE-DIAGNOSIS: the previous recovery did not restore health. Previous RCA: "
                           + json.dumps(ctx.get("previous_rca"), default=str) + ". Failed attempts: "
                           + json.dumps(ctx.get("failed_attempts"), default=str)[:1500]
                           + ". Submit a REVISED RCA (do not resubmit the same one) and propose a different fix.")
            kw: dict = {"session_id": sid, "brief_prefix": prefix.strip()} if owner else (
                {"brief_prefix": prefix.strip()} if prefix else {})
            if rediagnose:
                kw["require_new"] = True
            rca = arcmate_backend.investigate_incident(b.incident_id, ctx, timeout_s=240, **kw)
        except Exception as e:
            self.board.post(b.incident_id, "engine", "fallback", f"ArcMate unavailable ({type(e).__name__}: "
                                                                 f"{str(e)[:120]}); using builtin agents")
            return None
        if rca is None:
            if not any(t.get("kind") == "fallback" for t in self.db.timeline(b.incident_id)[-5:]):
                self.board.post(b.incident_id, "engine", "fallback", "ArcMate returned no RCA; using builtin agents "
                                                                   "(details: GET /api/arcmate/status)")
            return None
        try:
            return self.validate_rca(rca, ctx)
        except Exception as e:
            self.board.post(b.incident_id, "engine", "fallback", f"ArcMate RCA invalid ({e}); builtin")
            return None

    def _other_incidents(self, b: IncidentBoard) -> dict:
        """Roots/services owned by OTHER open incidents (independent root signals). The investigator must not take
        them as this incident's root or extra cause; they are diagnosed and remediated by their own incident."""
        me = self._group(b)
        mine = set(me.roots) if me else set()
        roots, svcs = set(), set()
        for g in self.correlator.open_groups():
            if me is not None and g.key == me.key:
                continue
            roots |= set(g.roots)
            svcs |= set(g.roots)
            if g.services:  # its likely origin: the deepest service (symptoms propagate upstream)
                svcs.add(max(g.services, key=lambda s: self.topo.depth(s)))
            ob = self.board.get(g.incident_id) if g.incident_id else None
            if ob is not None and ob.rca and ob.rca.get("root_cause_service"):
                svcs.add(ob.rca["root_cause_service"])
        return {"roots": sorted(roots - mine), "services": sorted(svcs - mine), "own_roots": sorted(mine)}

    def _job_investigate(self, b: IncidentBoard) -> None:
        g = self._group(b)
        ctx = build_context(self.db, b.incident_id, anomalies=g.anomalies if g else [])
        ctx["other_incidents"] = self._other_incidents(b)
        b.context = ctx
        rca = self._arcmate_rca(b, ctx)
        if rca is None:
            rca = investigate(ctx, use_llm=True)
        self._store_rca(b, rca)
        external = [a for a in self.db.list_actions(b.incident_id)]
        if external:
            b.notes["external_actions"] = True
            b.options = []
        else:
            b.options = self.remediator.plan(rca)
        self._set_phase(b, "remediating")

    def validate_rca(self, rca: dict, ctx: dict | None = None) -> dict:
        """Validate an externally produced RCA (strict schema) and normalise it."""
        base = {k: rca.get(k) for k in ("root_cause_service", "fault", "confidence", "summary", "evidence",
                                        "alternatives") if rca.get(k) is not None}
        RCAOut.model_validate(base)
        out = dict(rca)
        out.setdefault("alternatives", [])
        out.setdefault("source", "external")
        return finalize(out, ctx or {})

    def _store_rca(self, b: IncidentBoard, rca: dict, actor: str | None = None) -> None:
        b.rca = rca
        g0 = self._group(b)
        if g0 is not None:  # later detections of these services attach to this incident (one incident per fault)
            g0.diagnosed = list(dict.fromkeys([rca.get("root_cause_service")] + [
                c.get("svc") for c in (rca.get("causes") or [])] if rca.get("root_cause_service") else []))
            g0.diagnosed = [s for s in g0.diagnosed if s]
        fields = {"rca": rca}
        for c in rca.get("causes") or []:
            cs = c.get("svc")
            if cs and cs != rca.get("root_cause_service") and cs not in b.services and (
                    cs in self.topo.nodes) and any(self.topo.related(cs, s) for s in b.services):
                b.services.append(cs)
                fields["services"] = b.services
                self.board.post(b.incident_id, "investigator", "scope", f"Incident scope extended to {cs} (cause)")
        root = rca.get("root_cause_service")
        if root and root not in b.services and any(self.topo.related(root, s) for s in b.services):
            # RCA found the origin downstream of the symptomatic services: extend the incident scope to it
            b.services.append(root)
            g = self._group(b)
            if g is not None and root not in g.services:
                g.services.append(root)
            fields["services"] = b.services
            self.board.post(b.incident_id, "investigator", "scope", f"Incident scope extended to {root} (root cause)")
        if rca.get("fault") and rca["fault"] != "unknown":
            n = len(set(b.services) - {rca["root_cause_service"]})
            fields["title"] = (f"{rca['root_cause_service']}: {rca['fault'].replace('_', ' ')}"
                               + (f" (+{n} impacted)" if n else ""))
        self.db.update_incident(b.incident_id, **fields)
        self._fleet("on_rca", b.incident_id, rca, agent_backend() == "arcmate")
        # the RCA can widen scope or name a deploy: bring in teammates that now match (e.g. Release Guard)
        self._fleet("add_consults", b.incident_id, list(b.services), fields.get("title") or "",
                    [{"metric": rca.get("fault") or ""}], agent_backend() == "arcmate")
        src = rca.get("source")
        self.board.post(b.incident_id, actor or ("investigator" if src in ("llm", "fallback") else str(src)), "rca",
                        f"Root cause: {rca['fault']} on {rca['root_cause_service']} (confidence "
                        f"{rca['confidence']}, {src}). {rca.get('summary', '')}", rca.get("evidence"))
        self.bus.publish("incident", self._inc_event(b.incident_id) | {"phase": b.phase})

    def attach_rca(self, incident_id: int, rca: dict) -> dict:
        """POST /api/incidents/{id}/rca: external RCA (e.g. ArcMate)."""
        b = self.board.get(incident_id)
        ctx = b.context if b and b.context else None
        if ctx is None:
            try:
                ctx = build_context(self.db, incident_id)
            except KeyError:
                raise
        rca = self.validate_rca(rca, ctx)
        if b is not None:
            self._store_rca(b, rca, actor=str(rca.get("source", "external")))
        else:
            self.db.update_incident(incident_id, rca=rca)
            self.db.add_timeline(incident_id, str(rca.get("source", "external")), "rca", rca.get("summary", ""),
                                 rca.get("evidence"))
        return rca

    def _follow_actions(self, b: IncidentBoard, now: float) -> bool:
        """Pick up actions that changed state outside the loop (approvals, external proposals)."""
        acts = self.db.list_actions(b.incident_id)
        for a in acts:
            if a["status"] == "approved":
                b.action_id = a["id"]
                self._set_phase(b, "executing", f"Executing {a['kind']} on {a['svc']} (approved by "
                                                f"{a.get('approved_by')})", "remediator")
                self._submit(b, self._job_execute, a["id"])
                return True
        for a in acts:
            if a["status"] in ("pending_approval", "proposed"):
                if now - a["ts"] > self.approval_timeout:
                    self.db.update_action(a["id"], status="blocked", result={"ok": False,
                                                                             "detail": "approval timed out"})
                    self.board.post(b.incident_id, "safeguards", "approval_timeout", f"Action #{a['id']} expired")
                    continue
                if b.phase != "awaiting_approval":
                    b.action_id = a["id"]
                    why = (a.get("params") or {}).get("approval_reason") or f"risk {a['risk']}"
                    self._set_phase(b, "awaiting_approval", f"Waiting for human approval of {a['kind']} "
                                                            f"{a['svc']} (risk {a['risk']}): {why}", "safeguards")
                return True
        return False

    def _awaiting_step(self, b: IncidentBoard) -> None:
        """Never sit in awaiting_approval forever: close it once health is restored, or escalate if nothing is pending."""
        acts = self.db.list_actions(b.incident_id)
        pending = [a for a in acts if a["status"] in ("pending_approval", "proposed")]
        if self._all_recovered(b, quiet_s=self.recovered_quiet_s):
            self._withdraw_pending(b.incident_id)
            return self._resolve(b, "health restored while awaiting approval; pending actions withdrawn"
                                 if pending else "health restored after the pending actions expired or were rejected",
                                 outcome="self-recovered")
        if not pending:
            self._set_phase(b, "escalated", "No approved action (expired or rejected) - escalated to on-call "
                                            "with the RCA and evidence", "remediator")

    def _next_option(self, b: IncidentBoard) -> None:
        attempts = len([t for t in b.tried if t.get("outcome") in ("succeeded", "failed")])
        if attempts >= self.max_attempts or not b.options:
            if b.phase != "escalated":
                self._set_phase(b, "escalated", "No remaining safe remediation options - escalated to on-call "
                                                "with the RCA and evidence", "remediator")
            return
        opt = b.options.pop(0)
        res = self.remediator.propose(b.incident_id, opt["kind"], opt["svc"], opt.get("params"),
                                      rationale=opt.get("rationale", ""), evidence=(b.rca or {}).get("evidence"),
                                      runbook=opt.get("runbook"))
        b.action_id = res["action_id"]
        if res["status"] == "blocked":
            b.tried.append({"action_id": res["action_id"], "kind": opt["kind"], "svc": opt["svc"],
                            "outcome": "blocked"})
            # stay in remediating; next tick tries the next option
            return
        # approved -> picked up by _follow_actions next tick; pending -> awaiting approval

    def _job_execute(self, b: IncidentBoard, aid: int) -> None:
        res = self.remediator.execute(aid)
        act = self.db.get_action(aid)
        if res.get("ok"):
            batch = b.notes.setdefault("batch", [])
            batch.append(aid)
            if b.options and b.options[0].get("batch"):
                # compound incident: fix every cause before judging recovery
                nxt = b.options[0]
                self.board.post(b.incident_id, "remediator", "next_cause",
                                f"Also remediating {nxt.get('cause')}: {nxt['kind']} {nxt['svc']}")
                self._set_phase(b, "remediating")
                return
            b.notes["batch"] = []
            b.verification = {"status": "pending", "detail": "watching recovery", "ts": time.time(), "action_id": aid,
                              "action_ids": batch, "start": time.time(), "healthy": 0, "last_sample": 0.0,
                              "best_streak": 0, "last_bad": None}
            self._set_phase(b, "verifying", f"Verifier watching {', '.join(b.services)} for up to "
                                            f"{self.verify_window:.0f}s", "verifier")
        else:
            b.tried.append({"action_id": aid, "kind": act["kind"], "svc": act["svc"], "outcome": "failed"})
            self.board.post(b.incident_id, "remediator", "action_failed", f"Action failed: {res.get('detail')}")
            self._start_rediagnosis(b, sync=True)

    # ------------------------------------------------------------------ re-diagnosis after a failed recovery
    def _failed_attempts(self, b: IncidentBoard) -> list[dict]:
        out = []
        for t in b.tried:
            if t.get("outcome") != "failed":
                continue
            act = self.db.get_action(t["action_id"]) or {}
            ver = ((act.get("result") or {}).get("verification") or {})
            out.append({"kind": t["kind"], "svc": t["svc"], "outcome": "did not restore health",
                        "after": ver.get("detail") or (act.get("result") or {}).get("detail")})
        return out

    def _start_rediagnosis(self, b: IncidentBoard, sync: bool = False) -> None:
        self._set_phase(b, "investigating", "Re-diagnosing: the last recovery did not help", "investigator")
        if sync:
            self._job_rediagnose(b)
        else:
            self._submit(b, self._job_rediagnose)

    def _job_rediagnose(self, b: IncidentBoard) -> None:
        """A recovery failed: rebuild the context with the new evidence ("restart didn't help"), revise the RCA,
        and re-plan without repeating what already failed. A recent deploy in scope always brings rollback in."""
        prev = dict(b.rca or {})
        failed = self._failed_attempts(b)
        g = self._group(b)
        try:
            ctx = build_context(self.db, b.incident_id, anomalies=g.anomalies if g else [])
            ctx["other_incidents"] = self._other_incidents(b)
            ctx["failed_attempts"] = failed
            ctx["signals"] = signals(ctx, self.topo)
            ctx["previous_rca"] = {k: prev.get(k) for k in ("root_cause_service", "fault", "confidence")}
            rca = self._arcmate_rca(b, ctx, rediagnose=True) or investigate(ctx, use_llm=True)
            b.context = ctx
        except Exception as e:  # never break the loop
            log.exception("re-diagnosis failed")
            rca, ctx = prev, b.context or {}
            self.board.post(b.incident_id, "investigator", "error", f"re-diagnosis failed: {e}")
        if rca is not prev:
            rca["revised"] = True
            rca["previous"] = ctx.get("previous_rca")
            rca["failed_attempts"] = failed
            changed = (rca.get("fault"), rca.get("root_cause_service")) != (prev.get("fault"),
                                                                              prev.get("root_cause_service"))
            self.board.post(b.incident_id, "investigator", "rediagnosed",
                            (f"Revised diagnosis: {prev.get('fault')} on {prev.get('root_cause_service')} -> "
                             f"{rca['fault']} on {rca['root_cause_service']}" if changed else
                             f"Diagnosis confirmed after failed {', '.join(a['kind'] for a in failed)}: "
                             f"{rca['fault']} on {rca['root_cause_service']}"), rca.get("evidence"))
            self._store_rca(b, rca)
        tried = {(t["kind"], t["svc"]) for t in b.tried if t.get("outcome") in ("failed", "blocked")}
        opts = [o for o in self.remediator.plan(rca) if (o["kind"], o["svc"]) not in tried]
        for o in b.options:  # keep untried options from the previous plan as later alternatives
            if (o["kind"], o["svc"]) not in tried and all((o["kind"], o["svc"]) != (x["kind"], x["svc"]) for x in opts):
                opts.append(o)
        # a recent deploy on a service in scope -> rollback is always a candidate before giving up
        sig = ctx.get("signals") or {}
        for svc in [rca.get("root_cause_service")] + list(b.services):
            if svc and (sig.get(svc) or {}).get("deploy_events") and ("rollback", svc) not in tried and \
                    all(not (o["kind"] == "rollback" and o["svc"] == svc) for o in opts):
                opts.insert(0, {"kind": "rollback", "svc": svc, "params": {}, "runbook": "rollback",
                                "rationale": f"recent deploy {sig[svc]['deploy_events'][-1]} on {svc} and "
                                             f"{', '.join(a['kind'] for a in failed) or 'previous fix'} did not help"})
                break
        b.options = opts
        if opts:
            self.board.post(b.incident_id, "remediator", "replanned",
                            "Next options: " + ", ".join(f"{o['kind']} {o['svc']}" for o in opts[:4]))
        self._set_phase(b, "remediating")

    def _verify_step(self, b: IncidentBoard, now: float) -> None:
        v = b.verification or {}
        rca = b.rca or {}
        res = self.verifier.check(b.services, rca.get("root_cause_service"), rca.get("fault"),
                                  since=v["start"] + self.verify_grace)
        if res["newest_sample_ts"] > v.get("last_sample", 0):
            v["last_sample"] = res["newest_sample_ts"]
            v["healthy"] = v.get("healthy", 0) + 1 if res["ok"] else 0
            v["best_streak"] = max(v.get("best_streak", 0), v["healthy"])
            if not res["ok"]:
                v["last_bad"] = res["detail"]
        v["detail"] = res["detail"]
        v["checks"] = res["checks"]
        aid = v["action_id"]
        act = self.db.get_action(aid)
        ids = v.get("action_ids") or [aid]
        acts = [self.db.get_action(i) or act for i in ids]
        what = " + ".join(f"{a['kind']} {a['svc']}" for a in acts)
        if v["healthy"] >= self.verify_n:
            v["status"] = "success"
            for a in acts:
                self.db.update_action(a["id"], status="succeeded", result={**(a.get("result") or {}),
                                                                           "verification": {"ok": True, **res}})
                b.tried.append({"action_id": a["id"], "kind": a["kind"], "svc": a["svc"], "outcome": "succeeded"})
                self.bus.publish("action", self.db.get_action(a["id"]))
            self.board.post(b.incident_id, "verifier", "verified",
                            f"Recovery verified after {what}: {res['detail']}", res["checks"])
            return self._resolve(b, f"resolved by {what}", outcome="success")
        if now - v["start"] > self.verify_window + self.verify_grace:
            v["status"] = "failed"
            reason = failure_reason(v, self.verify_n, self.verify_window, res)
            v["detail"] = reason
            for a in acts:
                self.db.update_action(a["id"], status="failed", result={**(a.get("result") or {}), "verification": {
                    "ok": False, **res, "detail": reason}})
                b.tried.append({"action_id": a["id"], "kind": a["kind"], "svc": a["svc"], "outcome": "failed"})
                if self.safe.policy.get("auto_revert", True):
                    try:
                        self.remediator.revert(a["id"])
                    except Exception as e:  # pragma: no cover
                        log.warning("auto-revert failed: %s", e)
                self.bus.publish("action", self.db.get_action(a["id"]))
            self.board.post(b.incident_id, "verifier", "verification_failed",
                            f"{what} did not restore health: {reason} - re-diagnosing with the new evidence",
                            res["checks"])
            self._start_rediagnosis(b)

    NO_LONGER_NEEDED = "No longer needed: the incident is resolved"

    def _withdraw_pending(self, iid: int) -> list[int]:
        """A resolved incident leaves no question open: every approval still waiting for it is cancelled (status
        ``cancelled``), so its card says "No longer needed" and a late click cannot run the fix."""
        done = []
        for a in self.db.list_actions(iid):
            if a["status"] in ("pending_approval", "proposed"):
                self.db.update_action(a["id"], status="cancelled", result={"ok": False, "detail": self.NO_LONGER_NEEDED})
                done.append(a["id"])
        if done:
            self.board.post(iid, "safeguards", "approval_withdrawn",
                            f"Withdrew {len(done)} pending approval(s): the incident is resolved")
            self.bus.publish("action", {"incident_id": iid, "cancelled": done})
        return done

    def _resolve(self, b: IncidentBoard, why: str, outcome: str) -> None:
        now = time.time()
        self.db.update_incident(b.incident_id, status="resolved", closed_ts=now)
        self._withdraw_pending(b.incident_id)
        self._set_phase(b, "reporting", f"Incident resolved: {why}", "engine")
        g = self._group(b)
        self.correlator.close(b.group_key, now)
        for s in (g.services if g else b.services):
            self.detector.reset(s)
        try:
            kb_id = self.reporter.learn(b.incident_id, outcome)
            try:  # ONE full technical incident report per incident, served at /api/incidents/{id}/report.md
                from .history import write_report
                write_report(self.reporter, b.incident_id)
            except Exception as e:  # pragma: no cover
                log.warning("incident report file for INC-%s failed: %s", b.incident_id, e)
            self.board.post(b.incident_id, "reporter", "report",
                            f"Incident report written; knowledge base entry #{kb_id} recorded ({outcome})")
        except Exception as e:
            self.board.post(b.incident_id, "reporter", "error", f"report failed: {e}")
        b.set_phase("done")
        self._fleet("close", b.incident_id, outcome)
        self.bus.publish("incident", self._inc_event(b.incident_id) | {"phase": "done"})

    # ------------------------------------------------------------------ human controls
    def approve(self, aid: int, by: str) -> dict:
        act = self.db.get_action(aid)
        if act is None:
            raise KeyError(aid)
        if act["status"] not in ("pending_approval", "proposed"):
            raise ValueError(f"action is {act['status']}")
        if self.safe.killswitch:
            raise PermissionError("kill switch engaged")
        self.db.update_action(aid, status="approved", approved_by=by)
        self.board.post(act["incident_id"], f"human:{by}", "approved", f"{by} approved {act['kind']} {act['svc']}")
        self.safe.record("approve", by, f"#{aid} {act['kind']} {act['svc']}", svc=act["svc"])
        b = self.board.get(act["incident_id"])
        if b is None or b.phase == "done":
            # incident no longer tracked by the loop: execute directly
            self.pool.submit(self.remediator.execute, aid, f"human:{by}")
        self.bus.publish("action", self.db.get_action(aid))
        return self.db.get_action(aid)

    def reject(self, aid: int, by: str, reason: str = "") -> dict:
        act = self.db.get_action(aid)
        if act is None:
            raise KeyError(aid)
        if act["status"] not in ("pending_approval", "proposed", "approved"):
            raise ValueError(f"action is {act['status']}")
        self.db.update_action(aid, status="rejected", approved_by=by, result={"ok": False, "detail": reason})
        self.board.post(act["incident_id"], f"human:{by}", "rejected",
                        f"{by} rejected {act['kind']} {act['svc']}: {reason}")
        self.safe.record("reject", by, f"#{aid} {act['kind']} {act['svc']}: {reason}", svc=act["svc"])
        b = self.board.get(act["incident_id"])
        if b is not None and b.phase == "awaiting_approval":
            b.tried.append({"action_id": aid, "kind": act["kind"], "svc": act["svc"], "outcome": "rejected"})
            self._set_phase(b, "remediating", "Proposal rejected; considering alternatives", "remediator")
        self.bus.publish("action", self.db.get_action(aid))
        return self.db.get_action(aid)

    def propose(self, incident_id: int, kind: str, svc: str, params: dict | None, rationale: str, evidence,
                proposer: str) -> dict:
        inc = self.db.get_incident(incident_id)
        if inc and inc.get("status") in ("resolved", "closed") and str(proposer).startswith("arcmate"):
            # an agent still working after Sentinel resolved the incident must not act on it any more
            raise ValueError(f"INC-{incident_id} is already {inc['status']}; no further actions. Write your short "
                             "report instead.")
        res = self.remediator.propose(incident_id, kind, svc, params, rationale, evidence, proposer)
        b = self.board.get(incident_id)
        if b is not None:
            b.notes["external_actions"] = True
            b.options = []  # an external agent owns the plan for this incident
        return res

    def killswitch(self, engaged: bool, by: str = "api") -> bool:
        self.safe.set_killswitch(engaged, by)
        if engaged:
            for a in self.db.list_actions():
                if a["status"] in ("approved", "pending_approval", "proposed"):
                    self.db.update_action(a["id"], status="blocked",
                                          result={"ok": False, "detail": "kill switch engaged"})
        self.bus.publish("action", {"killswitch": engaged})
        return engaged

    # ------------------------------------------------------------------ insights
    def board_info(self, iid: int) -> dict | None:
        b = self.board.get(iid)
        if b is None:
            return None
        v = dict(b.verification) if b.verification else None
        return {"phase": b.phase, "verification": v, "tried": b.tried,
                "remaining_options": [{"kind": o["kind"], "svc": o["svc"]} for o in b.options]}

    def cost_hints(self, latest: dict[str, dict[str, float]], deploys: dict[str, dict]) -> list[dict]:
        out = []
        for svc in self.topo.nodes:
            rep = int((deploys.get(svc) or {}).get("replicas") or latest.get(svc, {}).get("replicas") or 1)
            m = latest.get(svc, {})
            if rep > 1 and m.get("cpu", 100) < 25 and m.get("latency_p95_ms", 1e9) < 300:
                out.append({"svc": svc, "replicas": rep, "suggestion": f"scale {svc} {rep}->{rep - 1}: idle "
                            f"(cpu {m.get('cpu', 0):.0f}%, p95 {m.get('latency_p95_ms', 0):.0f}ms)",
                            "est_savings_pct": round(100.0 / rep, 1)})
        return out

    def status(self) -> dict:
        return {"last_tick": self.last_tick, "tick_errors": self.tick_errors, "backend": agent_backend(),
                "mode": self.safe.mode, "killswitch": self.safe.killswitch,
                "active_boards": [b.summary() for b in self.board.active()],
                "llm": {"enabled": not llm.disabled(), **llm.config(), "api_key": None, "stats": llm.STATS}}
