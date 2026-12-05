import { useState } from "react";
import { api } from "../api/client";
import { FAULTS, type Fault } from "../api/types";
import { humanize } from "../lib/format";
import { useApp } from "../state";

const DESC: Record<Fault, string> = {
  cpu_spike: "Burn CPU in request path",
  memory_leak: "Grow RSS steadily",
  latency: "Add slow responses",
  error_burst: "Return HTTP 5xx",
  crash: "Kill the process",
  bad_deploy: "Ship a buggy version",
  db_pool_exhaustion: "Hold all DB connections",
  dependency_timeout: "Hang downstream calls",
};
const SUGGEST: Partial<Record<Fault, string>> = { db_pool_exhaustion: "dbproxy", bad_deploy: "payments", memory_leak: "orders", crash: "inventory" };

export function ChaosPanel({ services, compact }: { services: string[]; compact?: boolean }) {
  const { toast, refreshAll } = useApp();
  const [svc, setSvc] = useState("payments");
  const [dur, setDur] = useState(90);
  const [busy, setBusy] = useState<string | null>(null);
  const target = services.includes(svc) ? svc : services[0] ?? "payments";

  const inject = async (fault: Fault) => {
    setBusy(fault);
    try {
      const r: any = await api.chaos(target, fault, dur);
      if (r && r.ok === false) toast(`Chaos failed: ${r.detail ?? "error"}`, "err");
      else toast(`Injected ${humanize(fault)} into ${target} for ${dur}s. Watch Sentinel detect and heal it.`, "info");
      refreshAll();
    } catch (e) { toast(`Chaos failed: ${(e as Error).message}`, "err"); }
    finally { setBusy(null); }
  };

  return (
    <section className="panel" aria-labelledby="chaos-h">
      <div className="panel-head">
        <div>
          <h2 id="chaos-h">Chaos lab</h2>
          <p>Inject a real fault into the demo stack. Sentinel should detect, diagnose and remediate it.</p>
        </div>
      </div>
      <div className="form-row">
        <label className="field">Target service
          <select value={target} onChange={(e) => setSvc(e.target.value)}>
            {services.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </label>
        <label className="field">Duration (s)
          <input type="number" min={10} max={900} step={10} value={dur} onChange={(e) => setDur(Math.max(10, Number(e.target.value) || 60))} style={{ width: 100 }} />
        </label>
      </div>
      <div className="chaos-grid">
        {FAULTS.map((f) => (
          <button key={f} type="button" className="chaos-btn" disabled={busy !== null} onClick={() => inject(f)}
            aria-label={`Inject ${humanize(f)} into ${target}`}>
            <b>⚡ {humanize(f)}</b>
            <span>{busy === f ? "injecting…" : compact ? DESC[f] : `${DESC[f]}${SUGGEST[f] ? ` · try ${SUGGEST[f]}` : ""}`}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
