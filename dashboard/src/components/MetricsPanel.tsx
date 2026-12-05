import { useMemo, useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import { METRICS, type Point } from "../api/types";
import { fmtTime, svcColor } from "../lib/format";
import { usePoll } from "../lib/hooks";

type Series = Record<string, Record<string, Point[]>>; // metric -> svc -> points

/** Merge per-service series into recharts rows bucketed to `bucket` seconds. */
export function mergeSeries(bySvc: Record<string, Point[]>, bucket = 5, scale = 1) {
  const rows = new Map<number, Record<string, number>>();
  for (const [svc, pts] of Object.entries(bySvc)) {
    for (const p of pts) {
      const k = Math.round(p.ts / bucket) * bucket;
      const row = rows.get(k) ?? { ts: k };
      row[svc] = +(p.value * scale).toFixed(3);
      rows.set(k, row);
    }
  }
  return [...rows.values()].sort((a, b) => a.ts - b.ts);
}

const THRESH: Record<string, number | undefined> = { latency_p95_ms: 500, error_rate: 5, cpu: 85 };

export function MetricsPanel({ services }: { services: string[] }) {
  const [svcFilter, setSvcFilter] = useState("all");
  const [windowMin, setWindowMin] = useState(10);
  const list = svcFilter === "all" ? services : [svcFilter];
  const key = list.join(",");

  const { data } = usePoll<Series>(async () => {
    const since = Date.now() / 1000 - windowMin * 60;
    const out: Series = {};
    await Promise.all(
      METRICS.flatMap((m) =>
        list.map(async (svc) => {
          const pts = await api.metrics(svc, m.name, since).catch(() => [] as Point[]);
          (out[m.name] ??= {})[svc] = pts.filter((p) => p.ts >= since);
        }),
      ),
    );
    return out;
  }, 4000, [key, windowMin]);

  const charts = useMemo(
    () => METRICS.map((m) => ({
      ...m,
      rows: mergeSeries(data?.[m.name] ?? {}, windowMin > 15 ? 15 : 5, m.name === "error_rate" ? 100 : 1),
    })),
    [data, windowMin],
  );

  return (
    <section className="panel" aria-labelledby="metrics-h">
      <div className="panel-head">
        <div>
          <h2 id="metrics-h">Live metrics</h2>
          <p>Collected every 2 s from /metrics; dashed lines are alert thresholds.</p>
        </div>
        <div className="form-row" style={{ margin: 0 }}>
          <label className="field">Service
            <select value={svcFilter} onChange={(e) => setSvcFilter(e.target.value)}>
              <option value="all">All services</option>
              {services.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </label>
          <label className="field">Window
            <select value={windowMin} onChange={(e) => setWindowMin(Number(e.target.value))}>
              <option value={5}>5 min</option>
              <option value={10}>10 min</option>
              <option value={30}>30 min</option>
              <option value={60}>60 min</option>
            </select>
          </label>
        </div>
      </div>
      <div className="chart-grid">
        {charts.map((c) => {
          const last = c.rows.length ? c.rows[c.rows.length - 1] : null;
          const peak = last ? Math.max(...list.map((s) => Number(last[s] ?? 0))) : 0;
          return (
            <div className="chart" key={c.name}>
              <h4>{c.label} <span>{last ? `max now ${peak.toFixed(c.name === "error_rate" ? 1 : 0)} ${c.unit}` : "no data"}</span></h4>
              <ResponsiveContainer width="100%" height={190}>
                <LineChart data={c.rows} margin={{ top: 4, right: 10, left: -8, bottom: 0 }}>
                  <CartesianGrid stroke="#1f2a3c" strokeDasharray="3 3" />
                  <XAxis dataKey="ts" type="number" domain={["dataMin", "dataMax"]} tickFormatter={(t) => fmtTime(t).slice(0, 5)}
                    stroke="#6b778c" fontSize={11} minTickGap={40} />
                  <YAxis stroke="#6b778c" fontSize={11} width={46} unit={c.unit === "%" ? "%" : ""} />
                  <Tooltip
                    contentStyle={{ background: "#0f1726", border: "1px solid #243044", borderRadius: 8, fontSize: 12 }}
                    labelFormatter={(t) => fmtTime(Number(t))}
                    formatter={(v: number, n: string) => [`${v.toFixed(c.name === "error_rate" ? 2 : 0)} ${c.unit}`, n]} />
                  {list.length > 1 && <Legend wrapperStyle={{ fontSize: 11 }} iconType="plainline" />}
                  {THRESH[c.name] != null && <ReferenceLine y={THRESH[c.name]} stroke="#ef4444" strokeDasharray="5 4" strokeOpacity={0.7} />}
                  {list.map((s, i) => (
                    <Line key={s} type="monotone" dataKey={s} stroke={svcColor(s, i)} dot={false} strokeWidth={1.8} isAnimationActive={false} connectNulls />
                  ))}
                </LineChart>
              </ResponsiveContainer>
            </div>
          );
        })}
      </div>
    </section>
  );
}
