import { useEffect, useRef, useState } from "react";
import { api } from "../api/client";

interface Msg { role: "user" | "bot"; text: string; evidence?: string[] }

const SUGGESTIONS = [
  "What's wrong right now?",
  "Why is payments failing?",
  "Which actions are pending approval?",
  "How healthy is dbproxy?",
];

export function AskSentinel() {
  const [msgs, setMsgs] = useState<Msg[]>([
    { role: "bot", text: "I'm Sentinel. Ask me about live service health, active incidents, root causes or pending actions. I answer from the current telemetry and cite the evidence I used." },
  ]);
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => { end.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [msgs]);

  const ask = async (question: string) => {
    if (!question.trim() || busy) return;
    setMsgs((m) => [...m, { role: "user", text: question }]);
    setQ("");
    setBusy(true);
    try {
      const r = await api.ask(question);
      setMsgs((m) => [...m, { role: "bot", text: r.answer, evidence: r.evidence }]);
    } catch (e) {
      setMsgs((m) => [...m, { role: "bot", text: `Sorry, I couldn't answer: ${(e as Error).message}` }]);
    } finally { setBusy(false); }
  };

  return (
    <section className="panel chat" aria-labelledby="ask-h">
      <div className="msgs" aria-live="polite">
        <h2 id="ask-h" className="sr-only">Ask Sentinel</h2>
        {msgs.map((m, i) => (
          <div key={i} className={`msg ${m.role}`}>
            {m.text}
            {m.evidence && m.evidence.length > 0 && (
              <div className="evidence">
                <span className="muted" style={{ fontSize: 12 }}>Evidence</span>
                {m.evidence.slice(0, 8).map((e, k) => <code key={k}>{e}</code>)}
              </div>
            )}
          </div>
        ))}
        {busy && <div className="msg bot muted thinking">Thinking…</div>}
        <div ref={end} />
      </div>
      <div>
        <div className="suggest">
          {SUGGESTIONS.map((s) => <button key={s} type="button" className="btn sm ghost" onClick={() => ask(s)} disabled={busy}>{s}</button>)}
        </div>
        <form onSubmit={(e) => { e.preventDefault(); ask(q); }}>
          <label htmlFor="ask-input" className="sr-only">Question</label>
          <input id="ask-input" type="text" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Ask about your infrastructure…" autoComplete="off" />
          <button type="submit" className="btn primary" disabled={busy || !q.trim()}>Ask</button>
        </form>
      </div>
    </section>
  );
}
