// "New ArcMate" conversational onboarding: real API when available, in-browser mock otherwise.
// POST /api/teammates/onboard {goal}
// POST /api/teammates/onboard/{sid}/answer {question_id, answer}
// POST /api/teammates/onboard/{sid}/confirm -> {teammate:{id,...}}
import { api, getToken, promptToken, setToken } from "./client";

export interface OnboardQuestion { id: string; text: string; why: string; suggestions: string[] }
export interface Threshold { metric: string; value: string; rationale: string }
export interface Draft {
  name?: string;
  scope: string[];
  thresholds: Threshold[];
  auto_heal: string[];
  needs_human: string[];
  schedule: string;
}
export interface OnboardState {
  sid: string;
  reasoning: string;
  inferred: string[];
  questions: OnboardQuestion[];
  draft: Draft;
  done: boolean;
  summary?: string;
}

const params = new URLSearchParams(typeof location !== "undefined" ? location.search : "");
const FORCE_MOCK = params.get("mock") === "1";
const BASE = (import.meta as any).env?.VITE_API_BASE ?? "";

class HttpError extends Error { constructor(public status: number, msg: string) { super(msg); } }

async function post(path: string, body: unknown, retried = false): Promise<any> {
  const ctl = new AbortController();
  const to = setTimeout(() => ctl.abort(), 45000);
  try {
    const r = await fetch(BASE + path, {
      method: "POST", signal: ctl.signal, body: JSON.stringify(body ?? {}),
      headers: { "Content-Type": "application/json", ...(getToken() ? { "X-Sentinel-Token": getToken() } : {}) },
    });
    if (r.status === 401 && !retried) {
      const t = promptToken();
      if (t != null && t.trim()) { setToken(t.trim()); return post(path, body, true); }
    }
    const ct = r.headers.get("content-type") ?? "";
    if (!r.ok) {
      const txt = await r.text().catch(() => "");
      let msg = txt || r.statusText;
      try { const j = JSON.parse(txt); msg = typeof j.detail === "string" ? j.detail : msg; } catch { /* text */ }
      throw new HttpError(r.status, msg);
    }
    if (ct.includes("text/html")) throw new TypeError("API not available");
    return r.json();
  } finally { clearTimeout(to); }
}

const str = (v: unknown) => (v == null ? "" : typeof v === "string" ? v : JSON.stringify(v));
const list = (v: unknown): string[] =>
  Array.isArray(v) ? v.map((x) => (typeof x === "string" ? x : str((x as any)?.name ?? (x as any)?.action ?? (x as any)?.label ?? x))) : v ? [str(v)] : [];

export function normDraft(d: any): Draft {
  d = d ?? {};
  let th: Threshold[] = [];
  const t = d.thresholds ?? d.slos ?? [];
  if (Array.isArray(t)) {
    th = t.map((x: any) => ({ metric: str(x.metric ?? x.name ?? x.key), value: str(x.value ?? x.threshold ?? x.limit), rationale: str(x.rationale ?? x.why ?? "") }));
  } else if (t && typeof t === "object") {
    th = Object.entries(t).map(([k, v]: [string, any]) =>
      v && typeof v === "object" ? { metric: k, value: str(v.value ?? v.threshold), rationale: str(v.rationale ?? v.why ?? "") } : { metric: k, value: str(v), rationale: "" });
  }
  const sched = d.schedule;
  return {
    name: d.name,
    scope: list(d.scope ?? d.services),
    thresholds: th,
    auto_heal: list(d.auto_heal ?? d.autoheal ?? d.auto_actions),
    needs_human: list(d.needs_human ?? d.critical_needs_human ?? d.critical ?? d.requires_approval),
    schedule: typeof sched === "string" ? sched : sched ? str(sched.cron ?? sched.description ?? sched.every ?? sched) : "",
  };
}

export function normState(r: any, prevSid = ""): OnboardState {
  r = r?.session ?? r ?? {};
  return {
    sid: str(r.sid ?? r.session_id ?? r.id ?? prevSid),
    reasoning: str(r.reasoning ?? ""),
    inferred: list(r.inferred),
    questions: (Array.isArray(r.questions) ? r.questions : []).map((q: any, i: number) => ({
      id: str(q.id ?? `q${i}`), text: str(q.text ?? q.question), why: str(q.why ?? q.rationale ?? ""), suggestions: list(q.suggestions ?? q.options),
    })),
    draft: normDraft(r.draft),
    done: Boolean(r.done),
    summary: r.summary == null ? undefined : str(r.summary),
  };
}

// ------------------------------------------------------------------ mock
const MOCK_Q: OnboardQuestion[] = [
  { id: "scope", text: "Which services should this ArcMate own?", why: "Scope sets its blast radius: it will never act outside these services.", suggestions: ["gateway, orders, payments", "All services", "payments only"] },
  { id: "latency", text: "What p95 latency should count as a breach?", why: "Your checkout path currently sits near 180 ms p95; I want a threshold that catches real regressions without paging on noise.", suggestions: ["400 ms", "800 ms", "Use the learned baseline"] },
  { id: "autoheal", text: "Which fixes may it apply on its own?", why: "Low-risk actions are reversible; anything else will wait for a human approval.", suggestions: ["Restart + clear cache", "Restart only", "Nothing, propose only"] },
  { id: "schedule", text: "When should it run a full health review?", why: "It watches continuously; the review is a deeper sweep that writes a summary to its page.", suggestions: ["Every 15 minutes", "Hourly", "Daily at 09:00"] },
];

class MockOnboard {
  private s = new Map<string, OnboardState & { asked: number }>();
  private n = 0;
  start(goal: string): OnboardState {
    const sid = `mock-${++this.n}`;
    const pay = /pay|checkout/i.test(goal);
    const st = {
      sid, asked: 1, done: false,
      reasoning: `You want: "${goal}". ${pay ? "This touches the payment path, so I'll treat payments and dbproxy as critical." : "I'll start from the services on the request path."} I'll ask a few questions to set scope, thresholds and what I'm allowed to fix without you.`,
      inferred: pay ? ["Critical path: gateway → orders → payments → dbproxy", "Database actions always need a human"] : ["Request path: gateway → orders → inventory"],
      questions: MOCK_Q.slice(0, 2),
      draft: {
        name: pay ? "Checkout guardian" : "Service guardian",
        scope: pay ? ["gateway", "orders", "payments"] : ["gateway", "orders"],
        thresholds: [{ metric: "error_rate", value: "> 2% for 2 min", rationale: "Baseline is ~0.3%; 2% sustained means real customer impact." }],
        auto_heal: ["restart (stateless)"],
        needs_human: ["rollback", "anything on dbproxy"],
        schedule: "",
      },
    };
    this.s.set(sid, st);
    return this.view(st);
  }
  answer(sid: string, qid: string, answer: string): OnboardState {
    const st = this.s.get(sid);
    if (!st) throw new Error("Unknown onboarding session");
    const d = st.draft;
    if (qid === "scope") d.scope = /all/i.test(answer) ? ["gateway", "orders", "payments", "inventory", "dbproxy"] : answer.split(/[,\s]+/).filter(Boolean).filter((x) => x !== "only");
    if (qid === "latency") d.thresholds = [...d.thresholds.filter((t) => t.metric !== "latency_p95"), { metric: "latency_p95", value: /baseline/i.test(answer) ? "3× learned baseline" : `> ${answer}`, rationale: "Chosen by you; well above today's ~180 ms p95, so it fires on real regressions." }];
    if (qid === "autoheal") d.auto_heal = /nothing/i.test(answer) ? [] : /cache/i.test(answer) ? ["restart (stateless)", "clear cache"] : ["restart (stateless)"];
    if (qid === "schedule") d.schedule = answer;
    st.questions = st.questions.filter((q) => q.id !== qid);
    if (st.questions.length === 0) {
      const next = MOCK_Q.slice(st.asked + 1, st.asked + 3);
      st.asked += 2;
      st.questions = next;
      st.reasoning = next.length ? "Got it. Two more things so I know what I can fix myself and how often to report." : "That's everything I need. Review the plan below; once you confirm I start watching right away.";
    } else st.reasoning = "Noted. One more on this round.";
    if (st.questions.length === 0) {
      st.done = true;
      st.summary = `${d.name} will watch ${d.scope.join(", ")}, auto-heal with ${d.auto_heal.join(" and ") || "no automatic actions"}, escalate ${d.needs_human.join(" and ")} to a human, and run a review ${d.schedule.toLowerCase() || "hourly"}.`;
    }
    return this.view(st);
  }
  draftOf(sid: string) { return this.s.get(sid)?.draft; }
  confirm(sid: string) {
    const st = this.s.get(sid);
    return { teammate: { id: `tm-${sid.replace("mock-", "")}-${Date.now().toString(36).slice(-4)}`, name: st?.draft.name ?? "ArcMate", status: "running" } };
  }
  private view(st: OnboardState & { asked: number }): OnboardState {
    const { asked: _a, ...rest } = st;
    return JSON.parse(JSON.stringify(rest));
  }
}

let mock: MockOnboard | null = null;
const m = () => (mock ??= new MockOnboard());
const mockSids = new Set<string>();
let useMock = FORCE_MOCK;
export const onboardIsMock = () => useMock;

const absent = (e: unknown) => !(e instanceof HttpError) || e.status === 404 || e.status === 405 || e.status >= 500;

export const onboardApi = {
  async start(goal: string): Promise<OnboardState> {
    if (!useMock) {
      try { return normState(await post("/api/teammates/onboard", { goal })); }
      catch (e) { if (!absent(e)) throw e; useMock = true; }
    }
    const s = m().start(goal);
    mockSids.add(s.sid);
    return s;
  },
  async answer(sid: string, question_id: string, answer: string): Promise<OnboardState> {
    if (mockSids.has(sid)) return m().answer(sid, question_id, answer);
    return normState(await post(`/api/teammates/onboard/${encodeURIComponent(sid)}/answer`, { question_id, answer }), sid);
  },
  async confirm(sid: string): Promise<{ id: string; name?: string }> {
    if (mockSids.has(sid)) {
      // Demo mode: put the ArcMate on the in-browser fleet so its page starts working immediately.
      const d = m().draftOf(sid);
      const t = await api.createTeammate({
        name: d?.name ?? "ArcMate", role: "Onboarded via chat", avatar: "", color: "#8b5cf6",
        scope: { services: d?.scope ?? [], signals: ["latency", "errors", "availability"], incidents: true }, autonomy: "auto-low-risk",
        schedule: [{ job: "health", every_s: 30 }],
        instructions: [d?.thresholds.map((x) => `${x.metric} ${x.value}`).join("; "), `Auto-heal: ${d?.auto_heal.join(", ")}`, `Needs human: ${d?.needs_human.join(", ")}`].filter(Boolean).join("\n"),
      });
      return { id: t.id, name: t.name };
    }
    const r = await post(`/api/teammates/onboard/${encodeURIComponent(sid)}/confirm`, {});
    const t = r?.teammate ?? r;
    return { id: str(t?.id), name: t?.name };
  },
};
