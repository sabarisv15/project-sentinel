import type { Service } from "../api/types";
import { fmtMs, fmtPct } from "../lib/format";
import { StatusPill } from "./Badges";

export function HealthGrid({ services }: { services: Service[] }) {
  if (!services.length) return <div className="empty">No services reporting yet.</div>;
  return (
    <div className="svc-grid">
      {services.map((s) => (
        <article key={s.name} className={`svc s-${s.status}`} aria-label={`${s.name} ${s.status}`}>
          <div className="name">
            <span>{s.name}</span>
            <StatusPill status={s.status} />
          </div>
          <dl>
            <dt>p95</dt><dd className={s.latency_p95_ms > 500 ? "hot" : ""}>{fmtMs(s.latency_p95_ms)}</dd>
            <dt>errors</dt><dd className={s.error_rate > 0.05 ? "hot" : ""}>{fmtPct(s.error_rate)}</dd>
            <dt>cpu</dt><dd className={s.cpu > 85 ? "hot" : ""}>{s.cpu.toFixed(0)}%</dd>
            <dt>memory</dt><dd>{s.rss_mb.toFixed(0)} MB</dd>
            <dt>version</dt><dd className="mono">{s.version}</dd>
            <dt>replicas</dt><dd>{s.replicas}</dd>
          </dl>
        </article>
      ))}
    </div>
  );
}
