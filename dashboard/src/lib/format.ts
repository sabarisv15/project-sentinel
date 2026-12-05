export const fmtMs = (v: number) => (v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${v.toFixed(0)}ms`);
export const fmtPct = (v: number, digits = 1) => `${(v * 100).toFixed(digits)}%`;
export const fmtDur = (s: number | null | undefined) => {
  if (s == null || !Number.isFinite(s)) return "—";
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.round((s % 86400) / 3600)}h`;
};
export const fmtTime = (ts: number) =>
  ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—";
export const fmtAgo = (ts: number) => {
  if (!ts) return "—";
  const d = Date.now() / 1000 - ts;
  if (d < 5) return "just now";
  return `${fmtDur(d)} ago`;
};
export const humanize = (s: string) => s.replace(/_/g, " ");
export const SVC_COLORS: Record<string, string> = {
  gateway: "#38bdf8",
  orders: "#a78bfa",
  payments: "#f472b6",
  inventory: "#34d399",
  dbproxy: "#fbbf24",
  db: "#fbbf24",
};
const PALETTE = ["#38bdf8", "#a78bfa", "#f472b6", "#34d399", "#fbbf24", "#fb923c", "#60a5fa"];
export const svcColor = (svc: string, i = 0) => SVC_COLORS[svc] ?? PALETTE[i % PALETTE.length];
export const sevRank = (s: string) => ({ critical: 0, high: 1, medium: 2, low: 3 } as Record<string, number>)[s] ?? 4;
