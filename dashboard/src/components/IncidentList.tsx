import type { Incident } from "../api/types";
import { isActive } from "../api/normalize";
import { fmtAgo, fmtDur, sevRank } from "../lib/format";
import { SevBadge, StateBadge } from "./Badges";
import { Owners } from "./Fleet";

export function sortIncidents(list: Incident[]) {
  return [...list].sort((a, b) => {
    const act = Number(isActive(b.status)) - Number(isActive(a.status));
    if (act) return act;
    if (b.priority_score !== a.priority_score) return b.priority_score - a.priority_score;
    const s = sevRank(a.severity) - sevRank(b.severity);
    return s || b.opened_ts - a.opened_ts;
  });
}

export function IncidentList({ incidents, selected, limit }: { incidents: Incident[]; selected?: string; limit?: number }) {
  const list = sortIncidents(incidents).slice(0, limit ?? 100);
  if (!list.length) return <div className="empty">No incidents. All quiet.</div>;
  return (
    <div className="inc-list">
      {list.map((i) => (
        <a key={i.id} className="inc-item" href={`#/incidents/${i.id}`} aria-current={selected === i.id ? "true" : undefined}>
          <div className="row">
            <SevBadge sev={i.severity} />
            <StateBadge state={i.phase && isActive(i.status) ? i.phase : i.status} />
            <span className="prio" title="Business-impact priority score">P{Math.round(i.priority_score)}</span>
            <span className="meta mono">{/^\d+$/.test(i.id) ? `INC-${i.id}` : i.id}</span>
          </div>
          <div className="title">{i.title}</div>
          <div className="meta">
            {i.services.join(" → ") || "—"} · opened {fmtAgo(i.opened_ts)}
            {i.closed_ts ? ` · resolved in ${fmtDur(i.closed_ts - i.opened_ts)}` : ""}
          </div>
          <Owners owner={i.owner} consulted={i.consulted} />
        </a>
      ))}
    </div>
  );
}
