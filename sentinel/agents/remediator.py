"""Remediator agent: turns an RCA into runbook options, proposes actions through the safeguards layer and
executes approved ones via the infra Executor. Every action records dry-run results + a rollback plan first."""
from __future__ import annotations

import logging
import time

from ..kb import KnowledgeBase
from ..runbooks import RB, options_for
from ..safeguards import Safeguards

log = logging.getLogger("sentinel.remediator")
from .. import actions as catalog  # noqa: E402

KINDS = catalog.ALL_KINDS  # legacy restart/scale/... plus the safe control-plane primitives and remediation_plan
_RISK_ORDER = ["low", "medium", "high", "critical"]
_VERDICT_ORDER = ["execute", "recommend", "needs_approval", "blocked"]


class NullExecutor:
    """Used when the infra executor is unavailable (tests / UI-only runs). Never changes anything."""

    def _ok(self, what: str) -> dict:
        return {"ok": True, "detail": f"[null executor] {what}"}

    def restart(self, svc): return self._ok(f"restart {svc}")
    def scale(self, svc, replicas): return self._ok(f"scale {svc} -> {replicas}")
    def rollback(self, svc): return self._ok(f"rollback {svc}")
    def isolate(self, svc): return self._ok(f"isolate {svc}")
    def unisolate(self, svc): return self._ok(f"unisolate {svc}")
    def clear_cache(self, svc): return self._ok(f"clear_cache {svc}")
    def status(self, svc): return {"ok": True, "detail": "null executor"}
    def undo(self, svc, snapshot): return self._ok(f"undo {svc}")

    def execute(self, kind, svc, **params):
        if kind == "remediation_plan":
            return catalog.run_plan(self, params["steps"])
        if kind == "scale":
            return self.scale(svc, int(params.get("replicas", 1)))
        if hasattr(self, kind):
            return getattr(self, kind)(svc)
        return {**self._ok(f"{kind} {svc} {params}"), "snapshot": {}}


def get_executor():
    try:
        from ..executor import get_executor as infra_get  # type: ignore
        return infra_get()
    except Exception as e:  # pragma: no cover - depends on infra module
        log.warning("executor unavailable (%s); using NullExecutor", e)
        return NullExecutor()


class Remediator:
    name = "remediator"

    def __init__(self, db, bus, safeguards: Safeguards, executor=None, kb: KnowledgeBase | None = None):
        self.db = db
        self.bus = bus
        self.safe = safeguards
        self._executor = executor
        self.kb = kb or KnowledgeBase(db)

    @property
    def executor(self):
        if self._executor is None:
            self._executor = get_executor()
        return self._executor

    # ---- planning ----------------------------------------------------------
    def plan(self, rca: dict) -> list[dict]:
        """Runbook options. Compound incidents (several causes) get one action per cause: the first option of
        every secondary cause is marked batch=True, so it runs right after the primary fix, before verification."""
        causes = [c for c in (rca.get("causes") or []) if c.get("svc") and c.get("fault")]
        if len(causes) > 1:
            per = [self._plan_one(c["svc"], c["fault"]) for c in causes]
            for i, opts in enumerate(per):
                for o in opts:
                    o["cause"] = f"{causes[i]['fault']} on {causes[i]['svc']}"
            out = []
            depth = max(len(p) for p in per)
            for k in range(depth):
                for i, opts in enumerate(per):
                    if k < len(opts):
                        o = opts[k]
                        o["batch"] = k == 0 and i > 0
                        out.append(o)
            return out
        return self._plan_one(rca["root_cause_service"], rca.get("fault", "unknown"))

    def _plan_one(self, svc: str, fault: str) -> list[dict]:
        rbs = options_for(fault)
        kinds = [r.kind for r in rbs]
        ranked = self.kb.rank_runbooks(fault, kinds)
        rbs = sorted(rbs, key=lambda r: ranked.index(r.kind))
        out = []
        for r in rbs:
            out.append({"kind": r.kind, "svc": svc, "params": dict(r.params), "runbook": r.id,
                        "rationale": f"{r.title}: {r.description} (fault={fault})"})
        return out

    def _state(self, svc: str) -> dict:
        from .investigator import _deploy_state
        st = _deploy_state(svc)
        try:
            s = self.executor.status(svc)
            if isinstance(s, dict):
                st = {**s, **st}
        except Exception as e:
            st["status_error"] = str(e)
        return st

    # ---- proposing (shared by builtin agents and external agents via /api/actions/propose) ---------------
    def _owner_reviews(self, incident_id: int) -> bool:
        try:
            rows = self.db.q("SELECT t.autonomy FROM incident_assignments a JOIN teammates t ON t.id=a.teammate_id "
                             "WHERE a.incident_id=? AND a.role='owner' ORDER BY a.ts DESC LIMIT 1", (incident_id,))
        except Exception:
            return False  # no fleet tables (bare engine): policy alone decides
        return bool(rows) and str(rows[0].get("autonomy") or "") == "recommend"

    def propose(self, incident_id: int, kind: str, svc: str, params: dict | None = None, rationale: str = "",
                evidence=None, proposer: str = "remediator", runbook: str | None = None) -> dict:
        params = dict(params or {})
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        inc = self.db.get_incident(incident_id)
        if inc is None:
            raise KeyError(f"incident {incident_id} not found")
        state = self._state(svc)
        if kind == "scale" and "replicas" not in params:
            params["replicas"] = int(state.get("replicas") or 1) + int(params.pop("delta", 1))
        params.pop("delta", None)
        if kind not in catalog.LEGACY:
            params = {**params, **catalog.validate(kind, svc, params)}  # bounds check; raises ValueError
        rca = inc.get("rca") or {}
        conf = rca.get("confidence")
        failed = len([a for a in self.db.list_actions(incident_id) if a["status"] == "failed"])
        if kind == "remediation_plan":
            decision = self._plan_decision(params["steps"], inc, conf, failed, bool(rca))
        else:
            decision = self.safe.evaluate(kind, svc, params, incident_services=inc["services"], state=state,
                                          confidence=conf, failed_attempts=failed, has_rca=bool(rca))
        dry = (self.safe.dry_run(kind, svc, params, state) if kind != "remediation_plan" else
               {"ok": True, "checks": [f"step {i + 1}: {st['kind']} {st['svc']} {st['params']}"
                                       for i, st in enumerate(params["steps"])]}) \
            if self.safe.policy.get("dry_run_first", True) else None
        if dry is not None and not dry["ok"] and decision.verdict in ("execute", "needs_approval"):
            decision.verdict = "blocked"
            decision.reasons.append("dry-run pre-checks failed")
        if decision.verdict == "execute" and self._owner_reviews(incident_id):
            # the owning ArcMate is set to "I review everything" (autonomy recommend): a person OKs every fix
            why = "the owning ArcMate is set to review: a person approves every fix"
            decision.verdict = "needs_approval"
            decision.approval_reasons.append(why)
            decision.reasons.append(why)
        status = {"execute": "approved", "needs_approval": "pending_approval", "blocked": "blocked",
                  "recommend": "proposed"}[decision.verdict]
        full = {**params, "dry_run": dry, "rollback_plan": decision.rollback_plan, "rationale": rationale[:500],
                "proposer": proposer, "runbook": runbook, "reasons": decision.reasons,
                "blast_radius": decision.blast_radius, "evidence": evidence,
                "pre_state": {k: state.get(k) for k in ("version", "previous", "replicas")},
                "approval_required": decision.verdict == "needs_approval",
                "approval_reason": decision.approval_reason if decision.verdict == "needs_approval" else None,
                "rca_confidence": conf, "failed_attempts": failed}
        aid = self.db.create_action(incident_id, kind, svc, full, status, decision.risk)
        if status == "approved":
            self.db.update_action(aid, approved_by=f"policy:{self.safe.mode}")
        act = self.db.get_action(aid)
        self.bus.publish("action", act)
        self.db.add_timeline(incident_id, proposer, "action_proposed",
                             f"{kind} {svc} proposed (risk={decision.risk}) -> {status}: {'; '.join(decision.reasons)}",
                             {"action_id": aid, "rollback_plan": decision.rollback_plan, "dry_run": dry})
        self.bus.publish("timeline", {"incident_id": incident_id, "kind": "action_proposed", "action_id": aid})
        self.safe.record("propose", proposer, f"#{aid} {kind} {svc} risk={decision.risk} -> {status}", svc=svc,
                         action_id=aid, incident_id=incident_id)
        return {"action_id": aid, "status": status, "risk": decision.risk, "reasons": decision.reasons,
                "approval_reason": full["approval_reason"],
                "rollback_plan": decision.rollback_plan, "dry_run": dry}

    def _plan_decision(self, steps: list[dict], inc: dict, conf, failed: int, has_rca: bool):
        """Every plan step goes through policy on its own; the plan takes the max risk and the worst verdict."""
        decs = [self.safe.evaluate(st["kind"], st["svc"], st["params"], incident_services=inc["services"],
                                   state=self._state(st["svc"]), confidence=conf, failed_attempts=failed,
                                   has_rca=has_rca) for st in steps]
        d = decs[0]
        d.risk = max((x.risk for x in decs), key=lambda r: _RISK_ORDER.index(r) if r in _RISK_ORDER else 3)
        d.verdict = max((x.verdict for x in decs), key=lambda v: _VERDICT_ORDER.index(v) if v in _VERDICT_ORDER else 3)
        d.reasons = [f"step {i + 1} {st['kind']} {st['svc']}: risk={x.risk} verdict={x.verdict} ({'; '.join(x.reasons)})"
                     for i, (st, x) in enumerate(zip(steps, decs))]
        d.approval_reasons = [r for x in decs for r in x.approval_reasons]
        d.blast_radius = sorted({s for x in decs for s in x.blast_radius})
        d.rollback_plan = "revert applied steps in reverse order: " + "; ".join(x.rollback_plan for x in decs)
        return d

    # ---- revert --------------------------------------------------------------
    def revert(self, action_id: int, actor: str = "verifier") -> dict:
        """Undo a reversible action whose verification failed (scale -> previous replicas, isolate -> unisolate)."""
        act = self.db.get_action(action_id)
        if act is None:
            raise KeyError(action_id)
        kind, svc, p = act["kind"], act["svc"], act["params"]
        snap = p.get("snapshot") or p.get("pre_state") or {}
        try:
            if kind == "scale" and snap.get("replicas"):
                res = self.executor.scale(svc, int(snap["replicas"]))
                what = f"scaled {svc} back to {snap['replicas']}"
            elif kind == "isolate":
                res = self.executor.unisolate(svc)
                what = f"unisolated {svc}"
            elif kind in catalog.CONTROL_ACTIONS and (act.get("result") or {}).get("snapshot") is not None:
                res = self.executor.undo(svc, act["result"]["snapshot"])
                what = f"restored {svc} pre-{kind} snapshot"
            elif kind == "remediation_plan" and (act.get("result") or {}).get("undo"):
                outs = [self.executor.undo(u["svc"], u["snapshot"]) for u in reversed(act["result"]["undo"])]
                res = {"ok": all(o.get("ok") for o in outs), "detail": "; ".join(o.get("detail", "") for o in outs)}
                what = f"reverted {len(outs)} plan step(s)"
            else:
                why = {"restart": "restart is idempotent", "clear_cache": "cache rebuilds on demand",
                       "rollback": "re-deploying the suspect version would re-introduce the fault",
                       "unisolate": "re-isolating needs a fresh decision"}.get(kind, "not reversible")
                return {"ok": True, "reverted": False, "detail": f"nothing to revert: {why}"}
            res = res if isinstance(res, dict) else {"ok": bool(res), "detail": str(res)}
        except Exception as e:
            res, what = {"ok": False, "detail": f"{type(e).__name__}: {e}"}, f"revert {kind} {svc}"
        out = {"ok": bool(res.get("ok")), "reverted": bool(res.get("ok")), "detail": f"{what}: {res.get('detail', '')}"}
        self.db.update_action(action_id, result={**(act.get("result") or {}), "revert": out})
        self.db.add_timeline(act["incident_id"], actor, "auto_revert", f"Auto-revert of {kind} {svc}: {out['detail']}",
                             {"action_id": action_id, "snapshot": snap})
        self.safe.record("revert", actor, f"#{action_id} {kind} {svc} ok={out['ok']}", svc=svc, action_id=action_id)
        return out

    # ---- execution ---------------------------------------------------------
    def execute(self, action_id: int, actor: str = "remediator") -> dict:
        act = self.db.get_action(action_id)
        if act is None:
            raise KeyError(action_id)
        if act["status"] != "approved":
            return {"ok": False, "detail": f"action status is {act['status']}, not approved"}
        if self.safe.killswitch:
            self.db.update_action(action_id, status="blocked", result={"ok": False, "detail": "kill switch engaged"})
            self.bus.publish("action", self.db.get_action(action_id))
            return {"ok": False, "detail": "kill switch engaged"}
        appr = str(act.get("approved_by") or "")
        if (act["risk"] != "low" and not appr) or (act["risk"] == "critical" and appr.startswith("policy:")):
            # defence in depth: medium needs a recorded approver, critical needs a human one
            self.db.update_action(action_id, status="blocked", result={"ok": False, "detail": "missing approval"})
            return {"ok": False, "detail": "missing approval"}
        # pre-action snapshot (used for auto-revert and the audit trail)
        snap = {"ts": time.time(), **{k: v for k, v in self._state(act["svc"]).items()
                                      if k in ("version", "previous", "replicas", "isolated", "ok")}}
        try:
            snap["metrics"] = self.db.latest_metrics(30).get(act["svc"], {})
        except Exception:
            pass
        self.db.update_action(action_id, params={**act["params"], "snapshot": snap})
        act = self.db.get_action(action_id)
        self.db.update_action(action_id, status="executing")
        self.bus.publish("action", self.db.get_action(action_id))
        kind, svc, p = act["kind"], act["svc"], act["params"]
        t0 = time.time()
        try:
            if kind == "remediation_plan":
                def gate(st: dict) -> tuple[bool, str]:  # re-checked at execution time, step by step
                    if self.safe.killswitch:
                        return False, "kill switch engaged"
                    return True, "ok"
                res = catalog.run_plan(self.executor, p["steps"], gate=gate)
            elif kind in catalog.LEGACY:
                fn = getattr(self.executor, kind)
                res = fn(svc, int(p.get("replicas", 1))) if kind == "scale" else fn(svc)
            else:
                spec = catalog.CATALOG[kind]["params"]
                res = self.executor.execute(kind, svc, **{k: v for k, v in p.items() if k in spec})
            if not isinstance(res, dict):
                res = {"ok": bool(res), "detail": str(res)}
        except Exception as e:
            res = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
        res["duration_s"] = round(time.time() - t0, 2)
        self.db.update_action(action_id, status="executing" if res.get("ok") else "failed", result=res)
        self.db.add_timeline(act["incident_id"], actor, "action_executed",
                             f"{kind} {svc}: {'ok' if res.get('ok') else 'FAILED'} - {res.get('detail', '')}",
                             {"action_id": action_id, "result": res})
        self.safe.record("execute", actor, f"#{action_id} {kind} {svc} ok={res.get('ok')}", svc=svc,
                         action_id=action_id)
        self.bus.publish("action", self.db.get_action(action_id))
        return res
