import { useMemo } from "react";
import { api } from "../api/client";
import { isActive } from "../api/normalize";
import type { Topology } from "../api/types";
import { FleetStrip } from "../components/Fleet";
import { ChaosPanel } from "../components/ChaosPanel";
import { HealthGrid } from "../components/HealthGrid";
import { IncidentList } from "../components/IncidentList";
import { MetricsPanel } from "../components/MetricsPanel";
import { TopologyGraph } from "../components/TopologyGraph";
import { fmtDur } from "../lib/format";
import { usePoll } from "../lib/hooks";
import { useApp } from "../state";

export function topoFromServices(services: { name: string; status: any; deps: string[] }[]): Topology {
  return {
    nodes: services.map((s) => ({ id: s.name, status: s.status })),
    edges: services.flatMap((s) => s.deps.map((d) => ({ from: s.name, to: d }))),
  };
}

export function OverviewPage() {
  const { overview, incidents, eventTick } = useApp();
  const topo = usePoll(() => api.topology(), 5000);
  const pending = usePoll(() => api.pendingActions().catch(() => []), 3000, [eventTick]);
  const services = overview?.services ?? [];
  const active = incidents.filter((i) => isActive(i.status));
  const impacted = useMemo(() => new Set(active.flatMap((i) => i.services)), [active]);
  const topology = topo.data?.nodes.length ? topo.data : topoFromServices(services);
  const healthy = services.filter((s) => s.status === "ok").length;
  const resolved = incidents.filter((i) => !isActive(i.status)).length;

  return (
    <div className="grid">
      <FleetStrip />
      <div className="kpis">
        <div className="kpi">
          <div className="label">Services healthy</div>
          <div className="value" style={{ color: healthy === services.length ? "var(--ok)" : "var(--warn)" }}>{healthy}/{services.length || "—"}</div>
          <div className="sub">{services.filter((s) => s.status === "down").length} down · {services.filter((s) => s.status === "degraded").length} degraded</div>
        </div>
        <div className="kpi">
          <div className="label">Active incidents</div>
          <div className="value" style={{ color: active.length ? "var(--bad)" : "var(--ok)" }}>{overview?.active_incidents ?? active.length}</div>
          <div className="sub">{resolved} resolved</div>
        </div>
        <div className="kpi">
          <div className="label">Critical: needs you</div>
          <div className="value" style={{ color: (pending.data?.length ?? 0) ? "var(--bad)" : "var(--ok)" }}>{pending.data?.length ?? 0}</div>
          <div className="sub">everything else auto-heals</div>
        </div>
        <div className="kpi">
          <div className="label">MTTR</div>
          <div className="value">{fmtDur(overview?.mttr_s)}</div>
          <div className="sub">mean time to recovery</div>
        </div>
        <div className="kpi">
          <div className="label">Mode</div>
          <div className="value" style={{ textTransform: "capitalize", color: overview?.killswitch ? "var(--bad)" : "var(--accent)" }}>
            {overview?.killswitch ? "Halted" : overview?.mode ?? "—"}
          </div>
          <div className="sub">{overview?.killswitch ? "kill switch engaged" : "automation policy"}</div>
        </div>
      </div>

      <div className="grid cols-2">
        <section className="panel" aria-labelledby="topo-h">
          <div className="panel-head">
            <div><h2 id="topo-h">Service topology</h2><p>Dependency graph with live status; red dashed edges mark the impacted path.</p></div>
          </div>
          {topology.nodes.length ? <TopologyGraph topo={topology} services={services} impacted={impacted} /> : <div className="empty">Waiting for topology…</div>}
        </section>
        <section className="panel" aria-labelledby="inc-h">
          <div className="panel-head">
            <div><h2 id="inc-h">Incidents</h2><p>Ranked by business-impact priority.</p></div>
            <a className="btn sm" href="#/incidents">View all</a>
          </div>
          <IncidentList incidents={incidents} limit={4} />
        </section>
      </div>

      <section className="panel" aria-labelledby="health-h">
        <div className="panel-head"><div><h2 id="health-h">Service health</h2><p>Golden signals per service from the collector.</p></div></div>
        <HealthGrid services={services} />
      </section>

      {(overview?.predictions.length || overview?.cost_hints.length) ? (
        <div className="grid cols-2e">
          <section className="panel" aria-labelledby="pred-h">
            <div className="panel-head"><div><h2 id="pred-h">Predictive alerts</h2><p>Trend forecasts that will cross a limit soon.</p></div></div>
            {overview.predictions.length ? (
              <ul className="ev">
                {overview.predictions.map((p, k) => (
                  <li key={k}><span className="k metric">{p.svc}</span><code>{p.metric} {p.value.toFixed(0)} → limit {p.limit} in ~{fmtDur(p.eta_s)}</code></li>
                ))}
              </ul>
            ) : <div className="muted">No resource exhaustion predicted.</div>}
          </section>
          <section className="panel" aria-labelledby="cost-h">
            <div className="panel-head"><div><h2 id="cost-h">Cost optimisation</h2><p>Right-sizing hints from utilisation.</p></div></div>
            {overview.cost_hints.length ? (
              <ul className="ev">
                {overview.cost_hints.map((c, k) => (
                  <li key={k}><span className="k event">{c.svc}</span><code>{c.suggestion} · est. −{c.est_savings_pct}% cost</code></li>
                ))}
              </ul>
            ) : <div className="muted">Capacity is right-sized.</div>}
          </section>
        </div>
      ) : null}

      <MetricsPanel services={services.map((s) => s.name)} />
      <ChaosPanel services={services.map((s) => s.name)} compact />
    </div>
  );
}
