// In-browser simulation of the Sentinel backend. Used automatically when the
// API is unreachable (or with ?mock=1) so the dashboard is always demoable.
import type {
  Action, AskResponse, Fault, Health, Incident, IncidentDetail, KBEntry, Mode, Overview,
  Point, RCA, Risk, SentinelEvent, Service, Severity, TimelineEntry, Topology,
} from "./types";

const TOPO: Record<string, string[]> = {
  gateway: ["orders"],
  orders: ["payments", "inventory"],
  payments: ["dbproxy"],
  inventory: [],
  dbproxy: [],
};
const SVCS = Object.keys(TOPO);
const BASE: Record<string, { lat: number; err: number; cpu: number; rss: number; ver: string; prev: string }> = {
  gateway: { lat: 42, err: 0.002, cpu: 14, rss: 88, ver: "2.3.0", prev: "2.2.9" },
  orders: { lat: 68, err: 0.003, cpu: 21, rss: 132, ver: "1.9.4", prev: "1.9.3" },
  payments: { lat: 95, err: 0.002, cpu: 18, rss: 118, ver: "1.4.2", prev: "1.4.1" },
  inventory: { lat: 31, err: 0.001, cpu: 9, rss: 74, ver: "3.0.1", prev: "3.0.0" },
  dbproxy: { lat: 12, err: 0.0005, cpu: 11, rss: 96, ver: "0.8.5", prev: "0.8.4" },
};

const RUNBOOK: Record<Fault, { kind: string; risk: Risk; cause: string; title: string; sev: Severity }> = {
  crash: { kind: "restart", risk: "low", cause: "Process crashed (exit code 137) and stopped serving traffic", title: "service down", sev: "critical" },
  cpu_spike: { kind: "scale", risk: "medium", cause: "CPU saturation from a hot loop in request handling", title: "CPU saturation", sev: "high" },
  memory_leak: { kind: "restart", risk: "low", cause: "Unbounded cache growth causing RSS to climb linearly (memory leak)", title: "memory leak", sev: "high" },
  latency: { kind: "scale", risk: "medium", cause: "Request queueing: p95 latency far above baseline under steady load", title: "latency regression", sev: "medium" },
  error_burst: { kind: "restart", risk: "low", cause: "Burst of HTTP 5xx from a poisoned worker state", title: "5xx error burst", sev: "high" },
  bad_deploy: { kind: "rollback", risk: "medium", cause: "Regression introduced by the latest deploy: errors began right after version bump", title: "bad deploy", sev: "critical" },
  db_pool_exhaustion: { kind: "restart", risk: "high", cause: "Database connection pool exhausted (pool_in_use = pool_size); callers time out", title: "DB pool exhaustion", sev: "critical" },
  dependency_timeout: { kind: "isolate", risk: "high", cause: "Downstream dependency timing out; requests pile up upstream", title: "dependency timeout", sev: "high" },
};

interface Hist { [key: string]: Point[] }
interface ActiveFault { svc: string; fault: Fault; start: number; until: number; incidentId?: string }

const now = () => Date.now() / 1000;
const rnd = (a: number) => (Math.random() - 0.5) * 2 * a;
const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, v));
let seq = 100;
const id = (p: string) => `${p}-${++seq}`;

export class MockBackend {
  mode: Mode = "assist";
  killswitch = false;
  versions: Record<string, string> = Object.fromEntries(SVCS.map((s) => [s, BASE[s].ver]));
  replicas: Record<string, number> = Object.fromEntries(SVCS.map((s) => [s, 1]));
  isolated = new Set<string>();
  faults: ActiveFault[] = [];
  hist: Hist = {};
  incidents: IncidentDetail[] = [];
  kb: KBEntry[] = [];
  mttrSamples: number[] = [312, 188, 241];
  private listeners = new Set<(e: SentinelEvent) => void>();
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(opts: { seed?: boolean; autostart?: boolean } = {}) {
    const t0 = now() - 15 * 60;
    for (let t = t0; t <= now(); t += 5) this.sample(t, false);
    this.seedKB();
    if (opts.seed !== false) this.seed();
    if (opts.autostart !== false) this.timer = setInterval(() => this.tick(), 2000);
  }

  stop() { if (this.timer) clearInterval(this.timer); }

  subscribe(fn: (e: SentinelEvent) => void) {
    this.listeners.add(fn);
    return () => { this.listeners.delete(fn); };
  }
  private emit(type: string, data: unknown) { this.listeners.forEach((l) => l({ type, data })); }

  // ---------- simulation ----------
  private faultFor(svc: string, t: number) { return this.faults.find((f) => f.svc === svc && t >= f.start && t <= f.until); }

  private values(svc: string, t: number) {
    const b = BASE[svc];
    const diurnal = 1 + 0.12 * Math.sin(t / 180);
    let lat = b.lat * diurnal + rnd(b.lat * 0.08);
    let err = b.err + Math.abs(rnd(b.err));
    let cpu = b.cpu * diurnal + rnd(2);
    let rss = b.rss + rnd(2);
    let up = true;
    const f = this.faultFor(svc, t);
    if (f) {
      const age = t - f.start;
      switch (f.fault) {
        case "cpu_spike": cpu = 92 + rnd(5); lat *= 2.4; break;
        case "memory_leak": rss = b.rss + age * 3.2; lat *= 1 + age / 300; break;
        case "latency": lat = 900 + rnd(120); break;
        case "error_burst": err = 0.28 + rnd(0.05); break;
        case "crash": up = false; err = 1; lat = 0; cpu = 0; break;
        case "bad_deploy": err = 0.17 + rnd(0.03); lat *= 1.6; break;
        case "db_pool_exhaustion": lat = 2400 + rnd(300); err = 0.12 + rnd(0.03); break;
        case "dependency_timeout": lat = 3000 + rnd(200); err = 0.09 + rnd(0.02); break;
      }
    }
    // propagate to upstream callers (impact path)
    const downFaults = this.downstream(svc).map((d) => this.faultFor(d, t)).filter(Boolean) as ActiveFault[];
    if (downFaults.length && !f) {
      lat *= 1.8; err += 0.04 + rnd(0.01);
    }
    if (this.isolated.has(svc)) { err = 0; lat = 0; }
    const rep = this.replicas[svc] ?? 1;
    if (rep > 1) { cpu /= Math.sqrt(rep); lat /= Math.min(2, Math.sqrt(rep)); }
    return {
      latency_p95_ms: Math.max(0, lat), error_rate: clamp(err, 0, 1), cpu: clamp(cpu, 0, 100),
      rss_mb: Math.max(10, rss), up,
    };
  }

  downstream(svc: string): string[] {
    const out: string[] = [];
    const walk = (s: string) => TOPO[s].forEach((d) => { if (!out.includes(d)) { out.push(d); walk(d); } });
    walk(svc);
    return out;
  }
  upstreamOf(svc: string): string[] {
    // nearest caller first (e.g. payments -> orders -> gateway)
    return SVCS.filter((s) => s !== svc && this.downstream(s).includes(svc))
      .sort((a, b) => this.downstream(a).length - this.downstream(b).length);
  }

  private sample(t: number, live = true) {
    for (const svc of SVCS) {
      const v = this.values(svc, t);
      for (const k of ["latency_p95_ms", "error_rate", "cpu", "rss_mb"] as const) {
        const key = `${svc}:${k}`;
        const arr = (this.hist[key] ??= []);
        arr.push({ ts: t, value: v[k] });
        if (arr.length > 600) arr.shift();
        if (live) this.emit("metric", { svc, name: k, ts: t, value: v[k] });
      }
    }
  }

  private health(svc: string): Health {
    const t = now();
    if (this.isolated.has(svc)) return "down";
    const v = this.values(svc, t);
    if (!v.up || v.error_rate > 0.5) return "down";
    if (v.error_rate > 0.05 || v.latency_p95_ms > BASE[svc].lat * 3 || v.cpu > 85 || v.rss_mb > BASE[svc].rss * 2) return "degraded";
    return "ok";
  }

  tick() {
    const t = now();
    this.sample(t);
    this.faults = this.faults.filter((f) => f.until > t);
    for (const f of this.faults) {
      if (!f.incidentId && t - f.start > 5) this.openIncident(f);
    }
    for (const inc of this.incidents) {
      if (inc.status === "investigating" && !inc.rca && t - inc.opened_ts > 4) this.diagnose(inc);
    }
  }

  // ---------- incident lifecycle ----------
  private tl(inc: IncidentDetail, actor: string, kind: string, text: string, evidence?: unknown, ts = now()) {
    const e: TimelineEntry = { ts, actor, kind, text, evidence };
    inc.timeline.push(e);
    this.emit("timeline", { incident_id: inc.id, ...e });
  }

  private openIncident(f: ActiveFault, ts = now()) {
    const rb = RUNBOOK[f.fault];
    const impacted = [f.svc, ...this.upstreamOf(f.svc)];
    const inc: IncidentDetail = {
      id: id("INC"),
      opened_ts: ts,
      closed_ts: null,
      status: "investigating",
      severity: rb.sev,
      title: `${f.svc}: ${rb.title}`,
      services: impacted,
      priority_score: Math.round((rb.sev === "critical" ? 90 : rb.sev === "high" ? 72 : 50) + impacted.length * 2),
      rca: null,
      actions: [],
      timeline: [],
      verification: null,
    };
    f.incidentId = inc.id;
    (inc as any)._fault = f.fault;
    (inc as any)._svc = f.svc;
    this.incidents.unshift(inc);
    this.tl(inc, "monitor", "anomaly", `Anomalies detected on ${impacted.join(", ")} (robust z > 4 vs EWMA baseline)`, undefined, ts);
    this.tl(inc, "correlator", "incident", `Grouped ${impacted.length + 1} alerts across the dependency path into one incident`, undefined, ts + 0.5);
    this.emit("incident", inc);
    return inc;
  }

  private buildRCA(svc: string, fault: Fault): RCA {
    const rb = RUNBOOK[fault];
    const v = this.values(svc, now());
    const ev: RCA["evidence"] = [];
    const metricLine = (name: string, value: number, unit: string, base: number) =>
      ev.push({ kind: "metric", svc, name, value: +value.toFixed(3), text: `${svc} ${name} = ${value.toFixed(name === "error_rate" ? 3 : 0)}${unit} (baseline ${base.toFixed(name === "error_rate" ? 3 : 0)}${unit})` });
    const b = BASE[svc];
    if (["error_burst", "bad_deploy", "crash", "db_pool_exhaustion", "dependency_timeout"].includes(fault)) metricLine("error_rate", v.error_rate, "", b.err);
    if (["latency", "db_pool_exhaustion", "dependency_timeout", "cpu_spike", "bad_deploy"].includes(fault)) metricLine("latency_p95_ms", v.latency_p95_ms, "ms", b.lat);
    if (fault === "cpu_spike") metricLine("cpu", v.cpu, "%", b.cpu);
    if (fault === "memory_leak") {
      metricLine("rss_mb", v.rss_mb, "MB", b.rss);
      ev.push({ kind: "metric", svc, name: "rss_mb_forecast", text: `Linear trend forecast: RSS reaches 512MB limit in ~${Math.max(3, Math.round((512 - v.rss_mb) / 3.2 / 60))} min` });
    }
    const logs: Record<Fault, string> = {
      crash: `{"svc":"${svc}","level":"ERROR","msg":"worker exited unexpectedly","exit_code":137}`,
      cpu_spike: `{"svc":"${svc}","level":"WARN","msg":"event loop lag 840ms","route":"/checkout"}`,
      memory_leak: `{"svc":"${svc}","level":"WARN","msg":"cache size 184k entries, eviction disabled"}`,
      latency: `{"svc":"${svc}","level":"WARN","msg":"slow request","route":"/api","latency_ms":1012}`,
      error_burst: `{"svc":"${svc}","level":"ERROR","msg":"unhandled exception in handler","route":"/pay"}`,
      bad_deploy: `{"svc":"${svc}","level":"ERROR","msg":"KeyError: 'currency' in serialize_v2","version":"${this.versions[svc]}"}`,
      db_pool_exhaustion: `{"svc":"${svc}","level":"ERROR","msg":"timeout acquiring connection: pool_in_use=20/20"}`,
      dependency_timeout: `{"svc":"${svc}","level":"ERROR","msg":"upstream call timed out after 3000ms"}`,
    };
    ev.push({ kind: "log", svc, text: logs[fault] });
    if (fault === "bad_deploy") ev.push({ kind: "event", svc, text: `deploy ${BASE[svc].prev} -> ${this.versions[svc]} at T-2m, errors began 14s later` });
    const ups = this.upstreamOf(svc);
    return {
      root_cause: rb.cause,
      root_service: svc,
      fault_type: fault,
      confidence: fault === "latency" ? 0.74 : fault === "dependency_timeout" ? 0.79 : 0.91,
      explanation:
        `${svc} is the earliest anomalous node on the impacted path and has no anomalous dependencies of its own, ` +
        `so upstream symptoms on ${ups.join(", ") || "no other services"} are downstream effects. ` +
        `${rb.cause}. A similar signature was resolved before with "${rb.kind}" (see knowledge base).`,
      evidence: ev,
      correlated_alerts: [
        { svc, metric: ev[0]?.name ?? "health", value: ev[0]?.value, text: `${svc} ${ev[0]?.name ?? "health"} anomaly (z=7.2)` },
        ...ups.map((u) => ({ svc: u, metric: "latency_p95_ms", text: `${u} latency_p95_ms anomaly (z=4.6), downstream effect` })),
      ],
      recommended_actions: [
        { kind: rb.kind, svc, risk: rb.risk, reason: `Runbook for ${fault.replace(/_/g, " ")}` },
        ...(rb.kind !== "restart" ? [{ kind: "restart", svc, risk: (svc === "dbproxy" ? "high" : "low") as Risk, reason: "Fallback if primary action fails verification" }] : []),
      ],
      source: "llm",
    };
  }

  private diagnose(inc: IncidentDetail) {
    const svc = (inc as any)._svc as string;
    const fault = (inc as any)._fault as Fault;
    inc.rca = this.buildRCA(svc, fault);
    inc.status = "mitigating";
    this.tl(inc, "investigator", "rca", `Root cause: ${inc.rca.root_cause} (confidence ${(inc.rca.confidence * 100).toFixed(0)}%)`, inc.rca.evidence);
    const rec = inc.rca.recommended_actions[0];
    const risk: Risk = svc === "dbproxy" ? "high" : rec.risk ?? "low";
    const params: Record<string, unknown> = rec.kind === "scale" ? { replicas: 3 } : rec.kind === "rollback" ? { to: BASE[svc].prev } : {};
    const action: Action = {
      id: id("ACT"), incident_id: inc.id, ts: now(), kind: rec.kind, svc, params,
      status: "pending_approval", approved_by: null, result: null, risk,
    };
    (action.params as any).rollback_plan =
      rec.kind === "rollback" ? `redeploy ${this.versions[svc]}` : rec.kind === "scale" ? "scale back to 1 replica" : rec.kind === "isolate" ? "unisolate" : "none needed (idempotent)";
    inc.actions.push(action);
    this.tl(inc, "remediator", "action_proposed", `Proposed ${rec.kind} ${svc} (risk ${risk}). Rollback plan: ${(action.params as any).rollback_plan}`);
    this.emit("action", action);
    if (this.killswitch) {
      this.tl(inc, "policy", "blocked", "Kill switch engaged: autonomous execution halted, awaiting human");
    } else if (this.mode === "autonomous" && risk === "low") {
      this.tl(inc, "policy", "auto_approved", "Low-risk action auto-approved by policy (mode=autonomous)");
      this.execute(inc, action, "policy");
    } else if (this.mode === "observe") {
      action.status = "proposed";
      this.tl(inc, "policy", "observe", "Observe mode: action recommended only; a human may approve it");
    } else {
      this.tl(inc, "policy", "approval_required", `${risk === "low" ? "Assist mode" : `${risk[0].toUpperCase() + risk.slice(1)}-risk action`}: human approval required`);
    }
  }

  private execute(inc: IncidentDetail, action: Action, by: string) {
    action.status = "executing";
    action.approved_by = by;
    this.emit("action", action);
    this.tl(inc, "executor", "action_started", `Executing ${action.kind} ${action.svc}${action.params.replicas ? ` -> ${action.params.replicas} replicas` : ""}`);
    setTimeout(() => {
      const svc = action.svc;
      if (action.kind === "rollback") this.versions[svc] = BASE[svc].prev;
      if (action.kind === "scale") this.replicas[svc] = Number(action.params.replicas ?? 3);
      if (action.kind === "isolate") this.isolated.add(svc);
      // a correct action clears the fault
      this.faults = this.faults.filter((f) => f.incidentId !== inc.id);
      action.status = "executed";
      action.result = { ok: true, detail: `${action.kind} ${svc} completed` };
      this.emit("action", action);
      this.tl(inc, "executor", "action_done", `${action.kind} ${svc}: ok`);
      inc.status = "verifying";
      inc.verification = { status: "pending", detail: "Watching health, error rate and p95 for 30s" };
      this.tl(inc, "verifier", "verification_started", "Verifying recovery: health, error rate and p95 for 30s");
      setTimeout(() => {
        action.status = "succeeded";
        inc.status = "resolved";
        inc.closed_ts = now();
        inc.verification = { status: "success", detail: `${svc} healthy: error rate back to baseline, p95 within 1.2x baseline for 30s`, ts: now() };
        this.tl(inc, "verifier", "verification_success", inc.verification.detail);
        this.tl(inc, "reporter", "report", "Postmortem generated and added to the knowledge base");
        this.mttrSamples.push(inc.closed_ts - inc.opened_ts);
        this.addKB(inc);
        this.emit("incident", inc);
      }, 6000);
    }, 2000);
  }

  private addKB(inc: IncidentDetail) {
    const fault = (inc as any)._fault as Fault;
    const a = inc.actions[0];
    this.kb.unshift({
      id: id("KB"), signature: `${(inc as any)._svc}:${fault}`, title: inc.title,
      root_cause: inc.rca?.root_cause ?? "", resolution: a ? `${a.kind} ${a.svc}` : "manual",
      outcome: "success", ts: now(),
    });
  }

  private seedKB() {
    const t = now();
    this.kb = [
      { id: "KB-1", signature: "payments:bad_deploy", title: "payments: bad deploy 1.4.0", root_cause: "Null currency field after serializer refactor", resolution: "rollback payments", outcome: "success", ts: t - 86400 * 3 },
      { id: "KB-2", signature: "orders:memory_leak", title: "orders: memory leak", root_cause: "Unbounded LRU cache, eviction disabled by flag", resolution: "restart orders", outcome: "success", ts: t - 86400 * 2 },
      { id: "KB-3", signature: "dbproxy:db_pool_exhaustion", title: "dbproxy: pool exhaustion", root_cause: "Long transactions holding connections", resolution: "restart dbproxy (approved by on-call)", outcome: "success", ts: t - 86400 },
      { id: "KB-4", signature: "inventory:latency", title: "inventory: latency regression", root_cause: "Cold cache after restart", resolution: "scale inventory to 3", outcome: "partial: needed clear_cache", ts: t - 7200 },
    ];
  }

  private seed() {
    const t = now();
    // a resolved incident from earlier
    const f0: ActiveFault = { svc: "orders", fault: "memory_leak", start: t - 2400, until: t - 2100 };
    const old = this.openIncident(f0, t - 2400);
    old.rca = this.buildRCA("orders", "memory_leak");
    old.rca.evidence[0].text = "orders rss_mb = 402MB (baseline 132MB)";
    old.actions.push({ id: id("ACT"), incident_id: old.id, ts: t - 2380, kind: "restart", svc: "orders", params: { rollback_plan: "none needed (idempotent)" }, status: "succeeded", approved_by: "policy", result: { ok: true, detail: "restart orders completed" }, risk: "low" });
    this.tl(old, "investigator", "rca", `Root cause: ${old.rca.root_cause} (confidence 91%)`, undefined, t - 2390);
    this.tl(old, "policy", "auto_approved", "Low-risk action auto-approved by policy (mode=autonomous)", undefined, t - 2381);
    this.tl(old, "executor", "action_done", "restart orders: ok", undefined, t - 2378);
    this.tl(old, "verifier", "verification_success", "orders healthy: RSS 129MB, p95 within baseline for 30s", undefined, t - 2340);
    old.status = "resolved";
    old.closed_ts = t - 2340;
    old.verification = { status: "success", detail: "orders healthy: RSS 129MB, p95 within baseline for 30s", ts: t - 2340 };
    this.faults = [];
    // an active incident awaiting approval: bad deploy on payments
    this.versions.payments = "1.4.3";
    const f1: ActiveFault = { svc: "payments", fault: "bad_deploy", start: t - 140, until: t + 3600 };
    this.faults.push(f1);
    for (const p of Object.keys(this.hist)) this.hist[p] = this.hist[p].filter((x) => x.ts < t - 140);
    for (let ts = t - 140; ts <= t; ts += 5) this.sample(ts, false);
    const inc = this.openIncident(f1, t - 120);
    this.diagnose(inc);
    inc.timeline.forEach((e, i) => { if (e.ts > t - 100) e.ts = t - 100 + i * 3; });
  }

  // ---------- API surface ----------
  overview(): Overview {
    const services: Service[] = SVCS.map((name) => {
      const v = this.values(name, now());
      return {
        name, status: this.health(name), latency_p95_ms: v.latency_p95_ms, error_rate: v.error_rate,
        cpu: v.cpu, rss_mb: v.rss_mb, version: this.versions[name], replicas: this.replicas[name], deps: TOPO[name],
      };
    });
    const mt = this.mttrSamples;
    return {
      services, mode: this.mode, killswitch: this.killswitch,
      active_incidents: this.incidents.filter((i) => i.status !== "resolved").length,
      mttr_s: mt.reduce((a, b) => a + b, 0) / mt.length,
      llm: { enabled: true, model: "qwen3.8-flash", stats: { calls: 42, fallbacks: 1 } },
      predictions: services.filter((s) => s.rss_mb > BASE[s.name].rss * 1.3).map((s) => ({
        svc: s.name, metric: "rss_mb", value: s.rss_mb, limit: 512, eta_s: Math.max(60, ((512 - s.rss_mb) / 3.2)),
      })),
      cost_hints: services.filter((s) => s.replicas > 1 && s.cpu < 20).map((s) => ({
        svc: s.name, replicas: s.replicas, suggestion: `scale ${s.name} down to 1 replica (CPU ${s.cpu.toFixed(0)}%)`, est_savings_pct: Math.round((1 - 1 / s.replicas) * 100),
      })),
    };
  }
  topology(): Topology {
    return {
      nodes: SVCS.map((s) => ({ id: s, status: this.health(s) })),
      edges: SVCS.flatMap((s) => TOPO[s].map((d) => ({ from: s, to: d }))),
    };
  }
  metrics(svc: string, name: string, since?: number): Point[] {
    const arr = this.hist[`${svc}:${name}`] ?? [];
    return since ? arr.filter((p) => p.ts >= since) : arr.slice();
  }
  listIncidents(status?: string): Incident[] {
    return this.incidents
      .filter((i) => !status || (status === "active" || status === "open" ? i.status !== "resolved" : i.status === status))
      .map(({ actions: _a, timeline: _t, verification: _v, ...rest }) => rest);
  }
  incident(id: string): IncidentDetail | null {
    const i = this.incidents.find((x) => x.id === id);
    return i ? structuredClone({ ...i, actions: i.actions, timeline: i.timeline }) : null;
  }
  approve(actionId: string, by: string) {
    for (const inc of this.incidents) {
      const a = inc.actions.find((x) => x.id === actionId);
      if (!a) continue;
      if (this.killswitch) return { ok: false, detail: "Kill switch engaged" };
      this.tl(inc, by, "approved", `${by} approved ${a.kind} ${a.svc}`);
      a.status = "approved";
      this.execute(inc, a, by);
      return { ok: true, detail: "approved" };
    }
    return { ok: false, detail: "not found" };
  }
  reject(actionId: string, by: string, reason: string) {
    for (const inc of this.incidents) {
      const a = inc.actions.find((x) => x.id === actionId);
      if (!a) continue;
      a.status = "rejected";
      this.tl(inc, by, "rejected", `${by} rejected ${a.kind} ${a.svc}${reason ? `: ${reason}` : ""}`);
      this.emit("action", a);
      return { ok: true, detail: "rejected" };
    }
    return { ok: false, detail: "not found" };
  }
  chaos(svc: string, fault: Fault, duration_s = 120) {
    const t = now();
    this.faults = this.faults.filter((f) => f.svc !== svc);
    if (fault === "bad_deploy") {
      const [a, b, c] = this.versions[svc].split(".").map(Number);
      this.versions[svc] = `${a}.${b}.${c + 1}`;
    }
    this.faults.push({ svc, fault, start: t, until: t + duration_s });
    this.emit("anomaly", { svc, fault });
    return { ok: true, detail: `injected ${fault} into ${svc} for ${duration_s}s` };
  }
  setMode(m: Mode) { this.mode = m; return { mode: m, killswitch: this.killswitch }; }
  toggleKill() { this.killswitch = !this.killswitch; return { killswitch: this.killswitch, mode: this.mode }; }
  pendingActions(): Action[] {
    return this.incidents.flatMap((i) => i.actions.filter((a) => a.status === "pending_approval"));
  }
  listKB() { return this.kb.slice(); }
  report(id: string): string {
    const i = this.incidents.find((x) => x.id === id);
    if (!i) return "# Not found\n";
    const f = (t: number) => new Date(t * 1000).toISOString();
    return [
      `# Recovery report: ${i.title}`, "",
      `- Incident: ${i.id}`, `- Severity: ${i.severity} (priority ${i.priority_score})`, `- Opened: ${f(i.opened_ts)}`,
      `- Closed: ${i.closed_ts ? f(i.closed_ts) : "open"}`, `- Impacted services: ${i.services.join(", ")}`, "",
      "## Root cause", i.rca?.root_cause ?? "pending", "", i.rca?.explanation ?? "", "",
      "## Evidence", ...(i.rca?.evidence ?? []).map((e) => `- [${e.kind}] ${e.text}`), "",
      "## Actions", ...i.actions.map((a) => `- ${a.kind} ${a.svc} (risk ${a.risk}) -> ${a.status}${a.approved_by ? `, approved by ${a.approved_by}` : ""}`), "",
      "## Verification", i.verification ? `${i.verification.status}: ${i.verification.detail}` : "pending", "",
      "## Timeline", ...i.timeline.map((t) => `- ${f(t.ts)} **${t.actor}** ${t.text}`), "",
    ].join("\n");
  }
  ask(q: string): AskResponse {
    const o = this.overview();
    const ql = q.toLowerCase();
    const bad = o.services.filter((s) => s.status !== "ok");
    const active = this.incidents.filter((i) => i.status !== "resolved");
    const named = o.services.find((s) => ql.includes(s.name));
    const namedInc = named && active.find((i) => i.services.includes(named.name) && i.rca);
    if (namedInc && /why|cause|root|wrong|fail|happen/.test(ql)) {
      const r = namedInc.rca!;
      return { answer: `${namedInc.title} (${namedInc.id}). Root cause: ${r.root_cause} (confidence ${(r.confidence * 100).toFixed(0)}%). ${r.explanation}`, evidence: r.evidence.map((e) => e.text) };
    }
    if (named) {
      return {
        answer: `${named.name} is ${named.status}. p95 ${named.latency_p95_ms.toFixed(0)}ms, error rate ${(named.error_rate * 100).toFixed(1)}%, CPU ${named.cpu.toFixed(0)}%, RSS ${named.rss_mb.toFixed(0)}MB, version ${named.version}, ${named.replicas} replica(s). It depends on ${named.deps.join(", ") || "nothing"}.`,
        evidence: [`overview.services[${named.name}]`, ...active.filter((i) => i.services.includes(named.name)).map((i) => `${i.id}: ${i.title}`)],
      };
    }
    if (/why|cause|root|wrong|happen/.test(ql) && active.length) {
      const i = active[0];
      return { answer: `${i.title}. ${i.rca ? `${i.rca.root_cause} (confidence ${(i.rca.confidence * 100).toFixed(0)}%). ${i.rca.explanation}` : "Investigation in progress."}`, evidence: (i.rca?.evidence ?? []).map((e) => e.text) };
    }
    if (/pending|approv/.test(ql)) {
      const p = active.flatMap((i) => i.actions.filter((a) => a.status === "pending_approval" || a.status === "proposed"));
      return { answer: p.length ? `${p.length} action(s) awaiting approval: ${p.map((a) => `${a.kind} ${a.svc} (${a.risk} risk)`).join("; ")}.` : "No actions are awaiting approval.", evidence: p.map((a) => a.id) };
    }
    return {
      answer: bad.length
        ? `${bad.length} service(s) unhealthy: ${bad.map((s) => `${s.name} (${s.status})`).join(", ")}. ${active.length} active incident(s). Mode is ${o.mode}${o.killswitch ? ", kill switch engaged" : ""}.`
        : `All ${o.services.length} services are healthy. ${active.length} active incident(s). Mode is ${o.mode}.`,
      evidence: o.services.map((s) => `${s.name}: ${s.status}, p95 ${s.latency_p95_ms.toFixed(0)}ms, err ${(s.error_rate * 100).toFixed(1)}%`),
    };
  }
}
