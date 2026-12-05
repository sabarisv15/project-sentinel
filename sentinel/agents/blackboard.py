"""Shared incident blackboard: every agent reads/writes the same per-incident record; changes are persisted to
the timeline table and published on the event bus."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

PHASES = ("detecting", "investigating", "remediating", "awaiting_approval", "executing", "verifying", "reporting",
          "done", "escalated")


@dataclass
class IncidentBoard:
    incident_id: int
    group_key: int
    opened_ts: float
    phase: str = "detecting"
    phase_ts: float = field(default_factory=time.time)
    services: list[str] = field(default_factory=list)
    severity: str = "sev3"
    context: dict | None = None
    rca: dict | None = None
    options: list[dict] = field(default_factory=list)  # remaining runbook options [{kind, svc, params, runbook}]
    tried: list[dict] = field(default_factory=list)  # [{action_id, kind, svc, outcome}]
    action_id: int | None = None
    verification: dict | None = None
    busy: bool = False  # an agent is working on this board in a worker thread
    notes: dict[str, Any] = field(default_factory=dict)

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        self.phase_ts = time.time()

    def summary(self) -> dict:
        return {"incident_id": self.incident_id, "phase": self.phase, "services": self.services,
                "severity": self.severity, "action_id": self.action_id, "verification": self.verification,
                "tried": self.tried}


class Blackboard:
    def __init__(self, db, bus):
        self.db = db
        self.bus = bus
        self.boards: dict[int, IncidentBoard] = {}

    def post(self, iid: int, actor: str, kind: str, text: str, evidence: Any = None) -> dict:
        entry = self.db.add_timeline(iid, actor, kind, text, evidence)
        self.bus.publish("timeline", entry)
        return entry

    def get(self, iid: int) -> IncidentBoard | None:
        return self.boards.get(iid)

    def active(self) -> list[IncidentBoard]:
        return [b for b in self.boards.values() if b.phase != "done"]
