"""Monitor agent: streams new telemetry from the store through the detector and the correlator."""
from __future__ import annotations

import time

from ..correlate import Correlator
from ..detect import Anomaly, Detector
from ..topology import TOPOLOGY


class Monitor:
    name = "monitor"

    def __init__(self, db, bus, detector: Detector | None = None, correlator: Correlator | None = None,
                 topo=TOPOLOGY):
        self.db = db
        self.bus = bus
        self.detector = detector or Detector()
        self.correlator = correlator or Correlator(topo)
        self.topo = topo
        self.last_metric_rowid: int | None = None
        self.last_log_rowid = 0
        self.recent_anomalies: list[dict] = []
        self.started = time.time()

    def tick(self, now: float | None = None) -> list[Anomaly]:
        """Process rows inserted since the last tick (tracked by rowid, robust to late/out-of-order ts)."""
        now = now or time.time()
        if self.last_metric_rowid is None:
            # start from the recent past so the detector warms up on a little history
            r = self.db.q("SELECT COALESCE(MIN(rowid), 0) - 1 AS r FROM metrics WHERE ts>=?", (now - 120,))
            self.last_metric_rowid = int(r[0]["r"] or 0)
            r = self.db.q("SELECT COALESCE(MAX(rowid), 0) AS r FROM logs")
            self.last_log_rowid = int(r[0]["r"] or 0)
            # warm-up: learn baselines from history but never alert on it (old faults must not reopen)
            hist = self.db.q("SELECT rowid, ts, svc, name, value FROM metrics WHERE rowid>? ORDER BY rowid",
                             (self.last_metric_rowid,))
            for h in hist:
                self.last_metric_rowid = h["rowid"]
                self.detector.update(h["svc"], h["name"], h["value"], h["ts"])
            self.detector.reset()
        rows = self.db.q("SELECT rowid, ts, svc, name, value FROM metrics WHERE rowid>? ORDER BY rowid LIMIT 20000",
                         (self.last_metric_rowid,))
        out: list[Anomaly] = []
        snapshot: dict[str, dict[str, float]] = {}
        for r in rows:
            self.last_metric_rowid = r["rowid"]
            snapshot.setdefault(r["svc"], {})[r["name"]] = r["value"]
            out.extend(self.detector.update(r["svc"], r["name"], r["value"], r["ts"]))
        logs = self.db.q("SELECT rowid, ts, svc, level FROM logs WHERE rowid>? ORDER BY rowid LIMIT 20000",
                         (self.last_log_rowid,))
        counts = {s: 0 for s in self.topo.nodes}
        for lg in logs:
            self.last_log_rowid = lg["rowid"]
            if str(lg["level"]).upper() in ("ERROR", "FATAL", "CRITICAL"):
                counts[lg["svc"]] = counts.get(lg["svc"], 0) + 1
        if snapshot:
            for svc, n in counts.items():
                out.extend(self.detector.update(svc, "log_errors", float(n), now))
            self.bus.publish("metric", {"ts": now, "services": snapshot})
        for a in out:
            ad = a.to_dict()
            self.recent_anomalies.append(ad)
            self.bus.publish("anomaly", ad)
            if a.kind != "recovered":
                self.db.add_event(a.svc, "anomaly", a.message)
        del self.recent_anomalies[:-300]
        return out
