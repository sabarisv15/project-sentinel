import { useEffect, useState } from "react";
import { api } from "../api/client";
import { isActive, needsApproval } from "../api/normalize";
import type { Action, IncidentDetail as Detail } from "../api/types";
import { fmtDur, fmtTime, humanize } from "../lib/format";
import { usePoll } from "../lib/hooks";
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

function ActionRow({ a, onDone, disabled }: { a: Action; onDone: () => void; disabled: boolean }) {
  const { operator, toast } = useApp();
  const [busy, setBusy] = useState(false);
  const pending = needsApproval(a);
  const plan = (a.params as any)?.rollback_plan;
  const params = Object.entries(a.params ?? {}).filter(([k]) => k !== "rollback_plan" && k !== "dry_run");
  const act = async (approve: boolean) => {
    let reason = "";
    if (!approve) {
      reason = window.prompt("Reason for rejecting this action?", "Not safe right now") ?? "";
      if (reason === "" && !window.confirm("Reject without a reason?")) return;
    } else if (a.risk === "high" && !window.confirm(`Approve HIGH-risk action ${a.kind} on ${a.svc}?`)) return;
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
        <div className="sub">
          {plan ? `Rollback plan: ${plan}. ` : ""}
          {a.approved_by ? `Approved by ${a.approved_by}. ` : ""}
          {detail}
        </div>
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

export function IncidentDetail({ id }: { id: string }) {
  const { eventTick, refreshAll, overview, toast } = useApp();
  const { data, refresh, error } = usePoll<Detail | null>(() => api.incident(id), 2500, [id]);
  useEffect(() => { refresh(); }, [eventTick, refresh]);
  if (error && !data) return <div className="panel empty">Could not load incident {id}: {error}</div>;
  if (!data) return <div className="panel empty">Loading incident…</div>;
  const i = data;
  const rca = i.rca;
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
            <span className="muted mono">{i.id}</span>
          </div>
          <h2 id="inc-title">{i.title}</h2>
          <div className="muted">
            Opened {fmtTime(i.opened_ts)}
            {i.closed_ts ? ` · resolved ${fmtTime(i.closed_ts)} (MTTR ${fmtDur(i.closed_ts - i.opened_ts)})` : ` · open for ${fmtDur(Date.now() / 1000 - i.opened_ts)}`}
            {" · impacted: "}{i.services.join(", ") || "—"}
          </div>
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
            {rca.correlated_alerts.map((a, k) => (
              <li key={k}><span className="k metric">{a.svc || "alert"}</span><code>{a.text}{a.ts ? ` @ ${fmtTime(a.ts)}` : ""}</code></li>
            ))}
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
        <h3>Timeline</h3>
        <ol className="timeline">
          {i.timeline.map((t, k) => (
            <li key={k} className={`k-${t.kind}`}>
              <span className="when">{fmtTime(t.ts)}</span>
              <span className="actor">{t.actor}</span>
              <span>{t.text}</span>
            </li>
          ))}
          {!i.timeline.length && <li>No timeline entries yet.</li>}
        </ol>
      </div>
    </section>
  );
}
