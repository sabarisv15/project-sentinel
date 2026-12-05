export type Health = "ok" | "degraded" | "down" | "unknown";
export type Mode = "observe" | "assist" | "autonomous";
export type Severity = "critical" | "high" | "medium" | "low";
export type Risk = "low" | "medium" | "high" | "critical";

export interface Service {
  name: string;
  status: Health;
  latency_p95_ms: number;
  error_rate: number; // 0..1
  cpu: number; // percent
  rss_mb: number;
  version: string;
  replicas: number;
  deps: string[];
}

export interface Overview {
  services: Service[];
  active_incidents: number;
  mttr_s: number | null;
  mode: Mode;
  killswitch: boolean;
  llm: { enabled: boolean; model: string; stats?: Record<string, unknown> } | null;
  predictions: Prediction[];
  cost_hints: CostHint[];
}

export interface Prediction { svc: string; metric: string; value: number; limit: number; eta_s: number }
export interface CostHint { svc: string; replicas: number; suggestion: string; est_savings_pct: number }

export interface Topology {
  nodes: { id: string; status: Health }[];
  edges: { from: string; to: string }[];
}

export interface Point {
  ts: number; // epoch seconds
  value: number;
}

export interface Evidence {
  kind: "metric" | "log" | "event" | "other";
  svc?: string;
  name?: string;
  value?: number | string;
  text: string;
  ts?: number;
}

export interface Cause {
  svc: string;
  fault: string;
  confidence: number; // 0..1
  why: string;
  evidence: Evidence[];
  primary: boolean;
}

export interface RCA {
  causes: Cause[]; // primary first; 1 usually, 2-3 for compound incidents
  root_cause: string;
  explanation: string;
  confidence: number; // 0..1
  root_service?: string;
  fault_type?: string;
  evidence: Evidence[];
  correlated_alerts: { svc: string; metric: string; value?: number | string; ts?: number; text: string }[];
  recommended_actions: { kind: string; svc?: string; risk?: Risk; reason?: string }[];
  source?: string; // "llm" | "rules"
}

export type ActionStatus =
  | "proposed"
  | "pending_approval"
  | "approved"
  | "executing"
  | "executed"
  | "succeeded"
  | "failed"
  | "rejected"
  | "blocked"
  | "dry_run";

export interface Action {
  id: string;
  incident_id: string;
  ts: number;
  kind: string;
  svc: string;
  params: Record<string, unknown>;
  status: ActionStatus | string;
  approved_by: string | null;
  result: Record<string, unknown> | null;
  risk: Risk;
  approval_required?: boolean;
  approval_reason?: string | null;
}

export interface TimelineEntry {
  ts: number;
  actor: string;
  kind: string;
  text: string;
  evidence?: unknown;
}

export interface Verification {
  status: "pending" | "success" | "failed";
  detail: string;
  ts?: number;
}

export interface Incident {
  id: string;
  opened_ts: number;
  closed_ts: number | null;
  status: string;
  severity: Severity;
  title: string;
  services: string[];
  priority_score: number;
  rca: RCA | null;
  phase?: string;
  owner: { id: string; name: string; color?: string; letters?: string } | null;
  consulted: { id: string; name: string; color?: string; letters?: string }[];
}

export interface IncidentDetail extends Incident {
  actions: Action[];
  timeline: TimelineEntry[];
  verification: Verification | null;
}

export interface KBEntry {
  id: string;
  signature: string;
  title: string;
  root_cause: string;
  resolution: string;
  outcome: string;
  ts: number;
}

export interface AskResponse {
  answer: string;
  evidence: string[];
}

export interface SentinelEvent {
  type: "anomaly" | "incident" | "action" | "timeline" | "metric" | string;
  data: any;
}

export const FAULTS = [
  "cpu_spike",
  "memory_leak",
  "latency",
  "error_burst",
  "crash",
  "bad_deploy",
  "db_pool_exhaustion",
  "dependency_timeout",
] as const;
export type Fault = (typeof FAULTS)[number];

export const METRICS = [
  { name: "latency_p95_ms", label: "Latency p95", unit: "ms" },
  { name: "error_rate", label: "Error rate", unit: "%" },
  { name: "cpu", label: "CPU", unit: "%" },
  { name: "rss_mb", label: "Memory (RSS)", unit: "MB" },
] as const;
