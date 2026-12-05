import type { Health, Service, Topology } from "../api/types";
import { fmtMs, fmtPct } from "../lib/format";

const STROKE: Record<Health, string> = { ok: "#22c55e", degraded: "#f59e0b", down: "#ef4444", unknown: "#6b778c" };

/** Layered layout: depth = longest path from a root (node with no callers). */
export function layout(t: Topology, width = 760, rowH = 110) {
  const ids = t.nodes.map((n) => n.id);
  const callers = new Map(ids.map((id) => [id, t.edges.filter((e) => e.to === id).map((e) => e.from)]));
  const depth = new Map<string, number>();
  const d = (id: string, seen = new Set<string>()): number => {
    if (depth.has(id)) return depth.get(id)!;
    if (seen.has(id)) return 0;
    seen.add(id);
    const cs = callers.get(id) ?? [];
    const v = cs.length ? Math.max(...cs.map((c) => d(c, seen) + 1)) : 0;
    depth.set(id, v);
    return v;
  };
  ids.forEach((id) => d(id));
  const layers: string[][] = [];
  ids.forEach((id) => { (layers[depth.get(id)!] ??= []).push(id); });
  const pos: Record<string, { x: number; y: number }> = {};
  layers.forEach((layer, li) => {
    layer.forEach((id, i) => {
      pos[id] = { x: ((i + 1) * width) / (layer.length + 1), y: 50 + li * rowH };
    });
  });
  return { pos, height: 50 + Math.max(0, layers.length - 1) * rowH + 50 };
}

export function TopologyGraph({ topo, services, impacted }: { topo: Topology; services: Service[]; impacted: Set<string> }) {
  const W = 760;
  const { pos, height } = layout(topo, W);
  const svc = new Map(services.map((s) => [s.name, s]));
  const status = new Map(topo.nodes.map((n) => [n.id, svc.get(n.id)?.status ?? n.status]));
  const NW = 150, NH = 54;
  return (
    <div className="topo">
      <svg viewBox={`0 0 ${W} ${height}`} role="img" aria-label="Service dependency topology">
        <defs>
          <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M0 0 10 5 0 10z" fill="#5b6b85" />
          </marker>
          <marker id="arrow-hot" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M0 0 10 5 0 10z" fill="#ef4444" />
          </marker>
        </defs>
        {topo.edges.map((e) => {
          const a = pos[e.from], b = pos[e.to];
          if (!a || !b) return null;
          const hot = impacted.has(e.from) && impacted.has(e.to) || (status.get(e.to) !== "ok" && status.get(e.to) !== "unknown");
          const y1 = a.y + NH / 2, y2 = b.y - NH / 2 - 4;
          const my = (y1 + y2) / 2;
          return (
            <path key={`${e.from}-${e.to}`} className={`edge${hot ? " hot" : ""}`}
              d={`M${a.x} ${y1} C ${a.x} ${my}, ${b.x} ${my}, ${b.x} ${y2}`}
              markerEnd={`url(#${hot ? "arrow-hot" : "arrow"})`} />
          );
        })}
        {topo.nodes.map((n) => {
          const p = pos[n.id];
          const st = status.get(n.id) ?? "unknown";
          const s = svc.get(n.id);
          const imp = impacted.has(n.id);
          return (
            <g key={n.id} className="node" transform={`translate(${p.x - NW / 2} ${p.y - NH / 2})`}>
              <title>{`${n.id}: ${st}${imp ? " (impacted)" : ""}`}</title>
              {imp && <rect x={-5} y={-5} width={NW + 10} height={NH + 10} rx={12} fill="none" stroke="#ef4444" strokeOpacity={0.35} strokeWidth={6} />}
              <rect width={NW} height={NH} rx={9} stroke={STROKE[st]} />
              <circle cx={16} cy={18} r={5} fill={STROKE[st]} />
              <text x={28} y={22}>{n.id}</text>
              {s && <text className="meta" x={12} y={42}>{`p95 ${fmtMs(s.latency_p95_ms)} · err ${fmtPct(s.error_rate)}`}</text>}
            </g>
          );
        })}
      </svg>
      <div className="legend">
        <span><span className="dot bg-ok" style={{ width: 9, height: 9, borderRadius: 9, display: "inline-block" }} /> healthy</span>
        <span><span className="dot bg-degraded" style={{ width: 9, height: 9, borderRadius: 9, display: "inline-block" }} /> degraded</span>
        <span><span className="dot bg-down" style={{ width: 9, height: 9, borderRadius: 9, display: "inline-block" }} /> down</span>
        <span><svg width="26" height="8" aria-hidden="true"><line x1="0" y1="4" x2="26" y2="4" stroke="#ef4444" strokeWidth="3" strokeDasharray="6 4" /></svg> impacted path</span>
        <span className="muted">arrows point caller → dependency</span>
      </div>
    </div>
  );
}
