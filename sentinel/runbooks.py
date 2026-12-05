"""Runbook catalogue: fault -> ordered remediation options (primary first, then alternatives)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Runbook:
    id: str
    kind: str  # restart|scale|rollback|isolate|unisolate|clear_cache
    title: str
    description: str
    params: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


RB = {
    "restart": Runbook("restart", "restart", "Restart service", "Restart the process / roll a new revision to "
                       "clear in-memory faults (leaks, hot loops, wedged pools)."),
    "scale_out": Runbook("scale_out", "scale", "Scale out", "Add replicas to absorb saturation (CPU / latency).",
                         {"delta": 1}),
    "rollback": Runbook("rollback", "rollback", "Roll back deploy", "Restore the previous known-good version."),
    "isolate": Runbook("isolate", "isolate", "Isolate (open circuit)", "Open the circuit so callers degrade "
                       "gracefully instead of timing out."),
    "clear_cache": Runbook("clear_cache", "clear_cache", "Clear cache", "Flush service caches / connection state."),
}

FAULT_RUNBOOKS: dict[str, list[str]] = {
    "cpu_spike": ["restart", "scale_out"],
    "memory_leak": ["restart", "scale_out"],
    "latency": ["restart", "scale_out"],
    "error_burst": ["restart", "rollback"],
    "crash": ["restart"],
    "bad_deploy": ["rollback", "restart"],
    "db_pool_exhaustion": ["restart", "clear_cache"],
    "dependency_timeout": ["restart", "isolate"],
    "unknown": ["restart"],
}

FAULTS = [f for f in FAULT_RUNBOOKS if f != "unknown"]


def options_for(fault: str) -> list[Runbook]:
    return [RB[r] for r in FAULT_RUNBOOKS.get(fault, FAULT_RUNBOOKS["unknown"])]


def rollback_plan(kind: str, svc: str, state: dict | None = None) -> str:
    state = state or {}
    if kind == "restart":
        return f"Restart is idempotent; if {svc} fails to come back, roll back to previous version " \
               f"{state.get('previous', '?')} or escalate."
    if kind == "scale":
        return f"Scale {svc} back to {state.get('replicas', 1)} replica(s)."
    if kind == "rollback":
        return f"Re-deploy current version {state.get('version', '?')} on {svc} if the rollback degrades service."
    if kind == "isolate":
        return f"unisolate({svc}) to close the circuit once the dependency is healthy."
    if kind == "unisolate":
        return f"isolate({svc}) again if errors return."
    if kind == "clear_cache":
        return "Cache is rebuilt on demand; no rollback needed."
    return "Manual review."
