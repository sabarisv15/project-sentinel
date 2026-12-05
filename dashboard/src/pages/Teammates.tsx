import { scopeLabel, type Teammate } from "../api/teammates";
import { Avatar, NeedsYou, TmStatus, useFleet } from "../components/Fleet";
import { fmtDur } from "../lib/format";

function Card({ t }: { t: Teammate }) {
  const s = t.stats;
  return (
    <a className={`tm-card${t.status === "waiting" ? " is-crit" : ""}${t.paused ? " is-paused" : ""}`} href={`#/teammates/${t.id}`} style={{ ["--tm" as any]: t.avatar.color }}>
      <div className="tm-top">
        <Avatar t={t} size={42} />
        <div className="tm-id">
          <div className="tm-name">{t.name}</div>
          <div className="tm-role">{t.role || "ArcMate"}</div>
        </div>
        <TmStatus t={t} />
      </div>
      <div className="chips">
        {scopeLabel(t.scope).map((x) => <span key={x} className="chip">{x}</span>)}
        {t.signals.slice(0, 4).map((x) => <span key={x} className="chip sig">{x}</span>)}
        {t.signals.length > 4 && <span className="chip sig">+{t.signals.length - 4}</span>}
      </div>
      <NeedsYou t={t} compact />
      <div className="tm-task">
        <span className="lbl">Now</span>
        <span>{t.current_task?.text ?? (t.paused ? "Paused by operator" : "Watching its scope, all quiet")}</span>
      </div>
      <dl className="tm-stats">
        <div><dt>Incidents</dt><dd>{s.incidents_handled}</dd></div>
        <div><dt>MTTR</dt><dd>{fmtDur(s.mttr_s)}</dd></div>
        <div><dt>Success</dt><dd>{s.success_rate == null ? "—" : `${Math.round(s.success_rate * 100)}%`}</dd></div>
        <div><dt>Spend</dt><dd title={s.estimated ? "Estimated LLM spend" : undefined}>${s.spend_usd.toFixed(2)}{s.estimated ? "*" : ""}</dd></div>
      </dl>
    </a>
  );
}

export function TeammatesPage() {
  const { fleet, summary } = useFleet();
  const waiting = fleet.filter((t) => t.status === "waiting").length;
  return (
    <div className="grid">
      <section className="panel">
        <div className="panel-head">
          <div>
            <h2>ArcMates</h2>
            <p>
              {summary?.auto_resolved_today != null && <><b className="ok-text">{summary.auto_resolved_today} auto-resolved today</b> · </>}
              {fleet.length} on the team · {fleet.filter((t) => t.status === "investigating").length} investigating
              {waiting > 0 && <> · <b className="bad-text">{waiting} need{waiting === 1 ? "s" : ""} you</b></>}
            </p>
          </div>
          <a className="btn primary" href="#/teammates/new">+ New ArcMate</a>
        </div>
        <p className="explain" style={{ marginTop: 0 }}>
          Each ArcMate owns one monitoring job with its own scope, schedule and standing brief. They heal and verify on their own and bring you in only for critical actions.
        </p>
        {fleet.length ? (
          <div className="tm-grid">{fleet.map((t) => <Card key={t.id} t={t} />)}</div>
        ) : (
          <div className="empty">Loading the fleet…</div>
        )}
        <p className="muted small" style={{ marginBottom: 0 }}>* LLM spend is estimated from token counts.</p>
      </section>
    </div>
  );
}
