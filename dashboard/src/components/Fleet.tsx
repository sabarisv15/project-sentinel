// Shared ArcMate fleet UI: avatars, status, the critical "Needs you" badge, activity rows, owner chips.
import { createContext, useContext, type ReactNode } from "react";
import { api } from "../api/client";
import { isAutoHealed, type FleetSummary, type Teammate, type TeammateActivity } from "../api/teammates";
import { fmtAgo, fmtDur } from "../lib/format";
import { usePoll } from "../lib/hooks";
import { useApp } from "../state";

type Ref = { id: string; name: string; color?: string; letters?: string };

const FleetCtx = createContext<{ fleet: Teammate[]; summary: FleetSummary | null; refresh: () => void }>({ fleet: [], summary: null, refresh: () => undefined });
export const useFleet = () => useContext(FleetCtx);
export function FleetProvider({ children }: { children: ReactNode }) {
  const { eventTick } = useApp();
  const p = usePoll(async () => {
    const r = await api.teammates();
    // Live fleet may not send waiting_reason / pending_action_ids: derive them from the critical approvals queue.
    if (r.teammates.some((t) => t.status === "waiting" && (!t.waiting_reason || !t.pending_action_ids.length))) {
      const pend = await api.pendingActions().catch(() => []);
      r.teammates = r.teammates.map((t) => {
        if (t.status !== "waiting") return t;
        const mine = pend.filter((a) => t.pending_action_ids.includes(a.id) || (t.current_task?.incident_id != null && a.incident_id === t.current_task.incident_id));
        const a = mine[0];
        return {
          ...t,
          pending_action_ids: t.pending_action_ids.length ? t.pending_action_ids : mine.map((x) => x.id),
          waiting_reason: t.waiting_reason || (a ? `${a.kind} ${a.svc}: ${a.approval_reason || `${a.risk} risk, needs approval`}` : null),
        };
      });
    }
    return r;
  }, 3000, [eventTick]);
  return <FleetCtx.Provider value={{ fleet: p.data?.teammates ?? [], summary: p.data?.summary ?? null, refresh: p.refresh }}>{children}</FleetCtx.Provider>;
}

export function Avatar({ t, size = 36 }: { t: { name: string; avatar?: { color: string; letters: string }; color?: string; letters?: string }; size?: number }) {
  const color = t.avatar?.color ?? t.color ?? "#6366f1";
  const letters = t.avatar?.letters ?? t.letters ?? t.name.slice(0, 2).toUpperCase();
  return (
    <span className="avatar" aria-hidden="true" style={{ width: size, height: size, fontSize: size * 0.38, background: color }}>
      {letters}
    </span>
  );
}

const STATUS: Record<string, { label: string; cls: string }> = {
  idle: { label: "On duty", cls: "tm-idle" },
  investigating: { label: "Investigating", cls: "tm-busy" },
  waiting: { label: "Investigating", cls: "tm-busy" }, // waiting is shown as the critical badge, not a normal state
  paused: { label: "Paused", cls: "tm-paused" },
  disabled: { label: "Disabled", cls: "tm-paused" },
};
export function TmStatus({ t }: { t: Teammate }) {
  const s = STATUS[t.status] ?? STATUS.idle;
  return <span className={`tm-status ${s.cls}`}><span className="dot" aria-hidden="true" />{s.label}</span>;
}

/** Prominent critical badge: the only time an ArcMate needs a human. */
export function NeedsYou({ t, compact }: { t: Teammate; compact?: boolean }) {
  if (t.status !== "waiting") return null;
  return (
    <div className={`needs-you${compact ? " compact" : ""}`} role="status">
      <span className="needs-tag">Critical · needs you</span>
      <span className="needs-reason">{t.waiting_reason || "A critical action needs your approval"}</span>
    </div>
  );
}

export function OwnerChip({ r, label }: { r: Ref; label?: string }) {
  return (
    <a className="owner-chip" href={`#/teammates/${r.id}`} title={`${label ?? "Owner"}: ${r.name}`}>
      <Avatar t={r} size={18} />
      <span>{r.name}</span>
    </a>
  );
}
export function Owners({ owner, consulted }: { owner: Ref | null; consulted: Ref[] }) {
  if (!owner && !consulted.length) return null;
  return (
    <div className="owners">
      {owner && <><span className="lbl">Owner</span><OwnerChip r={owner} /></>}
      {consulted.length > 0 && <><span className="lbl">Consulted</span>{consulted.map((c) => <OwnerChip key={c.id} r={c} label="Consulted" />)}</>}
    </div>
  );
}

const KIND_LABEL: Record<string, string> = {
  assigned: "Assigned", consult: "Consult", investigating: "Working", finding: "Finding", rca: "Root cause", action_proposed: "Proposed",
  waiting_approval: "Needs you", approval_required: "Needs you", approved: "Approved", rejected: "Declined", handoff: "Handoff", fallback: "Fallback",
  insight: "Insight", message: "You", reply: "Reply", paused: "Paused", resumed: "Resumed", created: "Joined", updated: "Updated", error: "Error",
  auto_healed: "Auto-healed", resolved: "Resolved", sweep: "Sweep", status: "Status",
};
export function ActivityRow({ a }: { a: TeammateActivity }) {
  const healed = isAutoHealed(a);
  const crit = a.kind === "waiting_approval" || a.kind === "approval_required" || (a as any).data?.severity === "crit" || (a as any).severity === "crit";
  return (
    <li className={`act act-${a.kind}${healed ? " healed" : ""}${crit ? " crit" : ""}`}>
      <span className="act-k">{healed ? "Auto-healed ✓" : KIND_LABEL[a.kind] ?? a.kind.replace(/_/g, " ")}</span>
      <div>
        <div className="act-text">
          {a.text}
          {healed && a.data?.verified !== false && <span className="verified">✓ verified{a.data?.mttr_s ? ` · MTTR ${fmtDur(a.data.mttr_s)}` : ""}</span>}
        </div>
        <div className="act-meta">
          {fmtAgo(a.ts)}
          {a.incident_id && <> · <a href={`#/incidents/${a.incident_id}`}>{/^\d+$/.test(a.incident_id) ? `INC-${a.incident_id}` : a.incident_id}</a></>}
        </div>
      </div>
    </li>
  );
}

/** Overview strip: leads with auto-resolved today, then who's on duty and who needs you. */
export function FleetStrip() {
  const { fleet, summary } = useFleet();
  const { incidents } = useApp();
  if (!fleet.length) return null;
  const day = Date.now() / 1000 - 86400;
  const auto = summary?.auto_resolved_today ?? incidents.filter((i) => i.status === "resolved" && (i.closed_ts ?? 0) > day).length;
  const waiting = fleet.filter((t) => t.status === "waiting");
  return (
    <section className="fleet-strip panel" aria-label="ArcMate fleet">
      <div className="fs-lead">
        <div className="fs-num">{auto}</div>
        <div><b>Auto-resolved today</b><br /><span className="muted">healed and verified by ArcMates</span></div>
      </div>
      <div className="fs-sum">
        <span><b>{summary?.on_duty ?? fleet.length}</b> ArcMates on duty</span>
        <span>·</span>
        <span><b>{summary?.investigating ?? fleet.filter((t) => t.status === "investigating").length}</b> investigating</span>
        <span>·</span>
        <span className={waiting.length ? "fs-crit" : ""}><b>{waiting.length}</b> need{waiting.length === 1 ? "s" : ""} you</span>
      </div>
      <div className="fs-avatars">
        {fleet.map((t) => (
          <a key={t.id} href={`#/teammates/${t.id}`} className={`fs-av st-${t.status}`} title={`${t.name}: ${t.status === "waiting" ? `needs you (${t.waiting_reason ?? "critical"})` : STATUS[t.status]?.label}`}>
            <Avatar t={t} size={30} />
          </a>
        ))}
        <a className="btn sm ghost" href="#/teammates">Open fleet</a>
      </div>
      {waiting.map((t) => (
        <a key={t.id} className="fs-needs" href={`#/teammates/${t.id}`}>
          <Avatar t={t} size={22} />
          <span className="needs-tag">Critical · needs you</span>
          <span><b>{t.name}</b>: {t.waiting_reason ?? "critical action awaiting approval"}</span>
        </a>
      ))}
    </section>
  );
}
