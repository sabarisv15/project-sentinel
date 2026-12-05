"""Safety layer: policy (modes, risk levels, approvals), rate limits, blast radius, dry-run, rollback plans,
kill switch and an audit trail. Every decision returns reasons so it can be shown in the dashboard."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict, dataclass, field

import yaml

from .topology import TOPOLOGY, Topology

MODES = ("observe", "assist", "autonomous")
RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
KINDS = ("restart", "scale", "rollback", "isolate", "unisolate", "clear_cache", "set_config", "toggle_feature_flag",
         "resize_pool", "shed_load", "circuit_break", "drain", "clear_queue", "traffic_shift", "remediation_plan")
POLICY_PATH = os.path.join(os.path.dirname(__file__), "policy.yaml")


def load_policy(path: str | None = None) -> dict:
    path = path or os.environ.get("SENTINEL_POLICY", POLICY_PATH)
    with open(path) as f:
        pol = yaml.safe_load(f) or {}
    if os.environ.get("SENTINEL_MODE") in MODES:
        pol["mode"] = os.environ["SENTINEL_MODE"]
    rl = pol.setdefault("rate_limits", {})
    for env, key in (("SENTINEL_RATE_PER_SVC", "per_service_actions"), ("SENTINEL_RATE_GLOBAL", "global_actions"),
                     ("SENTINEL_RATE_WINDOW_S", "window_s")):
        if os.environ.get(env, "").strip():
            rl[key] = int(float(os.environ[env]))
    # configurable risk tiers (env beats yaml)
    rp = pol.setdefault("risk", {})
    for k in KINDS:
        v = os.environ.get(f"SENTINEL_RISK_{k.upper()}", "").strip().lower()
        if v in RISK_ORDER:
            rp[k] = v
    if os.environ.get("SENTINEL_MAX_AUTO_REPLICAS", "").strip():
        rp["max_auto_replicas"] = int(os.environ["SENTINEL_MAX_AUTO_REPLICAS"])
    auto = os.environ.get("SENTINEL_AUTO_RISKS", "").strip()
    if auto:
        pol.setdefault("approval", {})["autonomous"] = [r.strip() for r in auto.split(",") if r.strip() in RISK_ORDER]
    cr = pol.setdefault("critical", {})
    for env, key, typ in (("SENTINEL_MIN_CONFIDENCE", "min_confidence", float),
                          ("SENTINEL_MAX_FAILED_ATTEMPTS", "max_failed_attempts", int),
                          ("SENTINEL_MAX_ADDED_COST", "max_added_cost_usd_hr", float)):
        if os.environ.get(env, "").strip():
            cr[key] = typ(float(os.environ[env]))
    return pol


@dataclass
class Decision:
    verdict: str  # execute | needs_approval | blocked | recommend
    risk: str
    reasons: list[str] = field(default_factory=list)
    blast_radius: list[str] = field(default_factory=list)
    rollback_plan: str = ""
    approval_reasons: list[str] = field(default_factory=list)  # why a human is required (empty if none)

    @property
    def approval_reason(self) -> str:
        return "; ".join(self.approval_reasons)

    def to_dict(self) -> dict:
        return asdict(self)


def max_risk(a: str, b: str) -> str:
    return a if RISK_ORDER[a] >= RISK_ORDER[b] else b


class Safeguards:
    def __init__(self, policy: dict | None = None, topo: Topology = TOPOLOGY, db=None):
        self.policy = policy or load_policy()
        self.topo = topo
        self.db = db
        self.mode = self.policy.get("mode", "autonomous")
        self.killswitch = os.environ.get("SENTINEL_KILLSWITCH", "") == "1"
        self._lock = threading.Lock()
        self.audit: list[dict] = []

    # ---- controls ----------------------------------------------------------
    def set_mode(self, mode: str, by: str = "api") -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.mode = mode
        self.record("mode", by, f"mode set to {mode}")

    def set_killswitch(self, engaged: bool, by: str = "api") -> None:
        self.killswitch = engaged
        self.record("killswitch", by, "kill switch ENGAGED: all automated actions halted" if engaged
                    else "kill switch released")

    def record(self, kind: str, actor: str, text: str, **extra) -> dict:
        entry = {"ts": time.time(), "kind": kind, "actor": actor, "text": text, **extra}
        with self._lock:
            self.audit.append(entry)
            del self.audit[:-2000]
        if self.db is not None:
            try:
                self.db.add_event(extra.get("svc", "sentinel"), "audit", f"[{actor}] {kind}: {text}")
            except Exception:
                pass
        return entry

    # ---- risk --------------------------------------------------------------
    def risk_for(self, kind: str, svc: str, params: dict | None = None) -> tuple[str, list[str]]:
        params = params or {}
        rp = self.policy.get("risk", {})
        risk = rp.get(kind, "critical")  # unknown kinds need a human
        reasons = [f"base risk of {kind} is {risk}"]
        if risk not in RISK_ORDER:
            risk = "critical"
        cap = int(rp.get("max_auto_replicas", 4))
        if kind == "scale" and int(params.get("replicas", 1)) > cap:
            risk = "critical"
            reasons.append(f"scaling beyond the cap of {cap} replicas")
        stateful = set(self.policy.get("stateful_services", [])) | ({svc} if self.topo.is_stateful(svc) else set())
        if svc in stateful:
            if kind in set(rp.get("stateful_exempt", ["clear_cache"])):
                risk = max_risk(risk, "medium")
                reasons.append(f"{svc} is stateful but {kind} has no data-loss risk (capped at medium)")
            else:
                risk = max_risk(risk, rp.get("stateful_min", "critical"))
                reasons.append(f"{svc} is stateful (database tier): data-loss risk")
        if svc in set(self.policy.get("protected_services", [])):
            risk = "critical"
            reasons.append(f"{svc} is protected")
        return risk, reasons

    def critical_checks(self, kind: str, svc: str, params: dict | None = None, state: dict | None = None,
                        confidence: float | None = None, failed_attempts: int = 0, has_rca: bool = True,
                        blast: list[str] | None = None) -> list[str]:
        """Conditions that make any action CRITICAL (human approval) regardless of its base tier."""
        params, state = params or {}, state or {}
        cr = self.policy.get("critical", {})
        out = []
        targets = params.get("services") or params.get("targets") or [svc]
        if isinstance(targets, str):
            targets = [targets]
        if len(set(targets) | {svc}) > int(cr.get("max_targets", 1)):
            out.append(f"touches {len(set(targets) | {svc})} services at once ({', '.join(sorted(set(targets) | {svc}))})")
        if kind == "scale":
            cur = int(state.get("replicas") or 1)
            added = max(0, int(params.get("replicas", cur)) - cur)
            cost = added * float(cr.get("cost_per_replica_usd_hr", 0.10))
            if cost > float(cr.get("max_added_cost_usd_hr", 0.25)):
                out.append(f"adds ~${cost:.2f}/h, above the ${float(cr.get('max_added_cost_usd_hr', 0.25)):.2f}/h "
                           f"cost threshold")
        br = self.policy.get("blast_radius", {})
        if kind == "isolate" and blast and len(blast) > int(br.get("max_auto_impacted", 3)):
            out.append(f"circuit-break impacts {len(blast)} services ({', '.join(blast)})")
        n_fail = int(cr.get("max_failed_attempts", 2))
        if failed_attempts >= n_fail:
            out.append(f"{failed_attempts} recovery attempts already failed on this incident (limit {n_fail})")
        min_c = float(cr.get("min_confidence", 0.6))
        if not has_rca:
            out.append("no root-cause analysis recorded yet")
        elif confidence is not None and float(confidence) < min_c:
            out.append(f"low RCA confidence {float(confidence):.2f} < {min_c:.2f}")
        return out

    def evaluate(self, kind: str, svc: str, params: dict | None = None, incident_services: list[str] | None = None,
                 state: dict | None = None, now: float | None = None, confidence: float | None = None,
                 failed_attempts: int = 0, has_rca: bool = True) -> Decision:
        from .runbooks import rollback_plan
        now = now or time.time()
        risk, reasons = self.risk_for(kind, svc, params)
        blast = self.topo.blast_radius(svc) if kind in ("restart", "isolate", "rollback") else [svc]
        plan = rollback_plan(kind, svc, state)
        d = Decision("execute", risk, reasons, blast, plan)
        if self.killswitch:
            d.verdict = "blocked"
            d.reasons.append("kill switch engaged")
            return d
        br = self.policy.get("blast_radius", {})
        if br.get("require_incident_scope", True) and incident_services is not None and svc not in incident_services:
            d.verdict = "blocked"
            d.reasons.append(f"{svc} is outside the incident scope {incident_services}")
            return d
        rl = self.policy.get("rate_limits", {})
        if self.db is not None:
            since = now - float(rl.get("window_s", 600))
            n = self.db.count_actions_for_svc(svc, since)
            if n >= int(rl.get("per_service_actions", 3)):
                d.verdict = "blocked"
                d.reasons.append(f"rate limit: {n} actions on {svc} in last {int(rl.get('window_s', 600))}s")
                return d
            tot = self.db.q("SELECT COUNT(*) n FROM actions WHERE ts>=? AND status IN "
                            "('approved','executing','succeeded','failed')", (since,))[0]["n"]
            if tot >= int(rl.get("global_actions", 10)):
                d.verdict = "blocked"
                d.reasons.append(f"global rate limit: {tot} actions in window")
                return d
        crit = self.critical_checks(kind, svc, params, state, confidence, failed_attempts, has_rca, blast)
        if crit:
            d.risk = "critical"
            d.reasons.extend(crit)
        if d.risk == "critical":
            d.approval_reasons = [r for r in d.reasons if not r.startswith("base risk")] or [
                f"{kind} is configured as critical"]
        if self.mode == "observe":
            d.verdict = "recommend"
            d.reasons.append("observe mode: recommendation only")
            return d
        allowed = [r for r in self.policy.get("approval", {}).get(self.mode, []) if r != "critical"]
        if d.risk not in allowed:
            d.verdict = "needs_approval"
            if not d.approval_reasons:
                d.approval_reasons = [f"{d.risk}-risk action requires human approval in {self.mode} mode"]
            d.reasons.append(f"human approval required: {d.approval_reason}")
        else:
            d.reasons.append(f"{d.risk}-risk action auto-approved in {self.mode} mode (with snapshot, "
                             f"verification and auto-revert)")
        return d

    def dry_run(self, kind: str, svc: str, params: dict, status: dict | None) -> dict:
        """Simulate an action: validate preconditions without changing anything."""
        checks = []
        ok = True
        if status is not None and not status.get("ok", True) and kind != "restart":
            checks.append(f"status probe failed: {status.get('detail')}")
        if kind == "rollback":
            prev = (status or {}).get("previous")
            if status is not None and "previous" in status and not prev:
                ok = False
                checks.append("no previous version recorded")
            else:
                checks.append(f"previous version available: {prev or 'unknown'}")
        if kind == "scale":
            r = int(params.get("replicas", 1))
            if r < 1 or r > 10:
                ok = False
                checks.append(f"invalid replica count {r}")
            else:
                checks.append(f"target replicas {r}")
        checks.append(f"would call executor.{kind}({svc}{', ' + str(params) if params else ''})")
        return {"ok": ok, "checks": checks}
