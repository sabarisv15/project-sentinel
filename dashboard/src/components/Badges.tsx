import type { Health, Risk, Severity } from "../api/types";
import { humanize } from "../lib/format";

export const StatusPill = ({ status }: { status: Health }) => (
  <span className={`status c-${status}`}>
    <span className={`dot bg-${status}`} aria-hidden="true" />
    {status === "ok" ? "healthy" : status}
  </span>
);

const SEV_LABEL: Record<Severity, string> = { critical: "SEV1 critical", high: "SEV2 high", medium: "SEV3 medium", low: "SEV4 low" };
export const SevBadge = ({ sev }: { sev: Severity }) => <span className={`badge sev-${sev}`}>{SEV_LABEL[sev]}</span>;

export const RiskBadge = ({ risk }: { risk: Risk }) => (
  <span className={`badge risk-${risk}`} title={`${risk} risk action`}>
    {risk === "critical" ? "■" : risk === "high" ? "▲" : risk === "medium" ? "◆" : "●"} {risk} risk
  </span>
);

export const StateBadge = ({ state }: { state: string }) => <span className={`badge st st-${state}`}>{humanize(state)}</span>;
