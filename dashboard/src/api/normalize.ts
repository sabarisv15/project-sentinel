// Defensive normalisation of API payloads: the backend stores JSON columns
// (services_json, rca_json, params_json, ...) and may evolve, so the UI
// accepts several reasonable shapes and never crashes on missing fields.
import type {
  Cause,
  Action, AskResponse, Evidence, Health, Incident, IncidentDetail, KBEntry, Mode,
  Overview, Point, RCA, Risk, Service, Severity, TimelineEntry, Topology, Verification,
} from "./types";

type Any = Record<string, any>;

export function parseJSON<T = any>(v: unknown, fallback: T): T {
  if (v == null) return fallback;
  if (typeof v === "string") {
    try { return JSON.parse(v) as T; } catch { return fallback; }
  }
  return v as T;
}

/** Accepts epoch seconds, epoch ms, or ISO strings; returns epoch seconds. */
export function toTs(v: unknown): number {
  if (v == null || v === "") return 0;
  if (typeof v === "number") return v > 1e12 ? v / 1000 : v;
  const n = Number(v);
  if (!Number.isNaN(n)) return n > 1e12 ? n / 1000 : n;
  const d = Date.parse(String(v));
  return Number.isNaN(d) ? 0 : d / 1000;
}

const num = (v: unknown, d = 0) => {
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : d;
};
const str = (v: unknown, d = "") => (v == null ? d : String(v));

export function normHealth(v: unknown): Health {
  const s = str(v).toLowerCase();
  if (["ok", "up", "healthy", "green"].includes(s)) return "ok";
  if (["degraded", "warn", "warning", "yellow", "slow"].includes(s)) return "degraded";
  if (["down", "critical", "red", "dead", "error", "isolated"].includes(s)) return "down";
  return "unknown";
}

export function normSeverity(v: unknown): Severity {
  const s = str(v).toLowerCase();
  if (["critical", "sev1", "sev-1", "p1", "1", "crit"].includes(s)) return "critical";
  if (["high", "sev2", "sev-2", "p2", "2", "major"].includes(s)) return "high";
  if (["medium", "sev3", "sev-3", "p3", "3", "moderate", "warning"].includes(s)) return "medium";
  return "low";
}

export function normRisk(v: unknown): Risk {
  const s = str(v).toLowerCase();
  if (s === "critical" || s === "crit") return "critical";
  if (s === "high") return "high";
  if (s === "medium" || s === "med") return "medium";
  return "low";
}

export function normMode(v: unknown): Mode {
  const s = str(v).toLowerCase();
  return s === "observe" || s === "autonomous" ? s : "assist";
}

export function normService(s: Any): Service {
  let err = num(s.error_rate ?? s.errors);
  if (err > 1) err = err / 100; // tolerate percent
  return {
    name: str(s.name ?? s.svc ?? s.id, "?"),
    status: normHealth(s.status),
    latency_p95_ms: num(s.latency_p95_ms ?? s.p95_ms ?? s.latency_p95),
    error_rate: err,
    cpu: num(s.cpu ?? s.cpu_percent),
    rss_mb: num(s.rss_mb ?? (s.rss_bytes != null ? num(s.rss_bytes) / 1048576 : 0)),
    version: str(s.version, "—"),
    replicas: num(s.replicas, 1),
    deps: Array.isArray(s.deps) ? s.deps.map(String) : [],
  };
}

export function normOverview(o: Any): Overview {
  return {
    services: (Array.isArray(o?.services) ? o.services : []).map(normService),
    active_incidents: num(o?.active_incidents),
    mttr_s: o?.mttr_s == null ? null : num(o.mttr_s),
    mode: normMode(o?.mode),
    killswitch: Boolean(o?.killswitch ?? o?.kill_switch ?? o?.halted ?? false),
    llm: o?.llm ? { enabled: Boolean(o.llm.enabled), model: str(o.llm.model), stats: o.llm.stats } : null,
    predictions: (Array.isArray(o?.predictions) ? o.predictions : []).map((p: Any) => ({
      svc: str(p.svc), metric: str(p.metric), value: num(p.value), limit: num(p.limit), eta_s: num(p.eta_s),
    })),
    cost_hints: (Array.isArray(o?.cost_hints) ? o.cost_hints : []).map((c: Any) => ({
      svc: str(c.svc), replicas: num(c.replicas, 1), suggestion: str(c.suggestion), est_savings_pct: num(c.est_savings_pct),
    })),
  };
}

export function normTopology(t: Any): Topology {
  return {
    nodes: (t?.nodes ?? []).map((n: Any) => ({ id: str(n.id ?? n.name), status: normHealth(n.status) })),
    edges: (t?.edges ?? []).map((e: Any) => ({ from: str(e.from ?? e.source), to: str(e.to ?? e.target) })),
  };
}

export function normPoints(p: unknown): Point[] {
  const arr = Array.isArray(p) ? p : Array.isArray((p as Any)?.points) ? (p as Any).points : [];
  return arr
    .map((x: Any) => (Array.isArray(x) ? { ts: toTs(x[0]), value: num(x[1]) } : { ts: toTs(x.ts), value: num(x.value) }))
    .filter((x: Point) => x.ts > 0)
    .sort((a: Point, b: Point) => a.ts - b.ts);
}

export function normEvidence(e: unknown): Evidence {
  if (typeof e === "string") {
    return { kind: /log|"msg"|level/i.test(e) ? "log" : "other", text: e };
  }
  const x = (e ?? {}) as Any;
  const kindRaw = str(x.kind ?? x.type, "other").toLowerCase();
  const kind = (["metric", "log", "event"].includes(kindRaw) ? kindRaw : "other") as Evidence["kind"];
  const name = x.name ?? x.metric;
  const value = x.value;
  const text =
    str(x.text ?? x.msg ?? x.line ?? x.detail ?? x.description) ||
    [x.svc, name, value != null ? `= ${value}` : ""].filter(Boolean).join(" ");
  return { kind, svc: x.svc ?? x.service, name, value, text, ts: x.ts != null ? toTs(x.ts) : undefined };
}

export function normRCA(r: unknown): RCA | null {
  const x = parseJSON<Any | null>(r, null);
  if (!x || typeof x !== "object") return null;
  let conf = num(x.confidence, 0);
  if (conf > 1) conf = conf / 100;
  const alerts = x.correlated_alerts ?? x.alerts ?? x.anomalies ?? [];
  const recs = x.recommended_actions ?? x.recommendations ?? x.actions ?? [];
  const causes: Cause[] = (Array.isArray(x.causes) ? x.causes : [])
    .filter((c: Any) => c && typeof c === "object")
    .map((c: Any) => {
      let cc = num(c.confidence, 0);
      if (cc > 1) cc = cc / 100;
      return {
        svc: str(c.svc ?? c.service),
        fault: str(c.fault ?? c.fault_type),
        confidence: cc,
        why: str(c.why ?? c.reason ?? c.explanation),
        evidence: (Array.isArray(c.evidence) ? c.evidence : []).map(normEvidence),
        primary: !!c.primary,
      };
    })
    .sort((a: Cause, b: Cause) => Number(b.primary) - Number(a.primary) || b.confidence - a.confidence);
  return {
    causes,
    root_cause: str(x.root_cause ?? x.cause ?? x.summary, "Unknown"),
    explanation: str(x.explanation ?? x.reasoning ?? x.narrative ?? x.summary ?? ""),
    confidence: conf,
    root_service: x.root_service ?? x.root_cause_service ?? x.root_svc ?? x.svc,
    fault_type: x.fault_type ?? x.fault ?? x.category,
    evidence: (Array.isArray(x.evidence) ? x.evidence : []).map(normEvidence),
    correlated_alerts: (Array.isArray(alerts) ? alerts : []).map((a: Any) =>
      typeof a === "string"
        ? { svc: "", metric: "", text: a }
        : {
            svc: str(a.svc ?? a.service),
            metric: str(a.metric ?? a.name),
            value: a.value,
            ts: a.ts != null ? toTs(a.ts) : undefined,
            text: str(a.text ?? a.detail ?? a.msg ?? `${a.svc ?? ""} ${a.metric ?? a.name ?? ""}`.trim()),
          },
    ),
    recommended_actions: (Array.isArray(recs) ? recs : []).map((a: Any) =>
      typeof a === "string" ? { kind: a } : { kind: str(a.kind ?? a.action ?? a.name), svc: a.svc, risk: a.risk ? normRisk(a.risk) : undefined, reason: a.reason ?? a.why },
    ),
    source: x.source ?? x.engine,
  };
}

export function normIncident(i: Any): Incident {
  const services = parseJSON<unknown>(i.services ?? i.services_json, []);
  return {
    id: str(i.id),
    opened_ts: toTs(i.opened_ts ?? i.opened ?? i.ts),
    closed_ts: i.closed_ts ? toTs(i.closed_ts) : null,
    status: str(i.status, "open").toLowerCase(),
    severity: normSeverity(i.severity),
    title: str(i.title, "Untitled incident"),
    services: Array.isArray(services) ? services.map(String) : [],
    priority_score: num(i.priority_score ?? i.priority),
    rca: normRCA(i.rca ?? i.rca_json),
    phase: i.phase ? str(i.phase).toLowerCase() : undefined,
    ...incidentOwners(i),
  };
}

export function normAction(a: Any): Action {
  return {
    id: str(a.id),
    incident_id: str(a.incident_id),
    ts: toTs(a.ts),
    kind: str(a.kind, "action"),
    svc: str(a.svc),
    params: parseJSON(a.params ?? a.params_json, {}) ?? {},
    status: str(a.status, "proposed").toLowerCase(),
    approved_by: a.approved_by ?? null,
    result: parseJSON(a.result ?? a.result_json, null),
    risk: normRisk(a.risk),
    approval_required: a.approval_required == null ? undefined : Boolean(a.approval_required),
    approval_reason: a.approval_reason ?? null,
  };
}

export function normTimeline(t: Any): TimelineEntry {
  return {
    ts: toTs(t.ts),
    actor: str(t.actor, "sentinel"),
    kind: str(t.kind, "note"),
    text: str(t.text ?? t.msg),
    evidence: parseJSON(t.evidence ?? t.evidence_json, undefined),
  };
}

function deriveVerification(raw: Any, timeline: TimelineEntry[], status: string): Verification | null {
  const v = parseJSON<Any | null>(raw.verification ?? raw.verify, null);
  if (v && typeof v === "object") {
    const s = str(v.status ?? (v.ok === true ? "success" : v.ok === false ? "failed" : "pending")).toLowerCase();
    return {
      status: s.startsWith("succ") || s === "ok" || s === "passed" ? "success" : s.startsWith("fail") ? "failed" : "pending",
      detail: str(v.detail ?? v.text ?? v.summary),
      ts: v.ts ? toTs(v.ts) : undefined,
    };
  }
  const entry = [...timeline].reverse().find((t) => /verif/i.test(t.kind) || /verif/i.test(t.actor));
  if (entry) {
    const failed = /fail|not recovered|alternative/i.test(entry.text) || /fail/i.test(entry.kind);
    const ok = /success|recovered|healthy|pass/i.test(entry.text) || /success|pass/i.test(entry.kind);
    return { status: failed ? "failed" : ok ? "success" : "pending", detail: entry.text, ts: entry.ts };
  }
  if (status === "resolved" || status === "closed") return { status: "success", detail: "Incident resolved." };
  return null;
}

export function normIncidentDetail(raw: Any): IncidentDetail {
  const base = normIncident(raw.incident ? { ...raw.incident, ...raw } : raw);
  const timeline = (Array.isArray(raw.timeline) ? raw.timeline : []).map(normTimeline).sort((a: TimelineEntry, b: TimelineEntry) => a.ts - b.ts);
  return {
    ...base,
    actions: (Array.isArray(raw.actions) ? raw.actions : []).map(normAction),
    timeline,
    verification: deriveVerification(raw, timeline, base.status),
  };
}

export function normKB(k: Any): KBEntry {
  return {
    id: str(k.id),
    signature: str(k.signature),
    title: str(k.title),
    root_cause: str(k.root_cause),
    resolution: str(k.resolution),
    outcome: str(k.outcome),
    ts: toTs(k.ts),
  };
}

export function normAsk(r: Any): AskResponse {
  const ev = Array.isArray(r?.evidence) ? r.evidence : r?.evidence ? [r.evidence] : [];
  return {
    answer: str(r?.answer ?? r?.text, "No answer."),
    evidence: ev.map((e: unknown) => (typeof e === "string" ? e : normEvidence(e).text || JSON.stringify(e))),
  };
}

export const isActive = (status: string) => !["resolved", "closed"].includes(status);
export const needsApproval = (a: Action) => ["pending_approval", "proposed", "awaiting_approval", "pending"].includes(a.status);

export interface TeammateRef { id: string; name: string; color?: string; letters?: string }
const ref = (x: unknown): TeammateRef | null => {
  if (x == null || x === "") return null;
  if (typeof x !== "object") return { id: String(x), name: String(x) };
  const o = x as Any;
  const id = str(o.id ?? o.teammate_id ?? o.name);
  if (!id) return null;
  return { id, name: str(o.name, id), color: o.color, letters: typeof o.avatar === "string" ? o.avatar : undefined };
};
/** Incident ownership fields, in whatever shape the backend sends (incident fields or /assignment). */
export function incidentOwners(i: Any): { owner: TeammateRef | null; consulted: TeammateRef[] } {
  if (i.assignment && typeof i.assignment === "object" && !i.owner_teammate && !i.owner) i = { ...i.assignment, ...i, assignment: undefined };
  const owner = ref(i.owner_teammate ?? i.owner ?? i.owner_id ?? i.teammate_id ?? null);
  const c = i.consulted_teammates ?? i.consulted ?? i.consults ?? [];
  const consulted = (Array.isArray(c) ? c : []).map(ref).filter((x): x is TeammateRef => !!x && x.id !== owner?.id);
  return { owner, consulted };
}
