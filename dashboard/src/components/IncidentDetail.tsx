import { useEffect, useState } from "react";
import { api } from "../api/client";
import { isActive, needsApproval } from "../api/normalize";
import type { Action, IncidentDetail as Detail } from "../api/types";
import { fmtDur, fmtTime, humanize } from "../lib/format";
import { usePoll } from "../lib/hooks";
import { Owners } from "./Fleet";
import { useApp } from "../state";
import { RiskBadge, SevBadge, StateBadge } from "./Badges";

function download(name: string, text: string, type = "text/markdown") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function ActionRow({ a, onDone, disabled }: { a: Action; onDone: () => void; disabled: boolean }) {
  const { operator, toast } = useApp();
  const [busy, setBusy] = useState(false);
  const pending = needsApproval(a);
  const plan = (a.params as any)?.rollback_plan;
  const P = (a.params ?? {}) as any;
  const META = new Set(["rollback_plan", "dry_run", "rationale", "proposer", "runbook", "reasons", "blast_radius", "evidence", "pre_state", "reason", "snapshot", "approval_required", "approval_reason", "rca_confidence", "failed_attempts", "policy"]);
  const params = Object.entries(P).filter(([k, v]) => !META.has(k) && (typeof v !== "object" || v === null));
  const checks: string[] = Array.isArray(P.dry_run?.checks) ? P.dry_run.checks : [];
  const reasons: string[] = Array.isArray(P.reasons) ? P.reasons : [];
  const blast: string[] = Array.isArray(P.blast_radius) ? P.blast_radius : [];
  const act = async (approve: boolean) => {
    let reason = "";
    if (!approve) {
      reason = window.prompt("Reason for rejecting this action?", "Not safe right now") ?? "";
      if (reason === "" && !window.confirm("Reject without a reason?")) return;
    } else if ((a.risk === "high" || a.risk === "critical") && !window.confirm(`Approve ${a.risk.toUpperCase()}-risk action ${a.kind} on ${a.svc}?`)) return;
    setBusy(true);
    try {
      const r: any = approve ? await api.approve(a.id, operator) : await api.reject(a.id, operator, reason);
      if (r && r.ok === false) toast(`Not executed: ${r.detail ?? "blocked by policy"}`, "err");
      else toast(`${approve ? "Approved" : "Rejected"} ${a.kind} ${a.svc}`, approve ? "ok" : "info");
      onDone();
    } catch (e) {
      toast(`Failed: ${(e as Error).message}`, "err");
    } finally { setBusy(false); }
  };
  const detail = a.result ? String((a.result as any).detail ?? JSON.stringify(a.result)) : "";
  return (
    <div className={`action${pending ? " pending" : ""}`}>
      <div style={{ display: "grid", gap: 4 }}>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <span className="what">{a.kind}({a.svc}{params.map(([k, v]) => `, ${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join("")})</span>
          <RiskBadge risk={a.risk} />
          <StateBadge state={a.status} />
        </div>
        {pending && (a.approval_required || a.risk === "critical") && (
          <div className="needs-you compact"><span className="needs-tag">Waiting on you</span><span className="needs-reason">{a.approval_reason || "Critical action: human approval required"}</span></div>
        )}
        {P.rationale && <div className="sub" style={{ color: "#cbd5e1" }}>{String(P.rationale)}</div>}
        <div className="sub">
          {plan ? `Rollback plan: ${plan} ` : ""}
          {a.approved_by ? `Approved by ${a.approved_by}. ` : ""}
          {detail}
        </div>
        {(reasons.length > 0 || blast.length > 0 || checks.length > 0) && (
          <div className="sub">
            {reasons.length > 0 && <>Policy: {reasons.join("; ")}. </>}
            {blast.length > 0 && <>Blast radius: {blast.join(", ")}. </>}
            {checks.length > 0 && <>Dry run{P.dry_run?.ok === false ? " FAILED" : " ok"}: {checks.join("; ")}.</>}
          </div>
        )}
      </div>
      {pending && (
        <div style={{ display: "flex", gap: 8 }}>
          <button type="button" className="btn success" disabled={busy || disabled} onClick={() => act(true)}
            title={disabled ? "Kill switch engaged" : `Approve as ${operator}`}>Approve</button>
          <button type="button" className="btn danger" disabled={busy} onClick={() => act(false)}>Reject</button>
        </div>
      )}
    </div>
  );
}

function Collapsible<T>({ items, limit, render }: { items: T[]; limit: number; render: (x: T, k: number) => JSX.Element }) {
  const [all, setAll] = useState(false);
  const shown = all ? items : items.slice(0, limit);
  return (
    <>
      {shown.map(render)}
      {items.length > limit && (
        <li style={{ display: "block", listStyle: "none" }}>
          <button type="button" className="btn sm ghost" onClick={() => setAll(!all)} aria-expanded={all}>
            {all ? "Show fewer" : `Show all ${items.length}`}
          </button>
        </li>
      )}
    </>
  );
}

export function IncidentDetail({ id }: { id: string }) {
  const { eventTick, refreshAll, overview, toast } = useApp();
  const [showCorr, setShowCorr] = useState(false);
  const { data, refresh, error } = usePoll<Detail | null>(() => api.incident(id), 2500, [id]);
  useEffect(() => { refresh(); }, [eventTick, refresh]);
  const needAsg = !!data && !data.owner;
  const asg = usePoll(() => (needAsg ? api.assignment(id).catch(() => null) : Promise.resolve(null)), 10000, [id, needAsg]);
  if (error && !data) return <div className="panel empty">Could not load incident {id}: {error}</div>;
  if (!data) return <div className="panel empty">Loading incident…</div>;
  const i = data;
  const rca = i.rca;
  const nCorr = i.timeline.filter((t) => t.kind === "correlated").length;
  const kill = overview?.killswitch ?? false;
  const onDone = () => { refresh(); refreshAll(); };
  const getReport = async () => {
    try { download(`sentinel-report-${i.id}.md`, await api.report(i.id)); }
    catch (e) { toast(`Report failed: ${(e as Error).message}`, "err"); }
  };
  const confColor = !rca ? "#6b778c" : rca.confidence >= 0.8 ? "#22c55e" : rca.confidence >= 0.6 ? "#f59e0b" : "#ef4444";

  return (
    <section className="panel detail" aria-labelledby="inc-title">
      <div className="detail-head">
        <div style={{ display: "grid", gap: 6 }}>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <SevBadge sev={i.severity} />
            <StateBadge state={i.status} />
            {i.phase && isActive(i.status) && <StateBadge state={i.phase} />}
            <span className="prio">P{Math.round(i.priority_score)}</span>
            <span className="muted mono">{/^\d+$/.test(i.id) ? `INC-${i.id}` : i.id}</span>
          </div>
          <h2 id="inc-title">{i.title}</h2>
          <div className="muted">
            Opened {fmtTime(i.opened_ts)}
            {i.closed_ts ? ` · resolved ${fmtTime(i.closed_ts)} (MTTR ${fmtDur(i.closed_ts - i.opened_ts)})` : ` · open for ${fmtDur(Date.now() / 1000 - i.opened_ts)}`}
            {" · impacted: "}{i.services.join(", ") || "—"}
          </div>
          <Owners owner={i.owner ?? asg.data?.owner ?? null} consulted={i.consulted.length ? i.consulted : asg.data?.consulted ?? []} />
        </div>
        <button type="button" className="btn" onClick={getReport}>⤓ Recovery report (.md)</button>
      </div>

      {kill && isActive(i.status) && <div className="banner" role="alert">Kill switch engaged: no actions will execute until it is released.</div>}

      <div className="section">
        <h3>AI root cause analysis</h3>
        {rca ? (
          <>
            <p className="rc">{rca.root_cause}</p>
            {rca.root_service && <div className="muted" style={{ marginBottom: 6 }}>Root service: <b style={{ color: "var(--text)" }}>{rca.root_service}</b>{rca.fault_type ? ` · fault class: ${humanize(rca.fault_type)}` : ""}</div>}
            {rca.explanation && rca.explanation !== rca.root_cause && <p className="explain">{rca.explanation}</p>}
            {rca.causes.length > 1 && (
              <ol className="causes" aria-label="Causes">
                {rca.causes.map((c, k) => (
                  <li key={k} className={c.primary ? "primary" : ""}>
                    <div className="cause-h">
                      <span className={`badge ${c.primary ? "cause-p" : "st"}`}>{c.primary ? "Primary" : "Contributing"}</span>
                      <b>{humanize(c.fault)}</b><span className="muted">on</span><code>{c.svc}</code>
                      <span className="cause-conf">{Math.round(c.confidence * 100)}%</span>
                    </div>
                    {c.why && <p className="cause-why">{c.why}</p>}
                    {c.evidence.length > 0 && <ul className="cause-ev">{c.evidence.slice(0, 3).map((e, j) => <li key={j}><span className={`k ${e.kind}`}>{e.kind}</span> <code>{e.text}</code></li>)}</ul>}
                  </li>
                ))}
              </ol>
            )}
            <div className="conf">
              <span className="muted">Confidence</span>
              <div className="bar" role="meter" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(rca.confidence * 100)} aria-label="Confidence">
                <i style={{ width: `${rca.confidence * 100}%`, background: confColor }} />
              </div>
              <b>{Math.round(rca.confidence * 100)}%</b>
              {rca.source && <span className="badge st" title="Analysis engine">{rca.source === "llm" ? "LLM" : rca.source === "fallback" ? "rule-based fallback" : rca.source}</span>}
            </div>
          </>
        ) : <p className="muted">Investigator agent is analysing metrics, logs and the dependency graph…</p>}
      </div>

      {rca && rca.evidence.length > 0 && (
        <div className="section">
          <h3>Evidence</h3>
          <ul className="ev">
            {rca.evidence.map((e, k) => (
              <li key={k}>
                <span className={`k ${e.kind}`}>{e.kind}</span>
                <code>{e.text}</code>
              </li>
            ))}
          </ul>
        </div>
      )}

      {rca && rca.correlated_alerts.length > 0 && (
        <div className="section">
          <h3>Correlated alerts ({rca.correlated_alerts.length})</h3>
          <ul className="ev">
            <Collapsible items={rca.correlated_alerts} limit={6} render={(a, k) => (
              <li key={k}><span className="k metric">{a.svc || "alert"}</span><code>{a.text}{a.ts ? ` @ ${fmtTime(a.ts)}` : ""}</code></li>
            )} />
          </ul>
        </div>
      )}

      <div className="section">
        <h3>Actions</h3>
        <div className="actions">
          {i.actions.map((a) => <ActionRow key={a.id} a={a} onDone={onDone} disabled={kill} />)}
          {!i.actions.length && <div className="muted">No actions executed yet.</div>}
        </div>
        {rca && rca.recommended_actions.length > 0 && (
          <>
            <h3 style={{ marginTop: 12 }}>Recommended by Remediator</h3>
            <ul className="ev">
              {rca.recommended_actions.map((r, k) => (
                <li key={k}><span className="k">{r.risk ?? "—"}</span><code>{r.kind}{r.svc ? `(${r.svc})` : ""}{r.reason ? ` · ${r.reason}` : ""}</code></li>
              ))}
            </ul>
          </>
        )}
      </div>

      <div className="section">
        <h3>Recovery verification</h3>
        {i.verification ? (
          <div className={`verify ${i.verification.status}`}>
            <b>{i.verification.status === "success" ? "✓ Recovered" : i.verification.status === "failed" ? "✕ Not recovered" : "… Verifying"}</b>
            <span>{i.verification.detail}</span>
          </div>
        ) : <div className="muted">Verification starts after an action executes.</div>}
      </div>

      <div className="section">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
          <h3 style={{ margin: 0 }}>Agent timeline</h3>
          {nCorr > 0 && (
            <button type="button" className="btn sm ghost" onClick={() => setShowCorr(!showCorr)} aria-pressed={showCorr}>
              {showCorr ? "Hide" : "Show"} {nCorr} correlation entries
            </button>
          )}
        </div>
        <ol className="timeline">
          <Collapsible items={showCorr ? i.timeline : i.timeline.filter((t) => t.kind !== "correlated")} limit={400} render={(t, k) => (
            <li key={k} className={`k-${t.kind}`}>
              <span className="when">{fmtTime(t.ts)}</span>
              <span className={`actor${t.actor.startsWith("teammate:") ? " tm-actor" : ""}`}>{t.actor.startsWith("teammate:") ? t.actor.slice(9) : t.actor}</span>
              <span>{t.kind === "consult_reply" ? <><b className="consult-tag">Consult reply</b> {t.text}</> : t.text}</span>
            </li>
          )} />
          {!i.timeline.length && <li>No timeline entries yet.</li>}
        </ol>
      </div>
    </section>
  );
}
