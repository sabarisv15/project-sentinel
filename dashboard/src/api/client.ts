// Data layer: talks to the real Sentinel API when reachable, otherwise falls
// back to the in-browser MockBackend. Components never know the difference.
import { MockBackend } from "./mock";
import {
  incidentOwners, normAction, normAsk, normIncident, normIncidentDetail, normKB, normMode, normOverview, normPoints, normTopology,
} from "./normalize";
import {
  normActivity, normInsight, normTeammate, normTeammateDetail, summarize,
  type ChatReply, type FleetSummary, type Insight, type Teammate, type TeammateActivity, type TeammateDetail, type TeammateDraft,
} from "./teammates";
import { LocalOnboarding, normSession, type OnboardSession } from "./onboard";
import type {
  Action, AskResponse, Fault, Incident, IncidentDetail, KBEntry, Mode, Overview, Point, SentinelEvent, Topology,
} from "./types";

export type Source = "live" | "mock" | "connecting";

const params = new URLSearchParams(typeof location !== "undefined" ? location.search : "");
const FORCE_MOCK = params.get("mock") === "1";
const BASE = (import.meta as any).env?.VITE_API_BASE ?? "";

let mock: MockBackend | null = null;
const getMock = () => (mock ??= new MockBackend());

let source: Source = FORCE_MOCK ? "mock" : "connecting";
const sourceListeners = new Set<(s: Source) => void>();
function setSource(s: Source) {
  if (s === source) return;
  source = s;
  sourceListeners.forEach((l) => l(s));
}
export const getSource = () => source;
export function onSource(fn: (s: Source) => void) {
  sourceListeners.add(fn);
  return () => { sourceListeners.delete(fn); };
}

const TOKEN_KEY = "sentinel.token";
export const getToken = () => (typeof localStorage !== "undefined" ? localStorage.getItem(TOKEN_KEY) ?? "" : "");
export const setToken = (t: string) => { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); };

/** Admin token prompt hook; replaced by the UI if it wants a nicer dialog. */
export let promptToken: () => string | null = () =>
  typeof window !== "undefined"
    ? window.prompt("This action needs the Sentinel admin token (SENTINEL_ADMIN_TOKEN). Enter token:", getToken())
    : null;

async function http<T>(path: string, init?: RequestInit, timeoutMs = 4000, retried = false): Promise<T> {
  try {
    return await httpOnce<T>(path, init, timeoutMs);
  } catch (e) {
    if (e instanceof ApiError && e.status === 401 && !retried && init?.method === "POST") {
      const t = promptToken();
      if (t != null && t.trim()) {
        setToken(t.trim());
        return http<T>(path, init, timeoutMs, true);
      }
    }
    throw e;
  }
}

async function httpOnce<T>(path: string, init?: RequestInit, timeoutMs = 4000): Promise<T> {
  const ctl = new AbortController();
  const to = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(BASE + path, {
      ...init,
      signal: ctl.signal,
      headers: {
        "Content-Type": "application/json",
        ...(getToken() ? { "X-Sentinel-Token": getToken() } : {}),
        ...(init?.headers ?? {}),
      },
    });
    if (!r.ok) {
      const body = await r.text().catch(() => "");
      let msg = body || r.statusText;
      try { const j = JSON.parse(body); msg = typeof j.detail === "string" ? j.detail : j.detail ? JSON.stringify(j.detail) : msg; } catch { /* text */ }
      throw new ApiError(r.status, msg);
    }
    const ct = r.headers.get("content-type") ?? "";
    // A static host (vite preview, CDN) answers /api/* with index.html: treat as "API absent".
    if (ct.includes("text/html")) throw new TypeError("API not available (got HTML)");
    return (ct.includes("json") ? r.json() : r.text()) as Promise<T>;
  } finally {
    clearTimeout(to);
  }
}

export class ApiError extends Error {
  constructor(public status: number, msg: string) { super(msg); }
}

let lastProbe = 0;
/** Run against live API, falling back to mock on network failure (not on 4xx). */
async function run<T>(live: () => Promise<T>, fallback: (m: MockBackend) => T | Promise<T>): Promise<T> {
  if (FORCE_MOCK) return fallback(getMock());
  if (source === "mock" && Date.now() - lastProbe < 10000) return fallback(getMock());
  try {
    lastProbe = Date.now();
    const v = await live();
    setSource("live");
    return v;
  } catch (e) {
    if (e instanceof ApiError && e.status < 500 && e.status !== 404) throw e;
    if (e instanceof ApiError && e.status === 404 && source === "live") throw e;
    setSource("mock");
    return fallback(getMock());
  }
}

const post = (path: string, body: unknown, timeoutMs = 4000) => http<any>(path, { method: "POST", body: JSON.stringify(body ?? {}) }, timeoutMs);
const tpath = (id: string) => `/api/teammates/${encodeURIComponent(id)}`;

// Onboarding sessions served by the builtin engine (when /api/teammates/onboard is unavailable).
const localOnboard = new Map<string, LocalOnboarding>();
const onboardPrev = new Map<string, OnboardSession>();
async function onboardLocal(goal: string): Promise<OnboardSession> {
  const [ov, topo] = await Promise.all([api.overview(), api.topology()]);
  const o = new LocalOnboarding(ov, topo, goal);
  localOnboard.set(o.s.sid, o);
  return o.snapshot();
}
const unavailable = (e: unknown) => !(e instanceof ApiError) || e.status === 404 || e.status === 405 || e.status >= 500;

export const api = {
  overview: (): Promise<Overview> => run(async () => normOverview(await http("/api/overview")), (m) => m.overview()),
  topology: (): Promise<Topology> => run(async () => normTopology(await http("/api/topology")), (m) => m.topology()),
  metrics: (svc: string, name: string, since?: number): Promise<Point[]> =>
    run(
      async () => normPoints(await http(`/api/metrics?svc=${encodeURIComponent(svc)}&name=${encodeURIComponent(name)}${since ? `&since=${since}` : ""}`)),
      (m) => m.metrics(svc, name, since),
    ),
  incidents: (status?: string): Promise<Incident[]> =>
    run(async () => {
      const r: any = await http(`/api/incidents${status ? `?status=${status}` : ""}`);
      return (Array.isArray(r) ? r : r?.incidents ?? []).map(normIncident);
    }, (m) => m.listIncidents(status)),
  incident: (id: string): Promise<IncidentDetail | null> =>
    run(async () => normIncidentDetail(await http(`/api/incidents/${encodeURIComponent(id)}`)), (m) => m.incident(id)),
  approve: (actionId: string, by: string) =>
    run(() => post(`/api/actions/${encodeURIComponent(actionId)}/approve`, { by }), (m) => m.approve(actionId, by)),
  reject: (actionId: string, by: string, reason: string) =>
    run(() => post(`/api/actions/${encodeURIComponent(actionId)}/reject`, { by, reason }), (m) => m.reject(actionId, by, reason)),
  chaos: (svc: string, fault: Fault, duration_s: number) =>
    run(() => post("/api/chaos", { svc, fault, duration_s }), (m) => m.chaos(svc, fault, duration_s)),
  authRequired: (): Promise<boolean> =>
    run(async () => Boolean((await http<any>("/api/mode"))?.auth_required), () => false),
  getMode: (): Promise<Mode> => run(async () => normMode((await http<any>("/api/mode"))?.mode), (m) => m.mode),
  setMode: (mode: Mode) => run(() => post("/api/mode", { mode }), (m) => m.setMode(mode)),
  killswitch: (engaged?: boolean) =>
    run(() => post("/api/killswitch", engaged == null ? {} : { engaged, enabled: engaged }), (m) => m.toggleKill()),
  pendingActions: (): Promise<Action[]> =>
    run(async () => {
      const r: any = await http("/api/actions?status=pending_approval");
      return (Array.isArray(r) ? r : r?.actions ?? []).map(normAction);
    }, (m) => m.pendingActions()),
  kb: (): Promise<KBEntry[]> =>
    run(async () => {
      const r: any = await http("/api/kb");
      return (Array.isArray(r) ? r : r?.entries ?? r?.kb ?? []).map(normKB);
    }, (m) => m.listKB()),
  report: (id: string): Promise<string> =>
    run(async () => {
      const r: any = await http(`/api/report/${encodeURIComponent(id)}`);
      return typeof r === "string" ? r : r?.markdown ?? r?.report ?? JSON.stringify(r, null, 2);
    }, (m) => m.report(id)),
  // ---------- ArcMate fleet ----------
  teammates: (): Promise<{ teammates: Teammate[]; summary: FleetSummary }> =>
    run(async () => {
      const r: any = await http("/api/teammates");
      const list = (Array.isArray(r) ? r : r?.teammates ?? []).map(normTeammate);
      const sum = r?.summary ?? (await http<any>("/api/fleet/summary").catch(() => null));
      return { teammates: list, summary: summarize(list, sum) };
    }, (m) => ({ teammates: m.listTeammates(), summary: m.fleetSummary() })),
  teammate: (id: string, activity = 40): Promise<TeammateDetail | null> =>
    run(async () => normTeammateDetail(await http(`${tpath(id)}?activity=${activity}`)), (m) => m.getTeammate(id)),
  createTeammate: (d: TeammateDraft): Promise<Teammate> =>
    run(async () => normTeammate(await post("/api/teammates", d)), (m) => m.createTeammate(d)),
  patchTeammate: (id: string, d: Partial<TeammateDraft>): Promise<Teammate> =>
    run(async () => normTeammate(await http(tpath(id), { method: "PATCH", body: JSON.stringify(d) })), (m) => m.updateTeammate(id, d)!),
  deleteTeammate: (id: string) =>
    run(() => http<any>(tpath(id), { method: "DELETE" }), (m) => m.deleteTeammate(id)),
  pauseTeammate: (id: string, paused: boolean): Promise<Teammate> =>
    run(async () => normTeammate(await post(`${tpath(id)}/${paused ? "pause" : "resume"}`, {})), (m) => m.setPaused(id, paused)!),
  messageTeammate: (id: string, text: string): Promise<ChatReply> =>
    run(async () => {
      const r: any = await post(`${tpath(id)}/message`, { text }, 65000);
      return { reply: String(r?.reply ?? r?.answer ?? ""), evidence: (r?.evidence ?? []).map((e: any) => (typeof e === "string" ? e : e?.text ?? JSON.stringify(e))), source: String(r?.source ?? "arcmate"), ts: Number(r?.ts ?? Date.now() / 1000) };
    }, (m) => m.sendMessage(id, text)),
  teammateActivity: (id: string, limit = 50): Promise<TeammateActivity[]> =>
    run(async () => {
      const r: any = await http(`${tpath(id)}/activity?limit=${limit}`);
      return (Array.isArray(r) ? r : r?.activity ?? []).map(normActivity).sort((a: TeammateActivity, b: TeammateActivity) => b.ts - a.ts);
    }, (m) => m.teammateActivity(id)),
  insights: (teammate?: string): Promise<Insight[]> =>
    run(async () => {
      const r: any = await http(`/api/insights?limit=50${teammate ? `&teammate=${encodeURIComponent(teammate)}` : ""}`);
      return (Array.isArray(r) ? r : r?.insights ?? []).map(normInsight);
    }, () => []),
  assignment: (iid: string): Promise<{ owner: Incident["owner"]; consulted: Incident["consulted"] } | null> =>
    run(async () => {
      try { return incidentOwners(await http(`/api/incidents/${encodeURIComponent(iid)}/assignment`)); }
      catch (e) { if (e instanceof ApiError && e.status === 404) return null; throw e; }
    }, (m) => m.assignment(iid)),
  // ---------- conversational onboarding ----------
  onboardStart: async (goal: string): Promise<OnboardSession> => {
    if (FORCE_MOCK) return onboardLocal(goal);
    try {
      const s = normSession(await post("/api/teammates/onboard", { goal, text: goal }, 65000));
      if (!s.turns.some((t) => t.role === "user")) s.turns.unshift({ role: "user", text: goal, reasoning: [], ts: Date.now() / 1000 });
      onboardPrev.set(s.sid, s);
      return s;
    } catch (e) {
      if (unavailable(e)) return onboardLocal(goal);
      throw e;
    }
  },
  onboardAnswer: async (sid: string, answers: Record<string, string>, text?: string): Promise<OnboardSession> => {
    const local = localOnboard.get(sid);
    if (local) return text && !Object.keys(answers).length ? local.say_free(text) : local.answer(answers);
    const prev = onboardPrev.get(sid);
    const said = text ?? Object.values(answers).join(" · ");
    const base = prev ? { ...prev, turns: [...prev.turns, { role: "user" as const, text: said, reasoning: [], ts: Date.now() / 1000 }] } : undefined;
    let r: any = null;
    for (const [question_id, answer] of Object.entries(answers)) {
      r = await post(`/api/teammates/onboard/${encodeURIComponent(sid)}/answer`, { question_id, answer }, 65000);
    }
    const s = normSession(r ?? {}, base);
    onboardPrev.set(sid, s);
    return s;
  },
  onboardConfirm: async (sid: string, d: TeammateDraft): Promise<Teammate> => {
    if (!localOnboard.has(sid)) {
      try {
        const r: any = await post(`/api/teammates/onboard/${encodeURIComponent(sid)}/confirm`, {});
        return normTeammate(r?.teammate ?? r);
      } catch (e) {
        if (!unavailable(e)) throw e;
      }
    }
    localOnboard.delete(sid);
    return api.createTeammate(d);
  },
  ask: (question: string): Promise<AskResponse> =>
    run(async () => normAsk(await http("/api/ask", { method: "POST", body: JSON.stringify({ question }) }, 45000)), (m) => m.ask(question)),
};

/** Subscribe to live events (SSE) or mock events. Returns an unsubscribe fn. */
export function subscribeEvents(fn: (e: SentinelEvent) => void): () => void {
  let es: EventSource | null = null;
  let unsubMock: (() => void) | null = null;
  let closed = false;
  let retry: ReturnType<typeof setTimeout> | null = null;

  const useMock = () => {
    if (!unsubMock) unsubMock = getMock().subscribe(fn);
  };
  const connect = () => {
    if (closed) return;
    if (FORCE_MOCK || typeof EventSource === "undefined") return useMock();
    es = new EventSource(BASE + "/api/events");
    const handle = (type?: string) => (msg: MessageEvent) => {
      try {
        const parsed = JSON.parse(msg.data);
        const ev: SentinelEvent = parsed && parsed.type && "data" in parsed ? parsed : { type: type ?? parsed?.type ?? "message", data: parsed };
        fn(ev);
      } catch { /* ignore keepalives */ }
    };
    es.onmessage = handle();
    for (const t of ["anomaly", "incident", "action", "timeline", "metric", "teammate", "insight", "activity"]) es.addEventListener(t, handle(t) as EventListener);
    es.onopen = () => { if (unsubMock) { unsubMock(); unsubMock = null; } };
    es.onerror = () => {
      es?.close();
      es = null;
      if (source !== "live") useMock();
      retry = setTimeout(connect, 8000);
    };
  };
  connect();
  return () => {
    closed = true;
    es?.close();
    unsubMock?.();
    if (retry) clearTimeout(retry);
  };
}
