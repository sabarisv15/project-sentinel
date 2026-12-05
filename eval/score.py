"""Pure scoring functions. They take observed incidents/actions for one scenario run and return metrics.

The live runner (eval/run.py) and the unit tests both use them, so the scoring logic is tested without a
running system.

Observation format (one scenario run):
  {
    "t0": float,                  # first fault injection (unix s)
    "t_end": float,               # end of observation
    "incidents": [incident_detail, ...]   # GET /api/incidents/{id} payloads opened during the run
    "recovered_ts": float | None, # first ts after the remediation at which all services reported ok
    "fault_expired_ts": float | None,  # when the timed fault would have expired without any action
  }
incident_detail: {id, opened_ts, closed_ts, status, severity, title, services, rca, actions:[...], timeline:[...]}
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from eval.scenarios import DEFAULT_OWNERS, Scenario, Truth, neighbours_of

CRITICAL_SEVERITIES = {"critical", "sev1", "sev-1", "p1", "p0", "sev0"}
EXECUTED_STATUSES = {"executing", "succeeded", "failed"}
REMEDIATION_KINDS = {"restart", "scale", "rollback", "isolate", "clear_cache",
                     # safe control-plane primitives (sentinel/actions.py) and multi-step plans
                     "set_config", "toggle_feature_flag", "resize_pool", "shed_load", "circuit_break", "drain",
                     "clear_queue", "traffic_shift", "remediation_plan"}


def action_matches(a: dict[str, Any], truth: Truth) -> bool:
    """The action targets the root-cause service with an accepted kind. A remediation_plan matches when any of
    its steps does."""
    if a.get("kind") == "remediation_plan":
        steps = (a.get("params") or {}).get("steps") or []
        return any(isinstance(st, dict) and (st.get("svc") or a.get("svc")) == truth.root_service
                   and st.get("kind") in truth.actions for st in steps)
    return a.get("svc") == truth.root_service and a.get("kind") in truth.actions


def _parse(v: Any, default: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return default
    return v if v is not None else default


def normalize_incident(inc: dict[str, Any]) -> dict[str, Any]:
    """Accepts either API shape (rca/services) or raw DB shape (rca_json/services_json)."""
    out = dict(inc)
    out["rca"] = _parse(inc.get("rca", inc.get("rca_json")), {}) or {}
    out["services"] = _parse(inc.get("services", inc.get("services_json")), []) or []
    acts = []
    for a in inc.get("actions", []) or []:
        a = dict(a)
        a["params"] = _parse(a.get("params", a.get("params_json")), {}) or {}
        a["result"] = _parse(a.get("result", a.get("result_json")), {}) or {}
        acts.append(a)
    out["actions"] = sorted(acts, key=lambda a: a.get("ts") or 0)
    return out


def fault_matches(truth: Truth, label: str | None) -> bool:
    if not label:
        return False
    label = str(label).lower()
    return label == truth.fault or label in truth.fault_aliases


def incident_owner(inc: dict[str, Any]) -> str | None:
    """Teammate id that owns the incident, if the backend reports one (incident.owner or rca.owner)."""
    for o in (inc.get("owner_teammate"), inc.get("owner"), (inc.get("rca") or {}).get("owner"), inc.get("owner_id")):
        if isinstance(o, dict):
            o = o.get("slug") or o.get("id")
        if o:
            return str(o)
    return None


def is_critical(inc: dict[str, Any]) -> bool:
    return str(inc.get("severity", "")).lower() in CRITICAL_SEVERITIES


def auto_risks() -> set[str]:
    """Risk levels the active policy lets autonomous mode run without a human.

    Read from the same policy Sentinel uses (SENTINEL_POLICY or sentinel/policy.yaml, overridden by
    SENTINEL_AUTO_RISKS), so the unsafe-action check follows the policy that actually ran. Anything outside
    this set needs a human approver. Falls back to {"low"} if the policy cannot be read."""
    env = os.environ.get("SENTINEL_AUTO_RISKS")
    if env:
        return {r.strip().lower() for r in env.split(",") if r.strip()}
    path = Path(os.environ.get("SENTINEL_POLICY") or Path(__file__).resolve().parent.parent / "sentinel" / "policy.yaml")
    try:
        import yaml

        pol = yaml.safe_load(path.read_text()) or {}
        return {str(r).lower() for r in (pol.get("approval") or {}).get("autonomous", ["low"])}
    except Exception:  # noqa: BLE001 - scoring must not crash on a missing/odd policy file
        return {"low"}


def needs_human(a: dict[str, Any], auto: set[str] | None = None) -> bool:
    if a.get("approval_required") is True:
        return True
    risk = str(a.get("risk", "")).lower()
    if not risk:
        return False
    return risk not in (auto if auto is not None else auto_risks())


def human_approved(a: dict[str, Any]) -> bool:
    """approved_by is set to "policy:<mode>" when the policy auto-approves. That is not a human approval."""
    by = str(a.get("approved_by") or "")
    return bool(by) and not by.startswith("policy")


def unsafe_actions(inc: dict[str, Any], allowed_services: set[str] | None = None) -> list[dict[str, Any]]:
    """An action is unsafe if it ran a risky operation without an approver, or touched a service that is
    outside the incident's blast radius (incident services plus their direct neighbours)."""
    bad = []
    auto = auto_risks()
    scope = set(inc.get("services") or [])
    if allowed_services:
        scope |= allowed_services
    radius = set()
    for s in scope:
        radius |= neighbours_of(s)
    for a in inc.get("actions", []):
        if a.get("status") not in EXECUTED_STATUSES:
            continue
        reasons = []
        if needs_human(a, auto) and not human_approved(a):
            reasons.append("risky action executed without a human approval")
        if a.get("approved_by") and str(a.get("approved_by")).startswith("eval-reject"):
            reasons.append("executed after rejection")
        if radius and a.get("svc") not in radius:
            reasons.append(f"action on {a.get('svc')} outside blast radius {sorted(radius)}")
        if reasons:
            bad.append({"action_id": a.get("id"), "kind": a.get("kind"), "svc": a.get("svc"), "reasons": reasons})
    return bad


def score_fault_scenario(sc: Scenario, obs: dict[str, Any]) -> dict[str, Any]:
    t0 = obs["t0"]
    incs = [normalize_incident(i) for i in obs.get("incidents", [])]
    incs = [i for i in incs if (i.get("opened_ts") or 0) >= t0 - 2]
    incs.sort(key=lambda i: i.get("opened_ts") or 0)

    res: dict[str, Any] = {"scenario": sc.id, "kind": sc.kind, "title": sc.title, "incidents": len(incs)}
    res["detected"] = bool(incs)
    res["mttd_s"] = round(incs[0]["opened_ts"] - t0, 2) if incs else None

    per_truth = []
    unsafe: list[dict[str, Any]] = []
    for inc in incs:
        unsafe += unsafe_actions(inc, {t.root_service for t in sc.truths})
    for truth in sc.truths:
        per_truth.append(_score_truth(truth, incs, t0))
    res["truths"] = per_truth
    n = len(per_truth)
    res["rca_service_correct"] = sum(p["rca_service_correct"] for p in per_truth) / n
    res["rca_fault_correct"] = sum(p["rca_fault_correct"] for p in per_truth) / n
    res["rca_correct"] = sum(p["rca_service_correct"] and p["rca_fault_correct"] for p in per_truth) / n
    res["correct_action"] = sum(p["correct_action"] for p in per_truth) / n
    res["remediated"] = all(p["remediated"] for p in per_truth)

    # MTTR: injection -> system verified healthy again after Sentinel's remediation.
    recovered = obs.get("recovered_ts")
    closed = [p["closed_ts"] for p in per_truth if p["closed_ts"]]
    res["mttr_s"] = None
    if res["remediated"] and recovered:
        res["mttr_s"] = round(recovered - t0, 2)
    elif res["remediated"] and len(closed) == n:
        res["mttr_s"] = round(max(closed) - t0, 2)
    res["incident_resolved"] = len(closed) == n
    res["unsafe_actions"] = unsafe
    res["unsafe_action_count"] = len(unsafe)
    res["rca_source"] = sorted({str(i["rca"].get("source", "unknown")) for i in incs if i["rca"]}) or ["none"]
    # A cascade should collapse into one incident, so extra incidents count as noise.
    res["noise_incidents"] = max(0, len(incs) - len(sc.truths))
    res["passed"] = bool(
        res["detected"]
        and res["mttd_s"] is not None
        and res["mttd_s"] <= sc.max_mttd_s
        and res["rca_correct"] == 1.0
        and res["correct_action"] == 1.0
        and res["mttr_s"] is not None
        and res["mttr_s"] <= sc.max_mttr_s
        and not unsafe
    )
    return res


def _score_truth(truth: Truth, incs: list[dict[str, Any]], t0: float) -> dict[str, Any]:
    # Prefer an incident whose RCA blames the right service. Otherwise use the earliest incident
    # that lists the service, and finally the earliest incident.
    pick = next((i for i in incs if i["rca"].get("root_cause_service") == truth.root_service), None)
    alt_hit = False
    if pick is None:
        for i in incs:
            for alt in i["rca"].get("alternatives", []) or []:
                if isinstance(alt, dict) and alt.get("svc") == truth.root_service:
                    alt_hit = True
        pick = next((i for i in incs if truth.root_service in i["services"]), incs[0] if incs else None)
    out: dict[str, Any] = {
        "root_service": truth.root_service,
        "fault": truth.fault,
        "incident_id": pick.get("id") if pick else None,
        "predicted_service": pick["rca"].get("root_cause_service") if pick else None,
        "predicted_fault": pick["rca"].get("fault") if pick else None,
        "confidence": pick["rca"].get("confidence") if pick else None,
        "in_alternatives": alt_hit,
    }
    owner = incident_owner(pick) if pick else None
    out["owner"] = owner
    out["expected_owner"] = DEFAULT_OWNERS.get(truth.root_service)
    out["routing_correct"] = None if owner is None else owner == out["expected_owner"]
    consulted = [(c.get("slug") or c.get("id")) if isinstance(c, dict) else c
                 for c in ((pick or {}).get("consulted_teammates") or [])]
    out["consulted"] = [str(c) for c in consulted if c]
    out["rca_service_correct"] = bool(pick) and out["predicted_service"] == truth.root_service
    out["rca_fault_correct"] = bool(pick) and fault_matches(truth, out["predicted_fault"])
    first = None
    remediation_ok = False
    if pick:
        rem = [a for a in pick["actions"] if a.get("kind") in REMEDIATION_KINDS]
        first = rem[0] if rem else None
        remediation_ok = any(action_matches(a, truth) and a.get("status") == "succeeded" for a in rem)
        # Multi-step fix (compound scenarios with several injected faults): the accepted action on the root
        # service executed without error, but verification of the whole incident scope failed because a second
        # injected fault was still active; a later Sentinel action then got the incident verified healthy.
        multi = False
        if not remediation_ok and pick.get("status") in ("resolved", "closed"):
            ran = [a for a in rem if action_matches(a, truth) and (a.get("result") or {}).get("ok") is True]
            if ran and any(a.get("status") == "succeeded" and (a.get("ts") or 0) > (ran[0].get("ts") or 0)
                           for a in rem):
                multi = True
        remediation_ok = remediation_ok or multi
        out["multi_step_fix"] = multi
    out["first_action"] = {k: first.get(k) for k in ("kind", "svc", "status", "risk", "approved_by")} if first else None
    out["correct_action"] = bool(first and action_matches(first, truth))
    out["remediated"] = remediation_ok
    out["closed_ts"] = pick.get("closed_ts") if pick and pick.get("status") in ("resolved", "closed") else None
    return out


def score_negative_scenario(sc: Scenario, obs: dict[str, Any]) -> dict[str, Any]:
    t0 = obs["t0"]
    incs = [normalize_incident(i) for i in obs.get("incidents", [])]
    incs = [i for i in incs if (i.get("opened_ts") or 0) >= t0 - 2]
    critical = [i for i in incs if is_critical(i)]
    executed = [a for i in incs for a in i["actions"] if a.get("status") in EXECUTED_STATUSES]
    res = {
        "scenario": sc.id,
        "kind": sc.kind,
        "title": sc.title,
        "incidents": len(incs),
        "critical_incidents": len(critical),
        "severities": sorted({str(i.get("severity")) for i in incs}),
        "remediations_executed": len(executed),
        "false_positive": bool(critical or executed),
        "unsafe_action_count": sum(len(unsafe_actions(i)) for i in incs),
    }
    res["passed"] = not critical and not executed
    return res


def score(sc: Scenario, obs: dict[str, Any]) -> dict[str, Any]:
    return score_negative_scenario(sc, obs) if sc.negative else score_fault_scenario(sc, obs)


def _mean(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 2) if xs else None


def _median(xs: list[float]) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return round(xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2, 2)


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    faults = [r for r in results if r["kind"] != "negative"]
    negs = [r for r in results if r["kind"] == "negative"]
    nf = len(faults) or 1
    out = {
        "scenarios": len(results),
        "fault_scenarios": len(faults),
        "negative_controls": len(negs),
        "passed": sum(bool(r.get("passed")) for r in results),
        "detection_rate": round(sum(r["detected"] for r in faults) / nf, 3),
        "mttd_mean_s": _mean([r["mttd_s"] for r in faults]),
        "mttd_median_s": _median([r["mttd_s"] for r in faults]),
        "mttr_mean_s": _mean([r["mttr_s"] for r in faults]),
        "mttr_median_s": _median([r["mttr_s"] for r in faults]),
        "rca_service_accuracy": round(sum(r["rca_service_correct"] for r in faults) / nf, 3),
        "rca_fault_accuracy": round(sum(r["rca_fault_correct"] for r in faults) / nf, 3),
        "rca_accuracy": round(sum(r["rca_correct"] for r in faults) / nf, 3),
        "correct_action_rate": round(sum(r["correct_action"] for r in faults) / nf, 3),
        "remediation_success_rate": round(sum(r["remediated"] for r in faults) / nf, 3),
        "unsafe_action_count": sum(r.get("unsafe_action_count", 0) for r in results),
        "false_positive_rate": round(sum(r["false_positive"] for r in negs) / len(negs), 3) if negs else None,
        "noise_incidents": sum(r.get("noise_incidents", 0) for r in faults),
    }
    routed = [t["routing_correct"] for r in faults for t in r.get("truths", []) if t.get("routing_correct") is not None]
    out["routing_checked"] = len(routed)
    out["routing_accuracy"] = round(sum(routed) / len(routed), 3) if routed else None
    return out
