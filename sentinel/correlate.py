"""Group anomalies into incidents by time window + dependency graph; compute severity and priority."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .detect import Anomaly
from .topology import TOPOLOGY, Topology

SEV_WEIGHT = {"sev1": 60.0, "sev2": 40.0, "sev3": 20.0}


@dataclass
class Group:
    key: int
    opened_ts: float
    last_ts: float
    services: list[str] = field(default_factory=list)
    anomalies: list[dict] = field(default_factory=list)
    incident_id: int | None = None
    closed: bool = False
    roots: list[str] = field(default_factory=list)  # services with their own independent root signal (e.g. deploy)
    diagnosed: list[str] = field(default_factory=list)  # RCA root + causes of this group's incident

    def active_anomalies(self) -> list[dict]:
        recovered = {(a["svc"], a["metric"]) for a in self.anomalies if a["kind"] == "recovered"}
        latest: dict[tuple[str, str], dict] = {}
        for a in self.anomalies:
            latest[(a["svc"], a["metric"])] = a
        return [a for k, a in latest.items() if a["kind"] != "recovered" or k not in recovered]


def severity(anomalies: list[dict]) -> str:
    sev = "sev3"
    for a in anomalies:
        if a["kind"] in ("recovered",):
            continue
        m, v, svc = a["metric"], a["value"], a["svc"]
        if (m == "up" and v < 0.5) or (m == "error_rate" and (v >= 0.3 or (svc == "gateway" and v >= 0.15))):
            return "sev1"
        if a["kind"] == "predictive":
            continue
        if m in ("error_rate", "pool_util", "health") or (m == "latency_p95_ms" and v >= 1000):
            sev = "sev2"
        elif m in ("latency_p95_ms", "cpu", "rss_mb", "log_errors") and sev == "sev3":
            sev = "sev3"
    if sev == "sev3" and len({a["svc"] for a in anomalies if a["kind"] != "predictive"}) >= 3:
        sev = "sev2"
    return sev


def priority(sev: str, services: list[str], anomalies: list[dict], topo: Topology = TOPOLOGY) -> float:
    crit = max((topo.criticality.get(s, 0.5) for s in services), default=0.5)
    blast = len(set().union(*[set(topo.blast_radius(s)) for s in services])) if services else 0
    score = SEV_WEIGHT.get(sev, 20.0) + 25.0 * crit + 3.0 * blast + min(10.0, float(len(anomalies)))
    return round(min(100.0, score), 1)


def title_for(anomalies: list[dict], topo: Topology = TOPOLOGY) -> str:
    real = [a for a in anomalies if a["kind"] != "recovered"] or anomalies
    if all(a["kind"] == "predictive" for a in real):
        a = real[0]
        what = {"rss_mb": "memory exhaustion", "pool_util": "connection pool exhaustion",
                "cpu": "CPU saturation"}.get(a["metric"], a["metric"])
        return f"Predicted {what} on {a['svc']} in ~{int(a.get('eta_s') or 0)}s"
    # deepest service first (likely origin)
    svcs = sorted({a["svc"] for a in real}, key=lambda s: -topo.depth(s))
    metrics = sorted({a["metric"] for a in real if a["svc"] == svcs[0]})
    label = {"up": "down", "latency_p95_ms": "high latency", "error_rate": "elevated errors", "cpu": "CPU spike",
             "rss_mb": "memory growth", "pool_util": "pool saturation", "health": "degraded health",
             "log_errors": "error logs"}
    what = ", ".join(label.get(m, m) for m in metrics)
    extra = f" (+{len(svcs) - 1} related)" if len(svcs) > 1 else ""
    return f"{svcs[0]}: {what}{extra}"


class Correlator:
    def __init__(self, topo: Topology = TOPOLOGY, window_s: float = 90.0, cooldown_s: float = 20.0):
        self.topo = topo
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self.groups: dict[int, Group] = {}
        self._next = 1
        self.recently_closed: list[tuple[float, set[str]]] = []

    def open_groups(self) -> list[Group]:
        return [g for g in self.groups.values() if not g.closed]

    def ingest(self, a: Anomaly | dict) -> tuple[Group | None, bool]:
        """Returns (group, is_new). group None => anomaly suppressed."""
        ad = a.to_dict() if isinstance(a, Anomaly) else dict(a)
        ts = ad.get("ts") or time.time()
        svc = ad["svc"]
        independent = bool(ad.get("independent_root"))
        best: Group | None = None
        live = [g for g in self.open_groups() if ts - g.last_ts <= self.window_s]
        own = [g for g in live if svc in g.roots or (g.services and g.services[0] == svc)]
        if not own:
            # an OPEN incident already diagnosed this service as its root/cause: the new detection is the same fault
            # (even if that incident has been quiet longer than the correlation window while it was remediating)
            own = [g for g in self.open_groups() if svc in g.diagnosed and g.incident_id is not None]
        if own:  # this service already has its own incident: its symptoms belong there
            best = max(own, key=lambda g: g.last_ts)
            if independent and svc not in best.roots:
                best.roots.append(svc)
        elif not independent:
            for g in live:
                # symptoms propagate UPSTREAM: a group rooted at R only explains anomalies on R's callers
                if g.roots and not any(svc == r or svc in self.topo.upstream(r) for r in g.roots):
                    continue
                if any(self.topo.related(svc, s) for s in g.services):
                    if best is None or g.last_ts > best.last_ts:
                        best = g
        if best is None and independent:
            # svc can be the origin of a live group when everything in it is svc or upstream of svc (a cascade it
            # caused): adopt that group and mark svc as its root
            for g in live:
                if svc in g.services or any(self.topo.related(svc, s) for s in g.services):
                    if all(s == svc or s in self.topo.upstream(svc) for s in g.services):
                        if best is None or g.last_ts > best.last_ts:
                            best = g
            if best is not None:
                best.roots.append(svc)
        # independent root signal (deploy/version change on svc) not explained by another group's root: new incident
        if best is None and independent:
            for g in live:
                if svc in g.services and svc not in g.roots:
                    g.services.remove(svc)  # it was folded in as "impacted"; it is a root of its own
            g = Group(self._next, ts, ts, [svc], [ad], roots=[svc])
            self._next += 1
            self.groups[g.key] = g
            return g, True
        if best is not None:
            best.anomalies.append(ad)
            best.last_ts = max(best.last_ts, ts)
            if svc not in best.services and ad["kind"] != "recovered":
                best.services.append(svc)
            return best, False
        if ad["kind"] == "recovered":
            return None, False
        # suppress after-shocks right after we resolved an incident touching this service
        self.recently_closed = [(t, s) for t, s in self.recently_closed if ts - t < self.cooldown_s]
        for t, svcs in self.recently_closed:
            if any(self.topo.related(svc, s) for s in svcs) and ad["kind"] != "predictive" and ad["metric"] != "up":
                return None, False
        g = Group(self._next, ts, ts, [svc], [ad])
        self._next += 1
        self.groups[g.key] = g
        return g, True

    def close(self, key: int, ts: float | None = None) -> None:
        g = self.groups.get(key)
        if g:
            g.closed = True
            self.recently_closed.append((ts or time.time(), set(g.services)))

    def group_for_incident(self, incident_id: int) -> Group | None:
        for g in self.groups.values():
            if g.incident_id == incident_id:
                return g
        return None
