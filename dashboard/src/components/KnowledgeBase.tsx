import { useState } from "react";
import { api } from "../api/client";
import { fmtAgo } from "../lib/format";
import { usePoll } from "../lib/hooks";

export function KnowledgeBase() {
  const { data } = usePoll(() => api.kb(), 8000);
  const [q, setQ] = useState("");
  const rows = (data ?? []).filter((k) => !q || JSON.stringify(k).toLowerCase().includes(q.toLowerCase()));
  return (
    <section className="panel" aria-labelledby="kb-h">
      <div className="panel-head">
        <div>
          <h2 id="kb-h">Knowledge base</h2>
          <p>Every resolved incident is stored with its signature, root cause and the fix that worked. The Investigator reuses it for similar incidents.</p>
        </div>
        <label className="field">Search
          <input type="text" value={q} onChange={(e) => setQ(e.target.value)} placeholder="e.g. payments, rollback" />
        </label>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr><th>Signature</th><th>Incident</th><th>Root cause</th><th>Resolution</th><th>Outcome</th><th>Learned</th></tr>
          </thead>
          <tbody>
            {rows.map((k) => (
              <tr key={k.id}>
                <td><code>{k.signature}</code></td>
                <td>{k.title}</td>
                <td>{k.root_cause}</td>
                <td><code>{k.resolution}</code></td>
                <td><span className={`badge st ${/success|resolved|ok/i.test(k.outcome) ? "st-success" : /fail/i.test(k.outcome) ? "st-failed" : "st-pending"}`}>{k.outcome || "—"}</span></td>
                <td className="muted">{fmtAgo(k.ts)}</td>
              </tr>
            ))}
            {!rows.length && <tr><td colSpan={6} className="muted">{data ? "No entries match." : "Loading…"}</td></tr>}
          </tbody>
        </table>
      </div>
    </section>
  );
}
