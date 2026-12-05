"""Service dependency graph for the demo app (gateway -> orders -> payments/inventory, payments -> dbproxy)."""
from __future__ import annotations

import json
import os

DEFAULT_EDGES: list[tuple[str, str]] = [
    ("gateway", "orders"),
    ("orders", "payments"),
    ("orders", "inventory"),
    ("payments", "dbproxy"),
]

# business criticality 0..1 (used for incident prioritisation)
DEFAULT_CRITICALITY = {"gateway": 1.0, "payments": 0.95, "orders": 0.85, "dbproxy": 0.9, "inventory": 0.6}
STATEFUL = {"dbproxy"}


class Topology:
    def __init__(self, edges: list[tuple[str, str]] | None = None, criticality: dict[str, float] | None = None):
        env = os.environ.get("SENTINEL_TOPOLOGY")
        if edges is None and env:
            edges = [tuple(e) for e in json.loads(env)]  # type: ignore[misc]
        self.edges = list(edges or DEFAULT_EDGES)
        self.criticality = dict(DEFAULT_CRITICALITY)
        self.criticality.update(criticality or {})
        nodes: list[str] = []
        for a, b in self.edges:
            for n in (a, b):
                if n not in nodes:
                    nodes.append(n)
        self.nodes = nodes

    def deps(self, svc: str) -> list[str]:
        """Direct downstream dependencies (services that ``svc`` calls)."""
        return [b for a, b in self.edges if a == svc]

    def callers(self, svc: str) -> list[str]:
        return [a for a, b in self.edges if b == svc]

    def downstream(self, svc: str) -> set[str]:
        out, stack = set(), [svc]
        while stack:
            for d in self.deps(stack.pop()):
                if d not in out:
                    out.add(d)
                    stack.append(d)
        return out

    def upstream(self, svc: str) -> set[str]:
        out, stack = set(), [svc]
        while stack:
            for c in self.callers(stack.pop()):
                if c not in out:
                    out.add(c)
                    stack.append(c)
        return out

    def related(self, a: str, b: str) -> bool:
        return a == b or b in self.downstream(a) or b in self.upstream(a)

    def depth(self, svc: str) -> int:
        """Distance from the entrypoint (higher = further downstream)."""
        best = 0
        for c in self.callers(svc):
            best = max(best, 1 + self.depth(c))
        return best

    def blast_radius(self, svc: str) -> list[str]:
        """Services impacted if ``svc`` is unavailable (itself + everything upstream)."""
        return sorted({svc} | self.upstream(svc))

    def is_stateful(self, svc: str) -> bool:
        return svc in STATEFUL

    def to_api(self, status: dict[str, str] | None = None) -> dict:
        status = status or {}
        return {"nodes": [{"id": n, "status": status.get(n, "unknown"), "criticality": self.criticality.get(n, 0.5)}
                          for n in self.nodes],
                "edges": [{"from": a, "to": b} for a, b in self.edges]}


TOPOLOGY = Topology()
