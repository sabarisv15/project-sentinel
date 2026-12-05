// Conversational onboarding: the user states a goal, the new ArcMate reasons from the dependency
// map and baselines, asks 1-2 targeted questions at a time (with "why I'm asking" and suggested
// answers), fills a live draft config, and ends in a review card. Confirm puts it on duty at once.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api } from "../api/client";
import { AUTONOMY, fmtEvery } from "../api/teammates";
import { TOPICS, TOPIC_LABEL, draftToTeammate, type OnboardDraft, type OnboardQuestion, type OnboardSession } from "../api/onboard";
import { Avatar, useFleet } from "../components/Fleet";
import { useApp } from "../state";

const GOALS = ["Watch checkout", "Guard the database tier", "Catch bad deploys on payments", "Find cost savings", "Keep orders fast at peak hours"];

function Question({ q, value, onPick, disabled }: { q: OnboardQuestion; value: string; onPick: (v: string) => void; disabled: boolean }) {
  const picked = value.split(" · ").filter(Boolean);
  const pick = (s: string) => {
    if (!q.multi) return onPick(s);
    onPick((picked.includes(s) ? picked.filter((x) => x !== s) : [...picked, s]).join(" · "));
  };
  return (
    <div className="ob-q">
      <div className="ob-q-top"><span className="badge st">{TOPIC_LABEL[q.topic] ?? q.topic}</span><b>{q.text}</b></div>
      {q.why && <div className="ob-why"><span>Why I'm asking:</span> {q.why}</div>}
      <div className="chips">
        {q.suggestions.map((s) => (
          <button key={s} type="button" className="chip toggle" aria-pressed={picked.includes(s)} onClick={() => pick(s)} disabled={disabled}>{s}</button>
        ))}
      </div>
      <label className="sr-only" htmlFor={`ans-${q.id}`}>Your answer</label>
      <input id={`ans-${q.id}`} type="text" placeholder="Or type your own answer…" value={value} onChange={(e) => onPick(e.target.value)} disabled={disabled} />
    </div>
  );
}

function DraftPanel({ d, filled, done }: { d: OnboardDraft; filled: Set<string>; done: boolean }) {
  const row = (topic: string, body: React.ReactNode, has: boolean) => (
    <div className={`dr-row${has ? " has" : ""}`}>
      <div className="dr-k">{TOPIC_LABEL[topic]}{filled.has(topic) && <span className="dr-ok" aria-label="confirmed">✓</span>}</div>
      <div className="dr-v">{has ? body : <span className="faint">pending…</span>}</div>
    </div>
  );
  return (
    <aside className="panel ob-draft" aria-label="Draft config">
      <div className="panel-head"><div><h2>Draft config</h2><p>{done ? "Ready to review." : "Fills in as we talk."}</p></div></div>
      <div className="dr-who">
        <Avatar t={{ name: d.name || "New", color: d.color, letters: (d.name || "AM").split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase() }} size={40} />
        <div><b>{d.name || "New ArcMate"}</b><div className="muted small">{d.role || "role pending"}</div></div>
      </div>
      {row("scope", <div className="chips">{d.services.map((s) => <span key={s} className="chip">{s}</span>)}</div>, d.services.length > 0)}
      {row("signals", <div className="chips">{d.signals.map((s) => <span key={s} className="chip sig">{s}</span>)}</div>, d.signals.length > 0)}
      {row("slo", <ul className="dr-list">{d.thresholds.map((t, i) => <li key={i}><b>{t.svc}</b> {t.metric} {t.op} {t.value}{t.unit} <span className="faint">({t.basis})</span></li>)}</ul>, d.thresholds.length > 0)}
      {row("hours", d.critical_hours, !!d.critical_hours)}
      {row("autonomy", (
        <div className="dr-pol">
          <div><span className="pol auto">Auto-heal</span> {d.auto_heal.join(", ") || "nothing"}</div>
          <div><span className="pol crit">Critical: ask first</span> {d.critical.join(", ") || "—"}</div>
        </div>
      ), filled.has("autonomy") || d.auto_heal.length > 0 || d.critical.length > 0)}
      {row("escalation", d.escalation, !!d.escalation)}
      {row("runbooks", <ul className="dr-list">{d.runbooks.map((r, i) => <li key={i}>{r}</li>)}</ul>, d.runbooks.length > 0)}
      {row("schedule", d.schedule.map((j) => `${j.job} every ${fmtEvery(j.every_s)}`).join(" · "), d.schedule.length > 0)}
    </aside>
  );
}

function Review({ d, onConfirm, busy, onEdit }: { d: OnboardDraft; onConfirm: () => void; busy: boolean; onEdit: (d: OnboardDraft) => void }) {
  const auto = AUTONOMY.find((a) => a.id === d.autonomy);
  return (
    <div className="ob-review" role="region" aria-label="Review">
      <div className="ob-review-head">
        <Avatar t={{ name: d.name, color: d.color }} size={44} />
        <div style={{ flex: 1, minWidth: 0 }}>
          <label className="sr-only" htmlFor="ob-name">Name</label>
          <input id="ob-name" type="text" className="ob-name" value={d.name} onChange={(e) => onEdit({ ...d, name: e.target.value })} />
          <div className="muted small">{d.role} · {auto?.label} · {d.services.join(", ")}</div>
        </div>
      </div>
      <ul className="dr-list">
        <li>{d.thresholds.length} SLO thresholds from observed baselines</li>
        <li>Auto-heals {d.auto_heal.join(", ") || "nothing"}; asks first for {d.critical.join(", ") || "nothing"}</li>
        {d.critical_hours && <li>Critical hours: {d.critical_hours}</li>}
        {d.escalation && <li>Escalation: {d.escalation}</li>}
        <li>Starts immediately with a baseline sweep, then {d.schedule.map((j) => `${j.job} every ${fmtEvery(j.every_s)}`).join(", ") || "incidents only"}</li>
      </ul>
      <button className="btn primary" onClick={onConfirm} disabled={busy || !d.name.trim()}>{busy ? "Putting on duty…" : `Confirm and put ${d.name || "ArcMate"} on duty`}</button>
    </div>
  );
}

export function NewArcMatePage() {
  const { toast } = useApp();
  const fleet = useFleet();
  const [s, setS] = useState<OnboardSession | null>(null);
  const [goal, setGoal] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [filled, setFilled] = useState<Set<string>>(new Set());
  const [draft, setDraft] = useState<OnboardDraft | null>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => { box.current?.scrollTo({ top: box.current.scrollHeight, behavior: "smooth" }); }, [s?.turns.length, s?.questions.length, busy]);
  useEffect(() => { if (s) setDraft(s.draft); }, [s]);

  const start = async (e?: FormEvent, preset?: string) => {
    e?.preventDefault();
    const g = (preset ?? goal).trim();
    if (!g) return;
    setBusy(true);
    try { setS(await api.onboardStart(g)); setFilled(new Set()); }
    catch (err) { toast(`Could not start: ${(err as Error).message}`, "err"); }
    finally { setBusy(false); }
  };
  const submit = async (e?: FormEvent) => {
    e?.preventDefault();
    if (!s) return;
    const a = Object.fromEntries(s.questions.map((q) => [q.id, (answers[q.id] ?? "").trim() || q.suggestions[0] || "ok"]));
    setBusy(true);
    try {
      const next = await api.onboardAnswer(s.sid, a);
      setFilled((f) => new Set([...f, ...s.questions.map((q) => q.topic)]));
      setAnswers({});
      setS(next);
    } catch (err) { toast(`Answer failed: ${(err as Error).message}`, "err"); }
    finally { setBusy(false); }
  };
  const confirm = async () => {
    if (!s || !draft) return;
    setBusy(true);
    try {
      const t = await api.onboardConfirm(s.sid, draftToTeammate(draft));
      toast(`${t.name} is on duty`, "ok");
      fleet.refresh();
      location.hash = `#/teammates/${t.id}`;
    } catch (err) { toast(`Create failed: ${(err as Error).message}`, "err"); setBusy(false); }
  };

  const progress = s ? (s.done ? TOPICS.length : filled.size) : 0;
  return (
    <div className="grid">
      <section className="panel" style={{ paddingBottom: 12 }}>
        <a className="back" href="#/teammates">← ArcMates</a>
        <div className="panel-head" style={{ marginBottom: 0 }}>
          <div><h2>New ArcMate</h2><p>Tell it what to look after. It reasons from your live topology and baselines, then asks only what it needs.</p></div>
          {s && <div className="ob-progress" aria-label={`${progress} of ${TOPICS.length} topics`}>{TOPICS.map((t) => <span key={t} className={filled.has(t) || s.done ? "on" : ""} title={TOPIC_LABEL[t]} />)}<b>{progress}/{TOPICS.length}</b></div>}
        </div>
      </section>
      <div className="grid cols-2">
        <section className="panel ob-chat" aria-label="Onboarding conversation">
          <div className="msgs" ref={box} aria-live="polite">
            <div className="msg bot">
              <div className="msg-from"><Avatar t={{ name: "New", color: "#6366f1", letters: "AM" }} size={18} /> New ArcMate</div>
              Hi. What should I monitor? Describe a goal in plain words, like "watch checkout" or "guard the database".
            </div>
            {s?.turns.map((m, k) => (
              <div key={k} className={`msg ${m.role === "user" ? "user" : "bot"}`}>
                {m.role !== "user" && <div className="msg-from"><Avatar t={{ name: draft?.name || "New", color: draft?.color }} size={18} /> {draft?.name || "New ArcMate"}{s.source === "builtin" ? "" : " · AI"}</div>}
                {m.reasoning.length > 0 && (
                  <div className="reasoning"><div className="r-h">Reasoning</div><ul>{m.reasoning.map((r, i) => <li key={i}>{r}</li>)}</ul></div>
                )}
                {m.text}
              </div>
            ))}
            {busy && <div className="msg bot thinking">Thinking…</div>}
            {s && !s.done && s.questions.length > 0 && !busy && (
              <form className="ob-qs" onSubmit={submit}>
                {s.questions.map((q) => <Question key={q.id} q={q} value={answers[q.id] ?? ""} onPick={(v) => setAnswers((a) => ({ ...a, [q.id]: v }))} disabled={busy} />)}
                <div><button className="btn primary" disabled={busy}>Answer{s.questions.length > 1 ? " both" : ""}</button> <span className="muted small">Unanswered questions take the first suggestion.</span></div>
              </form>
            )}
            {s?.done && draft && <Review d={draft} onEdit={setDraft} onConfirm={confirm} busy={busy} />}
          </div>
          {!s && (
            <>
              <div className="suggest">{GOALS.map((g) => <button key={g} className="btn sm ghost" onClick={() => { setGoal(g); start(undefined, g); }} disabled={busy}>{g}</button>)}</div>
              <form onSubmit={start}>
                <label className="sr-only" htmlFor="ob-goal">Goal</label>
                <input id="ob-goal" type="text" value={goal} onChange={(e) => setGoal(e.target.value)} placeholder="e.g. watch checkout" autoFocus />
                <button className="btn primary" disabled={!goal.trim() || busy}>Send</button>
              </form>
            </>
          )}
        </section>
        {draft ? <DraftPanel d={draft} filled={filled} done={!!s?.done} /> : (
          <aside className="panel ob-draft"><div className="panel-head"><div><h2>Draft config</h2><p>Fills in as we talk.</p></div></div><div className="empty">Start with a goal on the left.</div></aside>
        )}
      </div>
    </div>
  );
}
