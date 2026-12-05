import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import {
  AUTONOMY, AVATAR_COLORS, JOBS, SIGNALS, fmtEvery, scheduleLabel, scopeLabel, threadFromActivity,
  type Autonomy, type TeammateDetail,
} from "../api/teammates";
import { ActionRow } from "../components/IncidentDetail";
import { ActivityRow, Avatar, NeedsYou, TmStatus, useFleet } from "../components/Fleet";
import { SevBadge, StateBadge } from "../components/Badges";
import { fmtAgo, fmtDur } from "../lib/format";
import { usePoll } from "../lib/hooks";
import { useApp } from "../state";

function fmtMeta(v: unknown): string {
  if (Array.isArray(v)) return v.map((x) => (typeof x === "object" ? JSON.stringify(x) : String(x))).join(", ");
  if (v && typeof v === "object") return Object.entries(v as Record<string, unknown>).map(([k, x]) => `${k}: ${typeof x === "object" ? Object.entries(x as any).map(([a, b]) => `${a} ${b}`).join(", ") : x}`).join(" · ");
  return String(v);
}
const incLabel = (id: string) => (/^\d+$/.test(id) ? `INC-${id}` : id);

function Chat({ t, onSent }: { t: TeammateDetail; onSent: () => void }) {
  const { toast } = useApp();
  const [text, setText] = useState("");
  const [pending, setPending] = useState<{ text: string; ts: number } | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const thread = useMemo(() => threadFromActivity(t.activity), [t.activity]);
  useEffect(() => { box.current?.scrollTo({ top: box.current.scrollHeight }); }, [thread.length, pending]);
  const send = async (e?: FormEvent, preset?: string) => {
    e?.preventDefault();
    const q = (preset ?? text).trim();
    if (!q || pending) return;
    setText("");
    setPending({ text: q, ts: Date.now() / 1000 });
    try { await api.messageTeammate(t.id, q); }
    catch (err) { toast(`Message failed: ${(err as Error).message}`, "err"); }
    finally { setPending(null); onSent(); }
  };
  const showPending = pending && !thread.some((m) => m.role === "user" && m.text === pending.text && m.ts >= pending.ts - 5);
  return (
    <section className="panel tm-chat" aria-label={`Chat with ${t.name}`}>
      <div className="panel-head"><div><h2>Chat with {t.name}</h2><p>One persistent thread. Ask for status, or give it standing instructions.</p></div></div>
      <div className="msgs" ref={box} aria-live="polite">
        {thread.map((m) => (
          <div key={m.id} className={`msg ${m.role === "user" ? "user" : "bot"}`}>
            {m.role !== "user" && <div className="msg-from"><Avatar t={t} size={18} /> {t.name} · {fmtAgo(m.ts)}</div>}
            {m.text}
            {m.evidence.length > 0 && <div className="evidence">{m.evidence.map((e: string, k: number) => <code key={k}>{e}</code>)}</div>}
          </div>
        ))}
        {showPending && <div className="msg user">{pending!.text}</div>}
        {pending && <div className="msg bot thinking"><div className="msg-from"><Avatar t={t} size={18} /> {t.name}</div>Thinking…</div>}
      </div>
      <div className="suggest">
        {["What are you working on?", "Status of my services?", "Focus on checkout latency from now on"].map((s) => (
          <button key={s} className="btn sm ghost" onClick={() => send(undefined, s)} disabled={!!pending}>{s}</button>
        ))}
      </div>
      <form onSubmit={send}>
        <label className="sr-only" htmlFor="tm-msg">Message</label>
        <input id="tm-msg" type="text" value={text} onChange={(e) => setText(e.target.value)} placeholder={`Message ${t.name}…`} />
        <button className="btn primary" disabled={!text.trim() || !!pending}>Send</button>
      </form>
    </section>
  );
}

function Settings({ t, onSaved }: { t: TeammateDetail; onSaved: () => void }) {
  const { overview, toast } = useApp();
  const services = overview?.services.map((s) => s.name) ?? [];
  const [name, setName] = useState(t.name);
  const [role, setRole] = useState(t.role);
  const [color, setColor] = useState(t.avatar.color);
  const [scope, setScope] = useState<string[]>(t.scope.includes("*") ? [] : t.scope);
  const [signals, setSignals] = useState<string[]>(t.signals);
  const [autonomy, setAutonomy] = useState<Autonomy>(t.autonomy);
  const [jobs, setJobs] = useState<string[]>(t.schedule.map((j) => j.job));
  const [instructions, setInstructions] = useState(t.instructions);
  const [busy, setBusy] = useState(false);
  const tog = (arr: string[], set: (v: string[]) => void, v: string) => set(arr.includes(v) ? arr.filter((x) => x !== v) : [...arr, v]);
  const save = async () => {
    setBusy(true);
    try {
      await api.patchTeammate(t.id, {
        name, role, color, autonomy, instructions,
        scope: { services: scope.length ? scope : ["*"], signals, incidents: t.handles_incidents },
        schedule: jobs.map((j) => ({ job: j, every_s: t.schedule.find((x) => x.job === j)?.every_s ?? JOBS.find((x) => x.id === j)?.every_s ?? 60 })),
      });
      toast("Settings saved", "ok");
      onSaved();
    } catch (e) { toast(`Save failed: ${(e as Error).message}`, "err"); }
    finally { setBusy(false); }
  };
  return (
    <div className="tm-settings">
      <div className="row2">
        <label className="field">Name<input type="text" value={name} onChange={(e) => setName(e.target.value)} /></label>
        <label className="field">Role<input type="text" value={role} onChange={(e) => setRole(e.target.value)} /></label>
      </div>
      <div className="field">Color
        <div className="swatches">{AVATAR_COLORS.map((c) => <button key={c} type="button" className="swatch" aria-label={`Color ${c}`} aria-pressed={color === c} style={{ background: c }} onClick={() => setColor(c)} />)}</div>
      </div>
      <div className="field">Services (none = all)
        <div className="chips">{services.map((s) => <button key={s} type="button" className="chip toggle" aria-pressed={scope.includes(s)} onClick={() => tog(scope, setScope, s)}>{s}</button>)}</div>
      </div>
      <div className="field">Signals
        <div className="chips">{SIGNALS.map((s) => <button key={s} type="button" className="chip toggle" aria-pressed={signals.includes(s)} onClick={() => tog(signals, setSignals, s)}>{s}</button>)}</div>
      </div>
      <div className="field">Autonomy
        <div className="seg">{AUTONOMY.map((a) => <button key={a.id} type="button" aria-pressed={autonomy === a.id} title={a.hint} onClick={() => setAutonomy(a.id)}>{a.label}</button>)}</div>
      </div>
      <div className="field">Schedule
        <div className="chips">{JOBS.map((j) => <button key={j.id} type="button" className="chip toggle" aria-pressed={jobs.includes(j.id)} onClick={() => tog(jobs, setJobs, j.id)}>{j.label} · {fmtEvery(j.every_s)}</button>)}</div>
      </div>
      <label className="field">Standing brief<textarea rows={5} value={instructions} onChange={(e) => setInstructions(e.target.value)} /></label>
      <div><button className="btn primary" onClick={save} disabled={busy || !name.trim()}>{busy ? "Saving…" : "Save settings"}</button></div>
    </div>
  );
}

export function TeammatePage({ id }: { id: string }) {
  const { toast, eventTick, onEvent, overview, refreshAll } = useApp();
  const fleet = useFleet();
  const d = usePoll(() => api.teammate(id), 2500, [id, eventTick]);
  const pending = usePoll(() => api.pendingActions().catch(() => []), 3000, [eventTick]);
  const [tab, setTab] = useState<"activity" | "settings">("activity");
  useEffect(() => onEvent((e) => { const x = e.data as any; if ((e.type === "teammate" || e.type === "activity") && String(x?.teammate_id ?? x?.id ?? x?.activity?.teammate_id) === id) d.refresh(); }), [id, onEvent, d.refresh]);
  const t = d.data;
  if (!t) return <div className="panel empty">{d.error ? `Could not load ArcMate: ${d.error}` : "Loading ArcMate…"}</div>;
  const owned = new Set(t.incidents.filter((i) => i.role === "owner").map((i) => i.incident_id));
  const approvals = (pending.data ?? []).filter((a) => t.pending_action_ids.includes(a.id) || owned.has(a.incident_id));
  const crit = approvals.find((a) => a.approval_required || a.risk === "critical") ?? approvals[0];
  if (t.status === "waiting" && !t.waiting_reason && crit) t.waiting_reason = `${crit.kind} ${crit.svc}: ${crit.approval_reason || `${crit.risk} risk, needs approval`}`;
  const refresh = () => { d.refresh(); fleet.refresh(); refreshAll(); };
  const togglePause = async () => {
    try { await api.pauseTeammate(t.id, !t.paused); toast(t.paused ? `${t.name} resumed` : `${t.name} paused`, "ok"); refresh(); }
    catch (e) { toast(`Failed: ${(e as Error).message}`, "err"); }
  };
  const remove = async () => {
    if (!window.confirm(`Remove ${t.name} from the workspace?`)) return;
    try { await api.deleteTeammate(t.id); toast(`${t.name} removed`, "ok"); fleet.refresh(); location.hash = "#/teammates"; }
    catch (e) { toast(`Failed: ${(e as Error).message}`, "err"); }
  };
  const s = t.stats;
  const autonomy = AUTONOMY.find((a) => a.id === t.autonomy);

  return (
    <div className="grid">
      <section className="panel tm-head" style={{ ["--tm" as any]: t.avatar.color }}>
        <a className="back" href="#/teammates">← ArcMates</a>
        <div className="tm-head-row">
          <Avatar t={t} size={54} />
          <div className="tm-id">
            <h1 className="tm-title">{t.name}</h1>
            <div className="tm-role">{t.role || "ArcMate"} · {autonomy?.label ?? t.autonomy} · {scheduleLabel(t.schedule)}</div>
            <div className="chips" style={{ marginTop: 6 }}>
              {scopeLabel(t.scope).map((x) => <span key={x} className="chip">{x}</span>)}
              {t.signals.map((x) => <span key={x} className="chip sig">{x}</span>)}
            </div>
          </div>
          <div className="tm-head-side">
            <TmStatus t={t} />
            <div className="tm-btns">
              <button className={`btn sm ${t.paused ? "success" : ""}`} onClick={togglePause}>{t.paused ? "Resume" : "Pause"}</button>
              <button className="btn sm ghost" onClick={() => setTab(tab === "settings" ? "activity" : "settings")} aria-pressed={tab === "settings"}>Settings</button>
            </div>
          </div>
        </div>
        <NeedsYou t={t} />
        <div className="tm-task"><span className="lbl">Now</span><span>{t.current_task?.text ?? (t.paused ? "Paused by operator" : "On duty: watching its scope, all quiet")}</span></div>
        <dl className="tm-stats wide">
          <div><dt>Incidents handled</dt><dd>{s.incidents_handled}</dd></div>
          <div><dt>Open</dt><dd>{s.open_incidents}</dd></div>
          <div><dt>Consults</dt><dd>{s.consults}</dd></div>
          <div><dt>MTTR</dt><dd>{fmtDur(s.mttr_s)}</dd></div>
          <div><dt>Success rate</dt><dd>{s.success_rate == null ? "—" : `${Math.round(s.success_rate * 100)}%`}</dd></div>
          <div><dt>Insights</dt><dd>{s.insights}</dd></div>
          <div><dt>Spend{s.estimated ? " (est.)" : ""}</dt><dd>${s.spend_usd.toFixed(2)}</dd></div>
        </dl>
      </section>

      <div className="grid cols-2">
        <Chat t={t} onSent={d.refresh} />
        <div className="grid" style={{ alignContent: "start" }}>
          {approvals.length > 0 && (
            <section className="panel crit-panel" aria-label="Critical approvals">
              <div className="panel-head"><div><h2>Needs you: critical approval</h2><p>{crit?.approval_reason || t.waiting_reason || "Critical actions never run without a human."}</p></div></div>
              <div className="actions">{approvals.map((a) => <ActionRow key={a.id} a={a} onDone={refresh} disabled={overview?.killswitch ?? false} />)}</div>
            </section>
          )}
          {tab === "settings" ? (
            <section className="panel"><div className="panel-head"><div><h2>Settings</h2><p>Scope, autonomy, schedule and standing brief.</p></div></div>
              <Settings t={t} onSaved={() => { refresh(); setTab("activity"); }} />
              {t.meta && Object.keys(t.meta).length > 0 && (
                <div className="section" style={{ marginTop: 16 }}>
                  <h3>Onboarding brief</h3>
                  <dl className="meta-dl">
                    {Object.entries(t.meta).filter(([, v]) => v != null && v !== "" && !(Array.isArray(v) && !v.length)).map(([k, v]) => (
                      <div key={k}><dt>{k.replace(/_/g, " ")}</dt><dd>{fmtMeta(v)}</dd></div>
                    ))}
                  </dl>
                </div>
              )}
              <div className="section" style={{ marginTop: 16 }}><button className="btn sm danger" onClick={remove}>Remove ArcMate</button></div>
            </section>
          ) : (
            <>
              <section className="panel">
                <div className="panel-head"><div><h2>Incidents</h2><p>Owned and consulted.</p></div></div>
                {t.incidents.length ? (
                  <div className="inc-list">
                    {t.incidents.slice(0, 6).map((i) => (
                      <a key={i.incident_id} className="inc-item" href={`#/incidents/${i.incident_id}`}>
                        <div className="row">
                          {i.severity && <SevBadge sev={i.severity as any} />}
                          <StateBadge state={i.status} />
                          <span className={`badge ${i.role === "owner" ? "role-owner" : "st"}`}>{i.role === "owner" ? "Owner" : "Consulted"}</span>
                          <span className="meta mono">{incLabel(i.incident_id)}</span>
                        </div>
                        <div className="title">{i.title}</div>
                        <div className="meta">opened {fmtAgo(i.opened_ts)}{i.closed_ts ? ` · resolved in ${fmtDur(i.closed_ts - i.opened_ts)}` : ""}</div>
                      </a>
                    ))}
                  </div>
                ) : <div className="empty">No incidents yet.</div>}
              </section>
              <section className="panel">
                <div className="panel-head"><div><h2>Activity</h2><p>Live: what {t.name} has been doing.</p></div></div>
                <ul className="act-feed">{t.activity.filter((a) => a.kind !== "message" && a.kind !== "reply").slice(0, 25).map((a) => <ActivityRow key={a.id} a={a} />)}</ul>
              </section>
              {t.insights.length > 0 && (
                <section className="panel">
                  <div className="panel-head"><div><h2>Insights</h2><p>From scheduled jobs.</p></div></div>
                  <ul className="act-feed">{t.insights.map((x) => (
                    <li key={x.id} className={`act ins-${x.severity}`}><span className="act-k">{x.kind}</span><div><div className="act-text"><b>{x.title}</b> {x.text}</div><div className="act-meta">{fmtAgo(x.ts)} · {x.source}</div></div></li>
                  ))}</ul>
                </section>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
