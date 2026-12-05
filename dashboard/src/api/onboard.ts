// Conversational onboarding for a new ArcMate.
// The live API (POST /api/teammates/onboard, /onboard/{sid}/answer) drives this when available;
// LocalOnboarding is the builtin engine used when the backend is absent. It reasons from the
// real dependency map and observed baselines, asks 1-2 targeted questions at a time, and fills
// in a draft config that ends in a review card.
import type { Overview, Topology } from "./types";
import { initials, type Autonomy, type TeammateDraft } from "./teammates";

type Any = Record<string, any>;
const str = (v: unknown, d = "") => (v == null ? d : String(v));

export type Topic = "scope" | "slo" | "signals" | "hours" | "autonomy" | "escalation" | "runbooks" | "schedule" | "name" | string;

export interface OnboardQuestion {
  id: string;
  topic: Topic;
  text: string;
  why: string;
  suggestions: string[];
  multi?: boolean;
}
export interface OnboardTurn { role: "user" | "arcmate"; text: string; reasoning: string[]; ts: number }
export interface Threshold { svc: string; metric: string; op: string; value: number; unit: string; basis: string }
export interface OnboardDraft {
  name: string;
  role: string;
  color: string;
  services: string[];
  signals: string[];
  thresholds: Threshold[];
  critical_hours: string;
  auto_heal: string[];
  critical: string[];
  autonomy: Autonomy;
  escalation: string;
  runbooks: string[];
  schedule: { job: string; every_s: number }[];
  instructions: string;
}
export interface OnboardSession {
  sid: string;
  turns: OnboardTurn[];
  questions: OnboardQuestion[];
  draft: OnboardDraft;
  done: boolean;
  source: "arcmate" | "builtin";
}

export const TOPIC_LABEL: Record<string, string> = {
  scope: "Scope", slo: "SLO thresholds", signals: "Signals", hours: "Critical hours", autonomy: "Autonomy limits",
  escalation: "Escalation", runbooks: "Runbooks", schedule: "Schedule", name: "Name",
};
export const TOPICS = ["scope", "signals", "slo", "hours", "autonomy", "escalation", "runbooks", "schedule"];

export function emptyDraft(): OnboardDraft {
  return {
    name: "", role: "", color: "#6366f1", services: [], signals: [], thresholds: [], critical_hours: "",
    auto_heal: [], critical: [], autonomy: "auto-low-risk", escalation: "", runbooks: [], schedule: [], instructions: "",
  };
}

/** Convert the onboarding draft into the POST /api/teammates body. */
export function draftToTeammate(d: OnboardDraft): TeammateDraft {
  const brief = [
    d.instructions,
    d.thresholds.length ? `SLOs: ${d.thresholds.map((t) => `${t.svc} ${t.metric} ${t.op} ${t.value}${t.unit}`).join("; ")}.` : "",
    d.critical_hours ? `Critical hours: ${d.critical_hours}.` : "",
    d.auto_heal.length ? `Auto-heal without asking: ${d.auto_heal.join(", ")}.` : "",
    d.critical.length ? `Always ask first (critical): ${d.critical.join(", ")}.` : "",
    d.escalation ? `Escalation: ${d.escalation}.` : "",
    d.runbooks.length ? `Runbooks: ${d.runbooks.join("; ")}.` : "",
  ].filter(Boolean).join("\n");
  return {
    name: d.name || "New ArcMate", role: d.role, avatar: initials(d.name || "New ArcMate"), color: d.color,
    scope: { services: d.services, signals: d.signals, incidents: true }, autonomy: d.autonomy, schedule: d.schedule, instructions: brief,
  };
}

// ---------- normalizers for the live API ----------
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map((x) => str(x)).filter(Boolean) : typeof v === "string" && v ? [v] : []);

export function normQuestion(q: Any, i = 0): OnboardQuestion {
  return {
    id: str(q.id ?? q.key ?? q.topic, `q${i}`), topic: str(q.topic ?? q.id, "scope"), text: str(q.text ?? q.question ?? q.q),
    why: str(q.why ?? q.reason ?? q.why_asking), suggestions: list(q.suggestions ?? q.options ?? q.choices), multi: Boolean(q.multi ?? q.multiple),
  };
}
export function normDraft(d: Any | null | undefined, prev: OnboardDraft = emptyDraft()): OnboardDraft {
  if (!d) return prev;
  const sc = d.scope && typeof d.scope === "object" && !Array.isArray(d.scope) ? d.scope : { services: d.scope ?? d.services, signals: d.signals };
  const rawTh = d.thresholds ?? d.slos;
  const th: Any[] = Array.isArray(rawTh) ? rawTh : rawTh && typeof rawTh === "object"
    ? Object.entries(rawTh as Any).flatMap(([svc, v]: [string, any]) => [
      ...(v?.p95_ms != null ? [{ svc, metric: "p95", op: ">", value: v.p95_ms, unit: " ms", basis: v.why ?? "" }] : []),
      ...(v?.error_rate != null ? [{ svc, metric: "error rate", op: ">", value: +(Number(v.error_rate) * (v.error_rate < 1 ? 100 : 1)).toFixed(2), unit: "%", basis: "" }] : []),
    ]) : [];
  const pol = d.policy ?? d.autonomy_limits ?? {};
  return {
    ...prev,
    name: str(d.name, prev.name), role: str(d.role, prev.role), color: str(d.color, prev.color),
    services: sc.services != null ? list(sc.services) : prev.services,
    signals: sc.signals != null ? list(sc.signals) : prev.signals,
    thresholds: th.length ? th.map((t: Any) => ({ svc: str(t.svc ?? t.service), metric: str(t.metric ?? t.signal), op: str(t.op, ">"), value: Number(t.value ?? t.threshold ?? 0), unit: str(t.unit), basis: str(t.basis ?? t.reason) })) : prev.thresholds,
    critical_hours: str(d.critical_hours ?? d.hours ?? d.maintenance_window, prev.critical_hours),
    auto_heal: list(d.auto_heal ?? pol.auto_heal ?? pol.auto).length ? list(d.auto_heal ?? pol.auto_heal ?? pol.auto) : prev.auto_heal,
    critical: list(d.critical_requires_human ?? d.critical ?? pol.critical ?? pol.ask).length ? list(d.critical_requires_human ?? d.critical ?? pol.critical ?? pol.ask) : prev.critical,
    autonomy: (["observe", "propose", "auto-low-risk"].includes(str(d.autonomy)) ? d.autonomy : prev.autonomy) as Autonomy,
    escalation: str(d.escalation, prev.escalation),
    runbooks: d.runbooks != null || d.runbook_notes != null ? list(d.runbooks ?? d.runbook_notes) : prev.runbooks,
    schedule: Array.isArray(d.schedule) ? d.schedule.map((j: any) => (typeof j === "string" ? { job: j.split(/\s/)[0], every_s: Number(j.match(/(\d+)\s*s/)?.[1] ?? (/(\d+)\s*m/.test(j) ? Number(j.match(/(\d+)\s*m/)![1]) * 60 : 60)) } : { job: str(j.job), every_s: Number(j.every_s ?? 60) })) : prev.schedule,
    instructions: str(d.instructions, prev.instructions),
  };
}
export function normSession(r: Any, prev?: OnboardSession): OnboardSession {
  const turns: OnboardTurn[] = prev ? [...prev.turns] : [];
  const msgs = Array.isArray(r.turns ?? r.messages) ? (r.turns ?? r.messages) : null;
  const toTurn = (m: Any): OnboardTurn => ({
    role: str(m.role) === "user" ? "user" : "arcmate", text: str(m.text ?? m.content), ts: Number(m.ts ?? Date.now() / 1000),
    reasoning: list(m.reasoning ?? m.thoughts),
  });
  if (msgs) { turns.length = 0; msgs.forEach((m: Any) => turns.push(toTurn(m))); }
  else if (r.reply || r.message || r.reasoning) {
    const reasoning = typeof r.reasoning === "string" ? r.reasoning.split(/\n+|(?<=\.)\s+(?=[A-Z])/).map((x: string) => x.trim()).filter(Boolean) : r.reasoning;
    turns.push(toTurn({ role: "arcmate", text: r.reply ?? r.message ?? (r.done ? "That's everything. Review and confirm." : "Here's what I inferred. A couple of questions:"), reasoning }));
  }
  return {
    sid: str(r.sid ?? r.session_id ?? r.id ?? prev?.sid),
    turns,
    questions: (Array.isArray(r.questions) ? r.questions : r.question ? [r.question] : []).map(normQuestion),
    draft: normDraft({ ...(r.inferred ?? {}), ...(r.draft ?? r.config ?? {}), ...(r.summary ?? {}) }, prev?.draft),
    done: Boolean(r.done ?? r.complete ?? r.ready),
    source: str(r.source) === "arcmate" ? "arcmate" : "builtin",
  };
}

// ---------- builtin engine ----------
const GOALS: { re: RegExp; label: string; entry: string[]; name: string; role: string; color: string }[] = [
  { re: /checkout|purchase|buy|cart|order flow/, label: "checkout", entry: ["gateway"], name: "Checkout Guardian", role: "On-call for checkout", color: "#7c3aed" },
  { re: /database|\bdb\b|postgres|pool|sql/, label: "the database tier", entry: ["dbproxy"], name: "Database Guardian", role: "Database Guardian", color: "#f59e0b" },
  { re: /deploy|release|rollout|version/, label: "releases", entry: ["*"], name: "Release Guard", role: "Release Guard", color: "#ef4444" },
  { re: /cost|spend|capacity|replica|right.?siz/, label: "cost and capacity", entry: ["*"], name: "Cost Analyst", role: "Cost Analyst", color: "#10b981" },
  { re: /log|exception|stack/, label: "error logs", entry: ["*"], name: "Log Analyst", role: "Log Analyst", color: "#ec4899" },
  { re: /everything|all services|whole|platform/, label: "the whole platform", entry: ["*"], name: "Platform On-call", role: "On-call for all services", color: "#0ea5e9" },
];

const ms = (v: number) => `${Math.round(v)} ms`;
const pct = (v: number) => `${(v * 100).toFixed(v < 0.01 ? 2 : 1)}%`;

export class LocalOnboarding {
  s: OnboardSession;
  private asked = new Set<string>();
  constructor(private ov: Overview, private topo: Topology, goal: string) {
    this.s = { sid: `local-${Math.random().toString(36).slice(2, 8)}`, turns: [], questions: [], draft: emptyDraft(), done: false, source: "builtin" };
    this.user(goal);
    this.start(goal);
  }
  private user(text: string) { this.s.turns.push({ role: "user", text, reasoning: [], ts: Date.now() / 1000 }); }
  private say(text: string, reasoning: string[] = []) { this.s.turns.push({ role: "arcmate", text, reasoning, ts: Date.now() / 1000 }); }
  private svc(name: string) { return this.ov.services.find((s) => s.name === name); }
  private all() { return this.ov.services.map((s) => s.name); }
  private downstream(from: string[]): string[] {
    const out: string[] = [];
    const q = [...from];
    while (q.length) {
      const n = q.shift()!;
      if (out.includes(n)) continue;
      out.push(n);
      this.topo.edges.filter((e) => e.from === n).forEach((e) => q.push(e.to));
    }
    return out;
  }
  private chain(svcs: string[]): string {
    // longest simple path through the chosen services, for a readable "a → b → c (+d)"
    const best = (n: string, seen: string[]): string[] => {
      const nxt = this.topo.edges.filter((e) => e.from === n && svcs.includes(e.to) && !seen.includes(e.to));
      let b = [n];
      for (const e of nxt) { const p = [n, ...best(e.to, [...seen, n])]; if (p.length > b.length) b = p; }
      return b;
    };
    const roots = svcs.filter((s) => !this.topo.edges.some((e) => e.to === s && svcs.includes(e.from)));
    let path: string[] = [];
    for (const r of roots.length ? roots : svcs) { const p = best(r, []); if (p.length > path.length) path = p; }
    const rest = svcs.filter((s) => !path.includes(s));
    return `${path.join(" → ")}${rest.length ? ` (+${rest.join(", ")})` : ""}`;
  }
  private baseline(svcs: string[]): string[] {
    return svcs.map((n) => this.svc(n)).filter(Boolean).map((s) => `${s!.name}: p95 ${ms(s!.latency_p95_ms)}, errors ${pct(s!.error_rate)}, ${s!.replicas} replica${s!.replicas > 1 ? "s" : ""}${s!.status !== "ok" ? `, currently ${s!.status}` : ""}`);
  }

  private start(goal: string) {
    const g = goal.toLowerCase();
    const named = this.all().filter((n) => g.includes(n));
    const hit = GOALS.find((x) => x.re.test(g));
    let services: string[];
    const reasoning: string[] = [];
    if (named.length) {
      services = named;
      const deps = this.downstream(named).filter((s) => !named.includes(s));
      reasoning.push(`You named ${named.join(", ")} directly.${deps.length ? ` In the dependency map ${named.length > 1 ? "they call" : "it calls"} ${deps.join(", ")}; I'll consult their owners rather than own them.` : ""}`);
    } else if (hit && !hit.entry.includes("*")) {
      services = this.downstream(hit.entry);
      reasoning.push(`"${goal}" maps to ${hit.label}; following the dependency map from ${hit.entry.join(", ")} gives ${this.chain(services)}.`);
    } else {
      services = this.all();
      reasoning.push(hit ? `${hit.label[0].toUpperCase() + hit.label.slice(1)} is a cross-cutting job, so the natural scope is every service.` : `I couldn't map "${goal}" to a specific path, so I'm starting broad with every service.`);
    }
    const d = this.s.draft;
    d.services = services;
    d.name = hit?.name ?? (named.length ? `${named.map((n) => n[0].toUpperCase() + n.slice(1)).join(" & ")} On-call` : "Platform On-call");
    d.role = hit?.role ?? `On-call for ${named.join(", ") || "all services"}`;
    d.color = hit?.color ?? "#0ea5e9";
    d.signals = hit?.label === "cost and capacity" ? ["cost", "capacity", "resources"] : hit?.label === "releases" ? ["deploys", "errors", "latency"]
      : hit?.label === "error logs" ? ["logs", "errors"] : services.includes("dbproxy") && services.length === 1 ? ["pool", "latency", "errors", "availability"] : ["latency", "errors", "availability", "resources"];
    d.instructions = `Goal: ${goal}.`;
    reasoning.push(...this.baseline(services).map((b) => `Observed now: ${b}.`));
    const unhealthy = services.filter((n) => this.svc(n)?.status !== "ok");
    if (unhealthy.length) reasoning.push(`${unhealthy.join(", ")} ${unhealthy.length > 1 ? "are" : "is"} not healthy right now, which I'll factor into the thresholds.`);
    if (services.includes("dbproxy") && services.length > 1) reasoning.push("dbproxy sits under this path; actions on the database tier are high risk, so I'll treat them as critical.");
    this.say(
      `Here's my read: ${hit && !hit.entry.includes("*") ? `${hit.label} = ${this.chain(services)}` : `scope = ${this.chain(services)}`}. I've drafted a scope and signals; a couple of questions to get the rest right.`,
      reasoning,
    );
    this.next();
  }

  private q(id: Topic): OnboardQuestion {
    const d = this.s.draft;
    const svcs = d.services;
    const lead = svcs.map((n) => this.svc(n)).filter(Boolean).sort((a, b) => b!.latency_p95_ms - a!.latency_p95_ms)[0];
    switch (id) {
      case "scope": {
        const extra = this.all().filter((n) => !svcs.includes(n));
        return { id, topic: id, text: `Is ${svcs.join(", ")} the right scope?`, why: "Scope decides which incidents I own and which I only consult on.", suggestions: ["Yes, that's right", ...extra.slice(0, 2).map((e) => `Also include ${e}`), ...(svcs.length > 1 ? [`Only ${svcs[0]}`] : [])] };
      }
      case "signals":
        return { id, topic: id, text: `I'll watch ${d.signals.join(", ")}. Anything else?`, why: "Signals I don't watch can't trigger an investigation.", suggestions: ["Looks good", "Add deploys", "Add logs", "Add cost"], multi: true };
      case "slo": {
        const base = lead ? lead.latency_p95_ms : 50;
        return {
          id, topic: id,
          text: `I propose alerting at p95 > 2x baseline${lead ? ` (${lead.name}: ${ms(base * 2)})` : ""} or error rate > 1% for 2 minutes. OK?`,
          why: `Thresholds come from observed baselines${lead ? ` (${lead.name} p95 is ${ms(base)} now)` : ""}; too tight pages you on noise, too loose misses real regressions.`,
          suggestions: ["Use proposed thresholds", "Tighter (1.5x baseline)", "Looser (3x baseline)"],
        };
      }
      case "hours":
        return { id, topic: id, text: "When is this most critical?", why: "During critical hours I'll escalate faster and avoid risky changes.", suggestions: ["24/7", "Business hours 09:00-18:00 IST", "Peak 18:00-23:00 IST", "Weekends only"] };
      case "autonomy":
        return {
          id, topic: id, text: "What may I do without asking?",
          why: `Owner policy: I act on my own and only bring you in for critical actions.${svcs.includes("dbproxy") ? " Anything touching dbproxy stays critical." : ""}`,
          suggestions: ["Restart + scale + rollback, ask for the rest", "Restart only, ask for the rest", "Only propose, I'll approve everything"],
        };
      case "escalation":
        return { id, topic: id, text: "If something critical needs you and nobody answers in 10 minutes, what should I do?", why: "Critical actions wait for a human, so I need a fallback.", suggestions: ["Escalate to the on-call lead", "Keep waiting, stay safe", "Engage the kill switch"] };
      case "runbooks":
        return { id, topic: id, text: "Any runbooks or known fixes I should follow?", why: "Past fixes in the knowledge base already guide me; your runbooks take precedence.", suggestions: ["Use the knowledge base", "Clear cache before restarting", "Never restart during critical hours"], multi: true };
      case "schedule":
        return { id, topic: id, text: "Besides incidents, how often should I run proactive checks?", why: "Scheduled checks catch slow trends (memory leaks, pool creep) before they page anyone.", suggestions: ["Health every 30s + forecast every 1m", "Health every 1m only", "Daily digest only"] };
      default:
        return { id, topic: id, text: "What should I call myself?", why: "The name shows up on incidents I own.", suggestions: [d.name] };
    }
  }

  private next() {
    const pending = TOPICS.filter((t) => !this.asked.has(t));
    const batch = pending.slice(0, 2);
    batch.forEach((t) => this.asked.add(t));
    this.s.questions = batch.map((t) => this.q(t));
    if (!batch.length) {
      this.s.done = true;
      this.say(`That's everything. Review the config on the right and confirm to put ${this.s.draft.name} on duty.`, [
        `${this.s.draft.services.length} services, ${this.s.draft.thresholds.length} thresholds, ${this.s.draft.auto_heal.length} auto-heal actions, ${this.s.draft.critical.length} critical rules.`,
      ]);
    }
  }

  answer(answers: Record<string, string>): OnboardSession {
    const d = this.s.draft;
    const why: string[] = [];
    const said = Object.values(answers).filter(Boolean).join(" · ");
    if (said) this.user(said);
    for (const [qid, raw] of Object.entries(answers)) {
      const a = raw.toLowerCase();
      const topic = this.s.questions.find((q) => q.id === qid)?.topic ?? qid;
      if (topic === "scope") {
        const add = this.all().filter((n) => a.includes(n) && !d.services.includes(n) && /include|add|also|plus/.test(a));
        const only = /only/.test(a) ? this.all().filter((n) => a.includes(n)) : [];
        if (only.length) d.services = only;
        d.services.push(...add);
        why.push(add.length ? `Added ${add.join(", ")}: now ${this.chain(d.services)}.` : only.length ? `Narrowed scope to ${only.join(", ")}.` : `Scope confirmed: ${this.chain(d.services)}.`);
      } else if (topic === "signals") {
        const sig = ["latency", "errors", "resources", "pool", "availability", "deploys", "logs", "cost", "capacity"].filter((s) => a.includes(s) && !d.signals.includes(s));
        d.signals.push(...sig);
        why.push(sig.length ? `Also watching ${sig.join(", ")}.` : "Signals confirmed.");
      } else if (topic === "slo") {
        const k = /tight|1\.5/.test(a) ? 1.5 : /loose|3x/.test(a) ? 3 : Number(a.match(/(\d+(?:\.\d+)?)\s*x/)?.[1] ?? 2);
        const errLimit = /tight/.test(a) ? 0.5 : /loose/.test(a) ? 2 : 1;
        d.thresholds = d.services.map((n) => this.svc(n)).filter(Boolean).flatMap((s) => [
          { svc: s!.name, metric: "p95", op: ">", value: Math.max(10, Math.round(s!.latency_p95_ms * k)), unit: " ms", basis: `${k}x observed ${ms(s!.latency_p95_ms)}` },
          { svc: s!.name, metric: "error rate", op: ">", value: errLimit, unit: "%", basis: `baseline ${pct(s!.error_rate)}` },
        ]);
        why.push(`Set ${d.thresholds.length} thresholds at ${k}x the observed p95 and ${errLimit}% errors, sustained for 2 minutes.`);
      } else if (topic === "hours") {
        d.critical_hours = raw;
        why.push(`Critical hours: ${raw}. Inside them I'll escalate after 5 minutes instead of 10.`);
      } else if (topic === "autonomy") {
        const db = d.services.includes("dbproxy") ? ["any dbproxy action"] : [];
        if (/only propose|approve everything/.test(a)) { d.autonomy = "propose"; d.auto_heal = []; d.critical = ["every action", ...db]; }
        else if (/restart only/.test(a)) { d.autonomy = "auto-low-risk"; d.auto_heal = ["restart"]; d.critical = ["scale", "rollback", "isolate", ...db]; }
        else { d.autonomy = "auto-low-risk"; d.auto_heal = ["restart", "scale", "rollback", "clear cache"]; d.critical = ["isolate", "high-risk actions", ...db]; }
        if (!/restart|scale|rollback|propose/.test(a)) d.instructions += `\nAutonomy note: ${raw}`;
        why.push(d.auto_heal.length ? `I'll auto-heal (${d.auto_heal.join(", ")}) and verify each fix; I'll ask first for ${d.critical.join(", ")}.` : "I'll propose every action and wait for your approval.");
      } else if (topic === "escalation") {
        d.escalation = raw;
        why.push(`Escalation: ${raw}.`);
      } else if (topic === "runbooks") {
        d.runbooks = raw.split(/ · |;|\n/).map((x) => x.trim()).filter(Boolean);
        why.push(`Noted ${d.runbooks.length} runbook rule${d.runbooks.length > 1 ? "s" : ""}.`);
      } else if (topic === "schedule") {
        d.schedule = /daily/.test(a) ? [{ job: "digest", every_s: 86400 }] : /1m only/.test(a) || (/every 1m/.test(a) && !/30s|forecast/.test(a)) ? [{ job: "health", every_s: 60 }] : [{ job: "health", every_s: 30 }, { job: "predictive", every_s: 60 }];
        if (d.signals.includes("cost")) d.schedule.push({ job: "cost", every_s: 3600 });
        why.push(`Schedule: ${d.schedule.map((j) => `${j.job} every ${j.every_s >= 3600 ? `${j.every_s / 3600}h` : j.every_s >= 60 ? `${j.every_s / 60}m` : `${j.every_s}s`}`).join(", ")}.`);
      } else if (topic === "name") {
        d.name = raw;
      } else {
        d.instructions += `\n${raw}`;
      }
    }
    this.next();
    if (!this.s.done) this.say(why.length ? "Got it. Updated the draft." : "Noted.", why);
    else this.s.turns.splice(this.s.turns.length - 1, 0, { role: "arcmate", text: "Got it. Updated the draft.", reasoning: why, ts: Date.now() / 1000 });
    return this.snapshot();
  }

  /** Free text that isn't an answer to a specific question: route it to the first open question. */
  say_free(text: string): OnboardSession {
    const q = this.s.questions[0];
    return this.answer(q ? { [q.id]: text } : { note: text });
  }

  snapshot(): OnboardSession {
    return JSON.parse(JSON.stringify(this.s));
  }
}
