import { useEffect, useRef, useState } from "react";
import { onboardApi, onboardIsMock, type Draft, type OnboardQuestion, type OnboardState } from "../api/onboard";
import "../onboard.css";

type Turn =
  | { kind: "user"; text: string }
  | { kind: "reason"; text: string; inferred: string[] }
  | { kind: "question"; q: OnboardQuestion; answer?: string };

const GOALS = [
  "Keep checkout healthy and fix the boring stuff overnight",
  "Watch payments and page me before customers notice",
  "Guard inventory against memory leaks",
];

function QuestionCard({ q, answer, busy, onAnswer }: { q: OnboardQuestion; answer?: string; busy: boolean; onAnswer: (a: string) => void }) {
  const [text, setText] = useState("");
  const id = `oq-${q.id}`;
  return (
    <div className={`ob-q${answer != null ? " answered" : ""}`} role="group" aria-labelledby={id}>
      <div className="ob-q-text" id={id}>{q.text}</div>
      {q.why && <div className="ob-why"><span>Why I'm asking</span> {q.why}</div>}
      {answer != null ? (
        <div className="ob-answer"><span className="muted">Your answer</span> {/^accept$/i.test(answer) ? "Accept as proposed" : answer}</div>
      ) : (
        <>
          {q.suggestions.length > 0 && (
            <div className="ob-chips">
              {q.suggestions.map((s) => (
                <button key={s} type="button" className={`ob-chip${/^accept$/i.test(s) ? " accept" : ""}`} disabled={busy} onClick={() => onAnswer(s)}>
                  {/^accept$/i.test(s) ? "Accept as proposed" : s}
                </button>
              ))}
            </div>
          )}
          <form className="ob-free" onSubmit={(e) => { e.preventDefault(); if (text.trim()) onAnswer(text.trim()); }}>
            <label htmlFor={`${id}-in`} className="sr-only">Answer: {q.text}</label>
            <input id={`${id}-in`} type="text" value={text} onChange={(e) => setText(e.target.value)} placeholder="Or type your own answer…" autoComplete="off" disabled={busy} />
            <button type="submit" className="btn sm" disabled={busy || !text.trim()}>Answer</button>
          </form>
        </>
      )}
    </div>
  );
}

function DraftPanel({ draft, live }: { draft: Draft | null; live: boolean }) {
  const d = draft;
  const empty = (s: string) => <div className="ob-none">{s}</div>;
  return (
    <aside className="panel ob-draft" aria-labelledby="ob-draft-h">
      <div className="panel-head">
        <div><h2 id="ob-draft-h">{d?.name || "Draft config"}</h2><p>Updates live as you answer.</p></div>
        {live && <span className="badge st-executing">Live draft</span>}
      </div>
      <div className="ob-sec">
        <h3>Scope</h3>
        {d?.scope.length ? <div className="ob-tags">{d.scope.map((s) => <span key={s} className="ob-tag">{s}</span>)}</div> : empty("Not set yet")}
      </div>
      <div className="ob-sec">
        <h3>Thresholds</h3>
        {d?.thresholds.length ? (
          <ul className="ob-th">
            {d.thresholds.map((t) => (
              <li key={t.metric}>
                <div className="ob-th-row"><code>{t.metric}</code><b>{t.value}</b></div>
                {t.rationale && <div className="ob-th-why">{t.rationale}</div>}
              </li>
            ))}
          </ul>
        ) : empty("Not set yet")}
      </div>
      <div className="ob-sec">
        <h3>Auto-heal</h3>
        {d?.auto_heal.length ? <ul className="ob-list ok">{d.auto_heal.map((a) => <li key={a}>{a}</li>)}</ul> : empty("No automatic actions")}
      </div>
      <div className="ob-sec">
        <h3>Critical · needs a human</h3>
        {d?.needs_human.length ? <ul className="ob-list warn">{d.needs_human.map((a) => <li key={a}>{a}</li>)}</ul> : empty("Not set yet")}
      </div>
      <div className="ob-sec">
        <h3>Schedule</h3>
        {d?.schedule ? <div>{d.schedule}</div> : empty("Not set yet")}
      </div>
    </aside>
  );
}

export function NewArcMatePage() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [st, setSt] = useState<OnboardState | null>(null);
  const [goal, setGoal] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const end = useRef<HTMLDivElement>(null);
  const shownInferred = useRef(new Set<string>());
  const lastReason = useRef("");
  useEffect(() => { end.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [turns, st?.done, busy]);

  const absorb = (s: OnboardState, asked: Set<string>) => {
    const add: Turn[] = [];
    const fresh = s.inferred.filter((x) => !shownInferred.current.has(x));
    fresh.forEach((x) => shownInferred.current.add(x));
    if (s.reasoning && s.reasoning !== lastReason.current) { add.push({ kind: "reason", text: s.reasoning, inferred: fresh }); lastReason.current = s.reasoning; }
    for (const q of s.questions) if (!asked.has(q.id)) add.push({ kind: "question", q });
    setTurns((t) => [...t, ...add]);
    setSt(s);
  };
  const askedIds = (t: Turn[]) => new Set(t.filter((x): x is Extract<Turn, { kind: "question" }> => x.kind === "question" && x.answer == null).map((x) => x.q.id));

  const start = async (g: string) => {
    if (!g.trim() || busy) return;
    setErr(null); setBusy(true);
    shownInferred.current = new Set();
    lastReason.current = "";
    setTurns([{ kind: "user", text: g.trim() }]);
    setGoal("");
    try { absorb(await onboardApi.start(g.trim()), new Set()); }
    catch (e) { setErr(`Couldn't start onboarding: ${(e as Error).message}`); setTurns([]); }
    finally { setBusy(false); }
  };

  const answer = async (q: OnboardQuestion, a: string) => {
    if (!st || busy) return;
    setErr(null); setBusy(true);
    let pending = new Set<string>();
    setTurns((t) => {
      const next = t.map((x) => (x.kind === "question" && x.q.id === q.id && x.answer == null ? { ...x, answer: a } : x));
      pending = askedIds(next);
      return next;
    });
    try { absorb(await onboardApi.answer(st.sid, q.id, a), pending); }
    catch (e) {
      setErr(`Answer not saved: ${(e as Error).message}`);
      setTurns((t) => t.map((x) => (x.kind === "question" && x.q.id === q.id ? { ...x, answer: undefined } : x)));
    } finally { setBusy(false); }
  };

  const confirm = async () => {
    if (!st || busy) return;
    setErr(null); setBusy(true);
    try {
      const tm = await onboardApi.confirm(st.sid);
      if (!tm.id) throw new Error("No teammate id returned");
      location.hash = `#/teammates/${encodeURIComponent(tm.id)}`;
    } catch (e) { setErr(`Confirm failed: ${(e as Error).message}`); setBusy(false); }
  };

  const started = turns.length > 0;
  return (
    <div className="ob-wrap">
      <section className="panel ob-chat" aria-labelledby="ob-h">
        <div className="panel-head">
          <div>
            <h2 id="ob-h">New ArcMate</h2>
            <p>Describe the outcome you want. Your ArcMate asks only what it can't infer, then starts work as soon as you confirm.</p>
          </div>
          {onboardIsMock() && started && <span className="source"><span className="dot" style={{ background: "var(--warn)" }} aria-hidden="true" />Demo data</span>}
        </div>
        <div className="ob-msgs" aria-live="polite">
          {!started && (
            <div className="ob-intro">
              <div className="msg bot">What should your new ArcMate take care of? Tell me the goal in your own words; I'll work out scope, thresholds and what it may fix without asking.</div>
              <div className="ob-chips">
                {GOALS.map((g) => <button key={g} type="button" className="ob-chip" onClick={() => start(g)} disabled={busy}>{g}</button>)}
              </div>
            </div>
          )}
          {turns.map((t, i) =>
            t.kind === "user" ? <div key={i} className="msg user">{t.text}</div>
              : t.kind === "reason" ? (
                <div key={i} className="ob-reason">
                  <div className="ob-reason-k">Reasoning</div>
                  <div>{t.text}</div>
                  {t.inferred.length > 0 && (
                    <ul className="ob-inferred">{t.inferred.map((x) => <li key={x}><span className="muted">Inferred</span> {x}</li>)}</ul>
                  )}
                </div>
              )
              : <QuestionCard key={i} q={t.q} answer={t.answer} busy={busy} onAnswer={(a) => answer(t.q, a)} />,
          )}
          {busy && <div className="msg bot muted">Thinking…</div>}
          {st?.done && !busy && (
            <div className="ob-review" aria-labelledby="ob-rev-h">
              <h3 id="ob-rev-h">Review</h3>
              <p className="ob-review-sum">{st.summary || `${st.draft.name || "This ArcMate"} goes on duty for ${st.draft.scope.join(", ") || "its services"} as soon as you confirm, starting with a baseline sweep.`}</p>
              <ul className="ob-review-grid">
                <li><span>Scope</span>{st.draft.scope.join(", ") || "—"}</li>
                <li><span>Auto-heal</span>{st.draft.auto_heal.join(", ") || "None"}</li>
                <li><span>Needs a human</span>{st.draft.needs_human.join(", ") || "—"}</li>
                <li><span>Schedule</span>{st.draft.schedule || "—"}</li>
                {st.draft.escalation && <li><span>Escalate to</span>{st.draft.escalation}</li>}
                {st.draft.maintenance_window && <li><span>Maintenance window</span>{st.draft.maintenance_window}</li>}
              </ul>
              <div className="ob-review-foot">
                <span className="muted">It starts working the moment you confirm.</span>
                <button type="button" className="btn primary" onClick={confirm} disabled={busy}>Confirm and create</button>
              </div>
            </div>
          )}
          {err && <div className="banner" role="alert">{err}</div>}
          <div ref={end} />
        </div>
        {!started && (
          <form className="ob-goal" onSubmit={(e) => { e.preventDefault(); start(goal); }}>
            <label htmlFor="ob-goal-in" className="sr-only">Goal</label>
            <input id="ob-goal-in" type="text" value={goal} onChange={(e) => setGoal(e.target.value)} placeholder="e.g. Keep checkout under 400 ms and restart anything that crashes" autoComplete="off" autoFocus />
            <button type="submit" className="btn primary" disabled={busy || !goal.trim()}>Start</button>
          </form>
        )}
      </section>
      <DraftPanel draft={st?.draft ?? null} live={Boolean(st && !st.done)} />
    </div>
  );
}
