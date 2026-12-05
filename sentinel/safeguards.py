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
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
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
    return pol


@dataclass
class Decision:
    verdict: str  # execute | needs_approval | blocked | recommend
    risk: str
    reasons: list[str] = field(default_factory=list)
    blast_radius: list[str] = field(default_factory=list)
    rollback_plan: str = ""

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
        risk = rp.get(kind, "high")
        reasons = [f"base risk of {kind} is {risk}"]
        if kind == "scale" and int(params.get("replicas", 1)) > int(rp.get("max_auto_replicas", 3)):
            risk = max_risk(risk, "medium")
            reasons.append(f"scale beyond {rp.get('max_auto_replicas', 3)} replicas")
        stateful = set(self.policy.get("stateful_services", [])) | ({svc} if self.topo.is_stateful(svc) else set())
        if svc in stateful:
            risk = max_risk(risk, rp.get("stateful_min", "high"))
            reasons.append(f"{svc} is stateful (database tier)")
        if svc in set(self.policy.get("protected_services", [])):
            risk = "high"
            reasons.append(f"{svc} is protected")
        return risk, reasons

    def evaluate(self, kind: str, svc: str, params: dict | None = None, incident_services: list[str] | None = None,
                 state: dict | None = None, now: float | None = None) -> Decision:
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
        if len(blast) > int(br.get("max_auto_impacted", 3)) and kind in ("isolate",):
            d.risk = max_risk(d.risk, "medium")
            d.reasons.append(f"blast radius {len(blast)} services ({', '.join(blast)})")
        if self.mode == "observe":
            d.verdict = "recommend"
            d.reasons.append("observe mode: recommendation only")
            return d
        allowed = self.policy.get("approval", {}).get(self.mode, [])
        if d.risk not in allowed:
            d.verdict = "needs_approval"
            d.reasons.append(f"{d.risk}-risk action requires human approval in {self.mode} mode")
        else:
            d.reasons.append(f"{d.risk}-risk action auto-approved in {self.mode} mode")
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
