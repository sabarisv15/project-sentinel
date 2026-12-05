// In-browser simulation of the Sentinel backend. Used automatically when the
// API is unreachable (or with ?mock=1) so the dashboard is always demoable.
import type {
  Action, AskResponse, Fault, Health, Incident, IncidentDetail, KBEntry, Mode, Overview,
  Point, RCA, Risk, SentinelEvent, Service, Severity, TimelineEntry, Topology,
} from "./types";
import {
  fmtEvery, initials, inScope, scheduleLabel, scopeLabel, summarize,
  type Autonomy, type ChatReply, type CurrentTask, type FleetSummary, type Teammate, type TeammateActivity,
  type TeammateDetail, type TeammateDraft, type TeammateIncident, type TeammateStats, type TeammateStatus,
} from "./teammates";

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
  mode: Mode = "autonomous";
  killswitch = false;
  versions: Record<string, string> = Object.fromEntries(SVCS.map((s) => [s, BASE[s].ver]));
  replicas: Record<string, number> = Object.fromEntries(SVCS.map((s) => [s, 1]));
  isolated = new Set<string>();
  faults: ActiveFault[] = [];
  hist: Hist = {};
  incidents: IncidentDetail[] = [];
  kb: KBEntry[] = [];
  mttrSamples: number[] = [312, 188, 241];
  fleet: Teammate[] = [];
  activity: Record<string, TeammateActivity[]> = {};
  private listeners = new Set<(e: SentinelEvent) => void>();
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(opts: { seed?: boolean; autostart?: boolean } = {}) {
    this.seedFleet();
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
    if (inc.owner && ["rca", "action_proposed", "approval_required", "approved", "rejected"].includes(kind)) {
      this.act(inc.owner.id, kind === "approval_required" ? "waiting_approval" : kind, text, inc.id, ts);
    }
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
      ...this.assignOwners(f.svc, f.fault, impacted),
    };
    f.incidentId = inc.id;
    (inc as any)._fault = f.fault;
    (inc as any)._svc = f.svc;
    this.incidents.unshift(inc);
    if (inc.owner) {
      const o = inc.owner;
      this.act(o.id, "assigned", `Took ownership of ${inc.id}: ${inc.title}`, inc.id, ts);
      inc.consulted.forEach((c) => {
        this.act(o.id, "consult", `Asked ${c.name} for a second opinion`, inc.id, ts + 0.5);
        this.act(c.id, "consult", `Consulted by ${o.name} on ${inc.id}`, inc.id, ts + 1);
      });
    }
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
    const conf = fault === "latency" ? 0.74 : fault === "dependency_timeout" ? 0.79 : 0.91;
    return {
      causes: [{ svc, fault, confidence: conf, why: rb.cause, evidence: ev.slice(0, 2), primary: true }],
      root_cause: rb.cause,
      root_service: svc,
      fault_type: fault,
      confidence: conf,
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
    } else if (this.mode === "autonomous" && risk !== "high") {
      this.tl(inc, "policy", "auto_approved", `${risk === "low" ? "Low" : "Medium"}-risk action auto-approved by policy (mode=autonomous)`);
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
        if (by === "policy") this.autoHealed(inc, action, inc.closed_ts);
        else if (inc.owner) this.act(inc.owner.id, "resolved", `Resolved ${inc.id} after your approval; recovery verified`, inc.id, inc.closed_ts);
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

  /** A resolved incident from earlier today that an ArcMate auto-healed and verified. */
  private seedResolved(svc: string, fault: Fault, ago: number, evidence: string, verify: string) {
    const t = now();
    const rb = RUNBOOK[fault];
    const f: ActiveFault = { svc, fault, start: t - ago, until: t - ago + 300 };
    const inc = this.openIncident(f, t - ago);
    inc.rca = this.buildRCA(svc, fault);
    inc.rca.evidence[0].text = evidence;
    const act: Action = { id: id("ACT"), incident_id: inc.id, ts: t - ago + 20, kind: rb.kind, svc, params: { rollback_plan: rb.kind === "rollback" ? "redeploy previous version" : "none needed (idempotent)" }, status: "succeeded", approved_by: "policy", result: { ok: true, detail: `${rb.kind} ${svc} completed` }, risk: rb.risk };
    inc.actions.push(act);
    this.tl(inc, "investigator", "rca", `Root cause: ${inc.rca.root_cause} (confidence ${(inc.rca.confidence * 100).toFixed(0)}%)`, undefined, t - ago + 10);
    this.tl(inc, "policy", "auto_approved", `${rb.risk === "low" ? "Low" : "Medium"}-risk action auto-approved by policy (mode=autonomous)`, undefined, t - ago + 19);
    this.tl(inc, "executor", "action_done", `${rb.kind} ${svc}: ok`, undefined, t - ago + 22);
    this.tl(inc, "verifier", "verification_success", verify, undefined, t - ago + 60);
    inc.status = "resolved";
    inc.closed_ts = t - ago + 60 + Math.round(Math.random() * 60);
    inc.verification = { status: "success", detail: verify, ts: inc.closed_ts };
    this.autoHealed(inc, act, inc.closed_ts);
    this.faults = this.faults.filter((x) => x !== f);
  }

  /** Turn a seeded bad_deploy into a compound incident: a payments memory leak was active at the same time. */
  private compoundize(inc: IncidentDetail) {
    if (!inc?.rca) return;
    const t0 = inc.opened_ts;
    inc.rca.causes.push({ svc: "payments", fault: "memory_leak", confidence: 0.82, primary: false,
      why: "RSS kept climbing ~3 MB/s after the rollback; the session cache is never evicted, so the leak is independent of the deploy.",
      evidence: [{ kind: "metric", text: "payments rss_mb = 486MB, +3.1 MB/s (baseline 140MB)" }] });
    inc.title = `${inc.title} + memory leak`;
    const act: Action = { id: id("ACT"), incident_id: inc.id, ts: t0 + 40, kind: "restart", svc: "payments", params: { rollback_plan: "none needed (idempotent)" }, status: "succeeded", approved_by: "policy", result: { ok: true, detail: "restart payments completed" }, risk: "low" };
    inc.actions.push(act);
    const vi = inc.timeline.findIndex((x) => x.kind === "verification_success");
    const extra = [
      { ts: t0 + 30, actor: "remediator", kind: "next_cause", text: "Also remediating memory_leak on payments: restart payments" },
      { ts: t0 + 42, actor: "executor", kind: "action_done", text: "restart payments: ok" },
    ];
    inc.timeline.splice(vi < 0 ? inc.timeline.length : vi, 0, ...(extra as any));
    const v = "Recovered after rollback payments + restart payments: error rate 0.3%, RSS flat, p95 within baseline for 30s";
    if (vi >= 0) inc.timeline[vi + extra.length].text = v;
    if (inc.verification) inc.verification.detail = v;
  }

  private autoHealed(inc: IncidentDetail, a: Action, ts: number) {
    if (!inc.owner) return;
    const mttr = Math.round(ts - inc.opened_ts);
    this.act(inc.owner.id, "auto_healed", `Auto-healed ${inc.id}: ${a.kind} ${a.svc}, recovery verified`, inc.id, ts, { action_id: a.id, kind: a.kind, svc: a.svc, verified: true, mttr_s: mttr });
    this.act(inc.owner.id, "resolved", `Resolved ${inc.id} in ${Math.floor(mttr / 60)}m ${mttr % 60}s`, inc.id, ts + 0.5);
  }

  private seed() {
    const t = now();
    this.seedResolved("orders", "memory_leak", 5 * 3600, "orders rss_mb = 402MB (baseline 132MB)", "orders healthy: RSS 129MB, p95 within baseline for 30s");
    this.seedResolved("inventory", "crash", 3 * 3600, "inventory up = 0 (exit code 137)", "inventory healthy: up, error rate 0.2%, p95 within baseline for 30s");
    this.versions.payments = "1.4.3";
    this.seedResolved("payments", "bad_deploy", 2 * 3600, "payments error_rate = 18% right after 1.4.2 -> 1.4.3", "payments healthy on 1.4.2: error rate 0.3%, p95 within baseline for 30s");
    this.compoundize(this.incidents[0]);
    this.versions.payments = BASE.payments.ver;
    this.seedResolved("gateway", "cpu_spike", 50 * 60, "gateway cpu = 94% (baseline 22%)", "gateway healthy: cpu 25%, p95 within baseline for 30s");
    // the only thing that needs a human: a critical action on the database tier
    const f1: ActiveFault = { svc: "dbproxy", fault: "db_pool_exhaustion", start: t - 140, until: t + 3600 };
    this.faults.push(f1);
    for (const p of Object.keys(this.hist)) this.hist[p] = this.hist[p].filter((x) => x.ts < t - 140);
    for (let ts = t - 140; ts <= t; ts += 5) this.sample(ts, false);
    const inc = this.openIncident(f1, t - 120);
    this.diagnose(inc);
    inc.timeline.forEach((e, i) => { if (e.ts > t - 100) e.ts = t - 100 + i * 3; });
    for (const list of Object.values(this.activity)) list.forEach((a) => { if (a.incident_id === inc.id && a.ts > t - 100) a.ts = t - 100; });
  }

  // ---------- ArcMate fleet (mirrors docs/TEAMMATES_API.md) ----------
  private seedFleet() {
    const t = now();
    const mk = (id: string, name: string, role: string, color: string, scope: string[], signals: string[], autonomy: Autonomy, jobs: [string, number][], instructions: string, stats: Partial<TeammateStats>): Teammate => ({
      id, name, role, avatar: { color, letters: initials(name) }, scope, signals, handles_incidents: true,
      status: "idle", current_task: null, waiting_reason: null, pending_action_ids: [], autonomy,
      schedule: jobs.map(([job, every_s]) => ({ job, every_s, last_run: t - every_s / 2, next_run: t + every_s / 2 })),
      instructions, enabled: true, paused: false, created_ts: t - 86400 * 6,
      stats: { incidents_handled: 0, consults: 0, open_incidents: 0, mttr_s: null, success_rate: null, insights: 0, spend_usd: 0, tokens: 0, estimated: true, ...stats },
    });
    this.fleet = [
      mk("payments-oncall", "Payments On-call", "On-call for payments", "#7c3aed", ["payments"], ["latency", "errors", "resources", "availability", "logs"], "auto-low-risk", [["health", 30], ["predictive", 60]],
        "Keep payments healthy. Auto-heal low-risk issues and verify. Bring me in only for critical actions.", { incidents_handled: 9, consults: 4, mttr_s: 148, success_rate: 0.94, insights: 6, spend_usd: 2.41, tokens: 182000 }),
      mk("edge-orders", "Edge & Orders Guardian", "On-call for gateway, orders, inventory", "#0ea5e9", ["gateway", "orders", "inventory"], ["latency", "errors", "availability", "resources"], "auto-low-risk", [["health", 30], ["predictive", 60]],
        "Own the edge and order path. Restart wedged workers, scale under load, verify recovery.", { incidents_handled: 12, consults: 3, mttr_s: 121, success_rate: 0.92, insights: 9, spend_usd: 3.07, tokens: 236000 }),
      mk("db-guardian", "Database Guardian", "Database Guardian", "#f59e0b", ["dbproxy"], ["pool", "latency", "errors", "availability"], "propose", [["health", 30], ["predictive", 60]],
        "Protect the database tier. Every action on dbproxy is critical and needs approval. Forecast pool exhaustion.", { incidents_handled: 3, consults: 7, mttr_s: 302, success_rate: 1, insights: 4, spend_usd: 1.12, tokens: 84000 }),
      mk("release-guard", "Release Guard", "Release Guard", "#ef4444", ["*"], ["deploys", "errors", "latency"], "auto-low-risk", [["health", 30]],
        "Watch every deploy for 15 minutes; roll back regressions with evidence.", { incidents_handled: 5, consults: 2, mttr_s: 96, success_rate: 1, insights: 5, spend_usd: 1.38, tokens: 101000 }),
      mk("cost-analyst", "Cost & Capacity Analyst", "Cost Analyst", "#10b981", ["*"], ["cost", "capacity", "resources"], "observe", [["cost", 3600], ["digest", 86400]],
        "Suggest right-sizing with estimated savings. Observe only.", { insights: 11, spend_usd: 0.41, tokens: 31000 }),
    ];
    for (const tm of this.fleet) {
      this.act(tm.id, "created", `${tm.name} joined the workspace (${tm.autonomy})`, undefined, tm.created_ts);
      this.act(tm.id, "reply", `Hi, I'm ${tm.name}. I watch ${scopeLabel(tm.scope).join(", ")} for ${tm.signals.join(", ")}. ${tm.instructions}`, undefined, tm.created_ts + 1);
    }
    this.act("cost-analyst", "insight", "Daily digest: fleet is right-sized; inventory could run 1 replica off-peak (est. -12%)", undefined, t - 3600 * 3);
    this.act("db-guardian", "insight", "Pool utilisation forecast nominal (max 34% next hour)", undefined, t - 1800);
  }

  act(tid: string, kind: string, text: string, incident_id?: string, ts = now(), data?: any) {
    const a: TeammateActivity = { id: id("ACTV"), teammate_id: tid, ts, kind, text, incident_id, data };
    (this.activity[tid] ??= []).push(a);
    this.emit("teammate", { teammate_id: tid, activity: a });
  }

  private assignOwners(svc: string, fault: string, impacted: string[]) {
    const ok = this.fleet.filter((t) => t.enabled && !t.paused && t.handles_incidents);
    let owner = fault === "bad_deploy" ? ok.find((t) => t.id === "release-guard") : undefined;
    owner ??= ok.find((t) => !t.scope.includes("*") && t.scope.includes(svc)) ?? ok.find((t) => inScope(t, svc));
    const consulted = ok.filter((t) => t !== owner && !t.scope.includes("*") && impacted.some((s) => t.scope.includes(s)) && t.id !== "cost-analyst");
    const r = (t: Teammate) => ({ id: t.id, name: t.name, color: t.avatar.color, letters: t.avatar.letters });
    return { owner: owner ? r(owner) : null, consulted: consulted.slice(0, 2).map(r) };
  }

  private fleetStatus(tm: Teammate): Teammate {
    const mine = this.incidents.filter((i) => i.owner?.id === tm.id && i.status !== "resolved");
    const pendingActs = mine.flatMap((i) => i.actions.filter((a) => a.status === "pending_approval"));
    const helping = this.incidents.find((i) => i.status !== "resolved" && i.consulted.some((c) => c.id === tm.id));
    let status: TeammateStatus = !tm.enabled ? "disabled" : tm.paused ? "paused" : pendingActs.length ? "waiting" : mine.length || helping ? "investigating" : "idle";
    const cur = mine[0];
    const pa = pendingActs[0];
    const current_task: CurrentTask | null = status === "paused" || status === "disabled" ? null
      : cur ? { kind: "investigating", incident_id: cur.id, text: pa ? `Critical action needs approval on ${cur.id}` : `${cur.status === "verifying" ? "Verifying recovery on" : "Investigating"} ${cur.id}: ${cur.title}`, since: cur.opened_ts }
      : helping ? { kind: "consulting", incident_id: helping.id, text: `Consulting on ${helping.id}: ${helping.title}`, since: helping.opened_ts }
      : (tm as any)._sweeping ? { kind: "job", text: "First baseline sweep over its scope", since: tm.created_ts }
      : null;
    const resolved = this.incidents.filter((i) => i.owner?.id === tm.id && i.status === "resolved");
    if (status === "investigating" && !cur && !helping) status = "idle";
    return {
      ...tm, status, current_task,
      waiting_reason: pa ? `${pa.risk === "high" ? "High-risk" : "Critical"} ${pa.kind} on ${pa.svc}${pa.svc.includes("db") ? " (database tier)" : ""} needs your approval` : null,
      pending_action_ids: pendingActs.map((a) => a.id),
      stats: { ...tm.stats, incidents_handled: tm.stats.incidents_handled + resolved.length, open_incidents: mine.length },
    };
  }

  listTeammates(): Teammate[] { return this.fleet.map((t) => this.fleetStatus(t)); }
  fleetSummary(): FleetSummary {
    const f = this.listTeammates();
    const day = now() - 86400;
    const today = this.incidents.filter((i) => i.status === "resolved" && (i.closed_ts ?? 0) > day);
    return {
      ...summarize(f),
      resolved_today: today.length,
      auto_resolved_today: today.filter((i) => i.actions.some((a) => a.approved_by === "policy")).length,
    };
  }
  getTeammate(tid: string): TeammateDetail | null {
    const t = this.fleet.find((x) => x.id === tid);
    if (!t) return null;
    const incs: TeammateIncident[] = this.incidents
      .filter((i) => i.owner?.id === tid || i.consulted.some((c) => c.id === tid))
      .map((i) => ({ incident_id: i.id, role: i.owner?.id === tid ? "owner" : "consult", title: i.title, status: i.status, severity: i.severity, opened_ts: i.opened_ts, closed_ts: i.closed_ts }));
    return { ...this.fleetStatus(t), activity: this.teammateActivity(tid), incidents: incs, insights: [] };
  }
  createTeammate(d: TeammateDraft): Teammate {
    let tid = d.name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "arcmate";
    while (this.fleet.some((t) => t.id === tid)) tid += "-2";
    const t = now();
    const tm: Teammate = {
      id: tid, name: d.name, role: d.role, avatar: { color: d.color, letters: (d.avatar || initials(d.name)).slice(0, 2).toUpperCase() },
      scope: d.scope.services.length ? d.scope.services : ["*"], signals: d.scope.signals, handles_incidents: d.scope.incidents,
      status: "idle", current_task: null, waiting_reason: null, pending_action_ids: [], autonomy: d.autonomy,
      schedule: d.schedule.map((j) => ({ ...j, last_run: null, next_run: t + j.every_s })), instructions: d.instructions,
      enabled: true, paused: false, created_ts: t,
      stats: { incidents_handled: 0, consults: 0, open_incidents: 0, mttr_s: null, success_rate: null, insights: 0, spend_usd: 0, tokens: 0, estimated: true },
    };
    this.fleet.push(tm);
    this.act(tid, "created", `${tm.name} joined the workspace (${tm.autonomy})`);
    this.firstSweep(tm);
    this.act(tid, "reply", `Hi, I'm ${tm.name}. I'm on duty as ${tm.role || "an ArcMate"}, watching ${scopeLabel(tm.scope).join(", ")}${tm.signals.length ? ` for ${tm.signals.join(", ")}` : ""} (${scheduleLabel(tm.schedule)}). Tell me anything else I should know.`, undefined, t + 0.5);
    return this.fleetStatus(tm);
  }
  /** New ArcMates start working immediately: a baseline sweep over their scope, then their schedule. */
  private firstSweep(tm: Teammate) {
    const svcs = this.overview().services.filter((s) => inScope(tm, s.name));
    (tm as any)._sweeping = true;
    this.act(tm.id, "sweep", `On duty. Starting first baseline sweep over ${svcs.map((s) => s.name).join(", ")}`, undefined, now() + 0.2);
    svcs.forEach((s, i) => setTimeout(() => {
      this.act(tm.id, "finding", `Baseline ${s.name}: p95 ${s.latency_p95_ms.toFixed(0)}ms, errors ${(s.error_rate * 100).toFixed(2)}%, cpu ${s.cpu.toFixed(0)}%, ${s.replicas} replica(s), ${s.status === "ok" ? "healthy" : s.status}`);
    }, 900 * (i + 1)));
    setTimeout(() => {
      (tm as any)._sweeping = false;
      const bad = this.overview().services.filter((s) => inScope(tm, s.name) && s.status !== "ok");
      this.act(tm.id, "insight", bad.length ? `Baseline sweep done: ${bad.map((s) => s.name).join(", ")} need attention; watching closely` : `Baseline sweep done: all ${svcs.length} services healthy. Thresholds armed; next check in ${tm.schedule[0] ? fmtEvery(tm.schedule[0].every_s) : "30s"}`);
      tm.stats.insights += 1;
    }, 900 * (svcs.length + 1) + 300);
  }

  updateTeammate(tid: string, d: Partial<TeammateDraft>): Teammate | null {
    const t = this.fleet.find((x) => x.id === tid);
    if (!t) return null;
    if (d.name != null) t.name = d.name;
    if (d.role != null) t.role = d.role;
    if (d.color != null) t.avatar = { ...t.avatar, color: d.color };
    if (d.avatar != null) t.avatar = { ...t.avatar, letters: d.avatar.slice(0, 2).toUpperCase() };
    if (d.scope) { t.scope = d.scope.services.length ? d.scope.services : ["*"]; t.signals = d.scope.signals; t.handles_incidents = d.scope.incidents; }
    if (d.autonomy) t.autonomy = d.autonomy;
    if (d.schedule) t.schedule = d.schedule.map((j) => ({ ...j, last_run: null, next_run: now() + j.every_s }));
    if (d.instructions != null) t.instructions = d.instructions;
    this.act(tid, "updated", "Settings updated by operator");
    return this.fleetStatus(t);
  }
  deleteTeammate(tid: string) {
    this.fleet = this.fleet.filter((t) => t.id !== tid);
    return { deleted: tid };
  }
  setPaused(tid: string, paused: boolean): Teammate | null {
    const t = this.fleet.find((x) => x.id === tid);
    if (!t) return null;
    t.paused = paused;
    this.act(tid, paused ? "paused" : "resumed", paused ? "Paused by operator: no new work will be picked up" : "Resumed by operator: back on duty");
    return this.fleetStatus(t);
  }
  teammateActivity(tid: string): TeammateActivity[] { return (this.activity[tid] ?? []).slice().reverse().sort((a, b) => b.ts - a.ts); }
  sendMessage(tid: string, text: string): ChatReply {
    const tm = this.getTeammate(tid);
    this.act(tid, "message", text);
    if (!tm) return { reply: "Unknown ArcMate.", evidence: [], source: "builtin", ts: now() };
    const ql = text.toLowerCase();
    const mine = this.incidents.filter((i) => (i.owner?.id === tid || i.consulted.some((c) => c.id === tid)) && i.status !== "resolved");
    let reply: string;
    let evidence: string[] = [];
    if (tm.paused) {
      reply = "I'm paused, so I'm not picking up new work. Resume me when you want me back on duty.";
    } else if (mine.length && /status|what|why|wrong|update|doing|incident|happen/.test(ql)) {
      const i = mine[0];
      const pend = i.actions.find((a) => a.status === "pending_approval");
      reply = `I'm on ${i.id} (${i.title}). ${i.rca ? `Root cause: ${i.rca.root_cause} (confidence ${(i.rca.confidence * 100).toFixed(0)}%).` : "Still collecting evidence."} ${pend ? `This one is critical: ${pend.kind} on ${pend.svc} is ${pend.risk} risk, so I need your approval before I run it. Use the approval card on the right.` : "Nothing needs you; I'll verify recovery and report back."}`;
      evidence = (i.rca?.evidence ?? []).slice(0, 3).map((e) => e.text);
    } else if (/focus|watch|from now|always|never|ignore|prefer/.test(ql)) {
      const t = this.fleet.find((x) => x.id === tid)!;
      t.instructions = `${t.instructions}\n- ${text}`.trim();
      this.act(tid, "updated", "Standing brief updated from chat");
      reply = `Got it. I've added that to my standing brief and will apply it from the next check.`;
    } else {
      const svcs = this.overview().services.filter((s) => inScope(tm, s.name));
      reply = `${svcs.every((s) => s.status === "ok") ? "All quiet in my scope." : "Heads up, not everything is healthy."} ${svcs.map((s) => `${s.name}: ${s.status === "ok" ? "healthy" : s.status}, p95 ${s.latency_p95_ms.toFixed(0)}ms, errors ${(s.error_rate * 100).toFixed(1)}%`).join("; ")}.`;
      evidence = svcs.map((s) => `overview.services[${s.name}]`);
    }
    const ts = now() + 0.5;
    this.act(tid, "reply", reply, mine[0]?.id, ts, { evidence });
    return { reply, evidence, source: "builtin", ts };
  }
  assignment(iid: string) {
    const i = this.incidents.find((x) => x.id === iid);
    return i ? { owner: i.owner, consulted: i.consulted } : null;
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
