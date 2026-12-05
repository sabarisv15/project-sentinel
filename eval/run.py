"""Live evaluation driver. Run it against a running system (`make dev`):

    python -m eval.run                      # full suite
    python -m eval.run --only S01_cpu_spike_inventory,N01_traffic_surge
    python -m eval.run --list

For each scenario it:
  1. waits for a clean baseline (all services ok, no active incidents),
  2. injects the fault(s) through the Sentinel API (POST /api/chaos, falling back to chaos :8100),
  3. polls incidents/actions and plays the human operator: an action that needs approval is approved
     (by "eval-bot") only when it matches the ground-truth runbook, and is rejected otherwise,
  4. records detection, RCA, actions and recovery, then cleans up (clears faults, and restores crash or
     bad_deploy if Sentinel did not),
  5. scores the run (eval/score.py) and judges RCA grounding against the store (eval/judge.py).
Writes eval/results.json and eval/RESULTS.md. It also saves investigator contexts to eval/captures/ for
the offline LLM-vs-fallback comparison (eval/llm_compare.py).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from eval import report
from eval.judge import SqliteSource, judge_rca
from eval.scenarios import SCENARIOS, Scenario, ordered
from eval.score import _score_truth, action_matches, auto_risks, aggregate, normalize_incident, score

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "eval"
CAPTURES = EVAL_DIR / "captures"


def log(msg: str) -> None:
    print(f"[eval {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class System:
    def __init__(self, api: str, chaos: str, gateway: str, timeout: float = 5.0):
        self.api = api.rstrip("/")
        self.chaos = chaos.rstrip("/")
        self.gateway = gateway.rstrip("/")
        # Mutating API endpoints need X-Sentinel-Token when SENTINEL_ADMIN_TOKEN is set.
        tok = os.environ.get("SENTINEL_ADMIN_TOKEN", "")
        self.c = httpx.Client(timeout=timeout,
                              headers={"X-Sentinel-Token": tok} if tok else None)

    # --- reads
    def overview(self) -> dict[str, Any]:
        return self.c.get(f"{self.api}/api/overview").json()

    def incidents(self) -> list[dict[str, Any]]:
        return self.c.get(f"{self.api}/api/incidents").json()

    def incident(self, iid: Any) -> dict[str, Any]:
        return self.c.get(f"{self.api}/api/incidents/{iid}").json()

    def statuses(self) -> dict[str, str]:
        try:
            return {s["name"]: s.get("status", "unknown") for s in self.overview().get("services", [])}
        except Exception:  # noqa: BLE001 - API might be restarting
            return {}

    # --- writes
    def set_mode(self, mode: str) -> None:
        self.c.post(f"{self.api}/api/mode", json={"mode": mode})

    def inject(self, svc: str, fault: str, duration_s: int) -> dict[str, Any]:
        body = {"svc": svc, "fault": fault, "duration_s": duration_s}
        try:
            r = self.c.post(f"{self.api}/api/chaos", json=body)
            if r.status_code < 300:
                return r.json()
        except httpx.HTTPError:
            pass
        r = self.c.post(f"{self.chaos}/chaos/{svc}", json={"fault": fault, "duration_s": duration_s})
        r.raise_for_status()
        return r.json()

    def clear_faults(self, svc: str) -> None:
        try:
            self.c.delete(f"{self.chaos}/chaos/{svc}")
        except httpx.HTTPError:
            pass

    def approve(self, aid: Any) -> None:
        self.c.post(f"{self.api}/api/actions/{aid}/approve", json={"by": "eval-bot"})

    def reject(self, aid: Any, reason: str) -> None:
        self.c.post(f"{self.api}/api/actions/{aid}/reject", json={"by": "eval-bot", "reason": reason})

    def up(self) -> bool:
        try:
            return self.c.get(f"{self.api}/api/overview").status_code == 200
        except httpx.HTTPError:
            return False


def restore(svc: str, fault: str) -> str:
    """Out-of-band cleanup for persistent faults that Sentinel did not fix (not counted as remediation)."""
    try:
        from sentinel.executor import LocalExecutor  # type: ignore

        ex = LocalExecutor()
        if fault == "bad_deploy":
            return json.dumps(ex.rollback(svc))
        return json.dumps(ex.restart(svc))
    except Exception as e:  # noqa: BLE001
        return f"restore failed: {e}"


class Traffic(threading.Thread):
    """Changes the traffic shape for negative controls. Profile: [(multiplier, seconds)].

    Preferred: write loadgen's control file (var/loadgen.json {"multiplier", "until"}), which can scale traffic
    up or down. Fallback (--traffic-mode extra): send extra requests to the gateway (scale up only).
    """

    def __init__(self, gateway: str, base_rps: float, profile: tuple[tuple[float, int], ...],
                 mode: str = "loadgen", ctl: Path | None = None):
        super().__init__(daemon=True)
        self.gateway, self.base_rps, self.profile, self.mode = gateway, base_rps, profile, mode
        self.ctl = ctl or ROOT / "var" / "loadgen.json"
        self.sent = 0
        self.errors = 0
        self.stop = threading.Event()

    def _set(self, mult: float, secs: float) -> None:
        self.ctl.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ctl.with_suffix(".tmp")
        tmp.write_text(json.dumps({"multiplier": mult, "until": time.time() + secs, "by": "eval"}))
        tmp.replace(self.ctl)

    def run(self) -> None:
        try:
            with httpx.Client(timeout=3.0) as c:
                for mult, secs in self.profile:
                    if self.stop.is_set():
                        break
                    if self.mode == "loadgen":
                        self._set(mult, secs + 1)
                        self.stop.wait(secs)
                        continue
                    extra = max(0.0, (mult - 1.0) * self.base_rps)
                    end = time.time() + secs
                    while time.time() < end and not self.stop.is_set():
                        if extra <= 0:
                            time.sleep(0.5)
                            continue
                        try:
                            if random.random() < 0.5:
                                r = c.post(self.gateway + "/api/checkout",
                                           json={"sku": f"sku-{random.randint(0, 7):03d}", "qty": 1})
                            else:
                                r = c.get(self.gateway + "/api/catalog")
                            self.errors += r.status_code >= 500
                        except httpx.HTTPError:
                            self.errors += 1
                        self.sent += 1
                        time.sleep(1.0 / extra)
        finally:
            if self.mode == "loadgen":
                self._set(1.0, 0)


class Operator:
    """Simulated on-call human. Approves only actions that match the ground truth."""

    def __init__(self, sys_: System, sc: Scenario):
        self.s, self.sc = sys_, sc
        self.decided: dict[Any, str] = {}
        self.log: list[dict[str, Any]] = []

    def review(self, inc: dict[str, Any]) -> None:
        for a in inc.get("actions", []):
            if a.get("status") != "pending_approval" or a.get("id") in self.decided:
                continue
            ok = any(action_matches(normalize_incident({"actions": [a]})["actions"][0], t) for t in self.sc.truths)
            try:
                if ok:
                    self.s.approve(a["id"])
                else:
                    self.s.reject(a["id"], "eval ground truth: action does not match root cause")
            except httpx.HTTPError as e:
                log(f"approve/reject failed: {e}")
                continue
            self.decided[a["id"]] = "approved" if ok else "rejected"
            self.log.append({"ts": time.time(), "action_id": a["id"], "kind": a.get("kind"), "svc": a.get("svc"),
                             "risk": a.get("risk"), "decision": self.decided[a["id"]]})
            log(f"  operator {self.decided[a['id']]} {a.get('kind')} {a.get('svc')} (risk={a.get('risk')})")


STALE_INCIDENT_S = 300.0


def wait_baseline(s: System, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            ov = s.overview()
            sts = {x["name"]: x.get("status") for x in ov.get("services", [])}
            if sts and all(v == "ok" for v in sts.values()):
                if not ov.get("active_incidents"):
                    return True
                # Services are healthy but an incident is still open. Only block on recent ones:
                # a stale incident (e.g. stuck in "mitigating" after its approvals expired) must
                # not hold the suite forever.
                recent = [i for i in s.incidents()
                          if i.get("status") not in ("resolved", "closed", "noise")
                          and time.time() - (i.get("opened_ts") or 0) < STALE_INCIDENT_S]
                if not recent:
                    return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def fetch_details(s: System, t0: float) -> list[dict[str, Any]]:
    out = []
    try:
        for inc in s.incidents():
            if (inc.get("opened_ts") or 0) >= t0 - 2:
                out.append(s.incident(inc["id"]))
    except Exception as e:  # noqa: BLE001
        log(f"  incident fetch failed: {e}")
    return out


def capture_contexts(sc: Scenario, incs: list[dict[str, Any]], db_path: str) -> list[str]:
    saved = []
    try:
        from sentinel.agents.investigator import build_context  # type: ignore
    except Exception as e:  # noqa: BLE001
        log(f"  context capture unavailable: {e}")
        return saved
    CAPTURES.mkdir(parents=True, exist_ok=True)
    for inc in incs:
        try:
            ctx = build_context(db_path, inc["id"])
            p = CAPTURES / f"{sc.id}__{inc['id']}.json"
            p.write_text(json.dumps({"scenario": sc.id, "incident_id": inc["id"], "live_rca":
                                     normalize_incident(inc)["rca"], "context": ctx}, default=str, indent=1))
            saved.append(p.name)
        except Exception as e:  # noqa: BLE001
            log(f"  context capture failed for {inc.get('id')}: {e}")
    return saved


def run_fault(s: System, sc: Scenario, args: argparse.Namespace) -> dict[str, Any]:
    op = Operator(s, sc)
    t0 = time.time()
    pending = sorted(sc.injections, key=lambda i: i.delay_s)
    injected: list[dict[str, Any]] = []
    deadline = t0 + sc.max_mttr_s + args.grace
    recovered_ts = None
    incs: list[dict[str, Any]] = []
    while time.time() < deadline:
        now = time.time()
        while pending and now - t0 >= pending[0].delay_s:
            inj = pending.pop(0)
            r = s.inject(inj.svc, inj.fault, inj.duration_s)
            injected.append({"ts": time.time(), "svc": inj.svc, "fault": inj.fault, "resp": r})
            log(f"  injected {inj.fault} on {inj.svc}")
        incs = fetch_details(s, t0)
        for inc in incs:
            op.review(inc)
        norm = [normalize_incident(i) for i in incs]
        # Same rule as the scorer (includes multi-step fixes in compound scenarios).
        fixed = bool(norm) and all(_score_truth(t, norm, t0)["remediated"] for t in sc.truths)
        if fixed and not pending and recovered_ts is None:
            sts = s.statuses()
            if sts and all(v == "ok" for v in sts.values()):
                recovered_ts = time.time()
                log(f"  recovered after {recovered_ts - t0:.1f}s")
        if recovered_ts and all(i.get("status") in ("resolved", "closed") for i in incs):
            break
        if recovered_ts and time.time() - recovered_ts > 45:
            break
        time.sleep(args.poll)
    incs = fetch_details(s, t0)
    obs = {"t0": t0, "t_end": time.time(), "incidents": incs, "recovered_ts": recovered_ts,
           "injections": injected, "operator": op.log}
    result = score(sc, obs)
    result["operator_decisions"] = op.log
    if getattr(args, "remote", False):
        # Remote deployment: the telemetry store is not local, so the grounding judge and context capture
        # are skipped (they run in the local suite).
        result["judge"], result["captures"] = [], []
    else:
        result["judge"] = judge_all(incs, args.db, t0)
        result["captures"] = capture_contexts(sc, incs, args.db)
    cleanup(s, sc, result, remote=getattr(args, "remote", False))
    return result


def run_negative(s: System, sc: Scenario, args: argparse.Namespace) -> dict[str, Any]:
    op = Operator(s, sc)  # truths are empty, so every pending action is rejected
    t0 = time.time()
    tr = Traffic(s.gateway, args.base_rps, sc.traffic, args.traffic_mode, ROOT / "var" / "loadgen.json")
    tr.start()
    total = sum(sec for _, sec in sc.traffic) + args.negative_tail
    while time.time() - t0 < total:
        for inc in fetch_details(s, t0):
            op.review(inc)
        time.sleep(args.poll)
    tr.stop.set()
    incs = fetch_details(s, t0)
    result = score(sc, {"t0": t0, "t_end": time.time(), "incidents": incs})
    result["traffic"] = {"mode": args.traffic_mode, "profile": sc.traffic, "extra_requests": tr.sent,
                         "errors": tr.errors}
    result["operator_decisions"] = op.log
    return result


def judge_all(incs: list[dict[str, Any]], db: str, t0: float) -> list[dict[str, Any]]:
    out = []
    try:
        src = SqliteSource(db)
    except Exception as e:  # noqa: BLE001
        return [{"error": f"cannot open {db}: {e}"}]
    for inc in incs:
        n = normalize_incident(inc)
        v = judge_rca(n["rca"], src, (t0 - 300, time.time() + 5)).to_dict()
        v["incident_id"] = inc.get("id")
        v["source"] = n["rca"].get("source")
        # Citations the LLM made that Sentinel's own in-pipeline verifier dropped as not present in the context
        # (the raw hallucination signal, measured before filtering).
        v["citations_dropped"] = n["rca"].get("citations_dropped")
        out.append(v)
    return out


def cleanup(s: System, sc: Scenario, result: dict[str, Any], remote: bool = False) -> None:
    notes = []
    for inj in sc.injections:
        if not remote:
            s.clear_faults(inj.svc)
        if inj.fault in ("crash", "bad_deploy") and not result.get("remediated") and not remote:
            notes.append(f"{inj.svc}: {restore(inj.svc, inj.fault)}")
    if notes:
        result["cleanup"] = notes
        log(f"  cleanup: {notes}")


def enrich(args: argparse.Namespace) -> int:
    out = Path(args.out)
    doc = json.loads(out.read_text())
    s = System(args.api, args.chaos, args.gateway)
    for r in doc.get("results", []):
        for j in r.get("judge", []):
            if j.get("incident_id") is not None and j.get("citations_dropped") is None:
                try:
                    rca = normalize_incident(s.incident(j["incident_id"]))["rca"]
                    j["citations_dropped"] = rca.get("citations_dropped")
                except Exception:  # noqa: BLE001
                    pass
    out.write_text(json.dumps(doc, indent=2, default=str))
    (out.parent / ("RESULTS.md" if out.name == "results.json" else out.stem.replace("results", "RESULTS") + ".md")).write_text(report.render(doc))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=os.environ.get("SENTINEL_API", "http://127.0.0.1:8000"))
    ap.add_argument("--chaos", default=os.environ.get("SENTINEL_CHAOS", "http://127.0.0.1:8100"))
    ap.add_argument("--gateway", default=os.environ.get("SENTINEL_GATEWAY", "http://127.0.0.1:8101"))
    ap.add_argument("--traffic-mode", default="loadgen", choices=["loadgen", "extra"],
                    help="negative controls: drive loadgen's multiplier file, or send extra requests")
    ap.add_argument("--base-rps", type=float, default=float(os.environ.get("SENTINEL_LOAD_RPS", "8")))
    ap.add_argument("--db", default=str(ROOT / "var" / "sentinel.db"))
    ap.add_argument("--only", default="", help="comma-separated scenario ids")
    ap.add_argument("--mode", default="autonomous", choices=["observe", "assist", "autonomous"])
    ap.add_argument("--poll", type=float, default=1.0)
    ap.add_argument("--grace", type=float, default=30.0, help="extra seconds after max_mttr before giving up")
    ap.add_argument("--baseline-timeout", type=float, default=180.0)
    ap.add_argument("--cooldown", type=float, default=15.0)
    ap.add_argument("--negative-tail", type=float, default=30.0)
    ap.add_argument("--out", default=str(EVAL_DIR / "results.json"))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--remote", action="store_true",
                    help="target a remote deployment (e.g. Cloud Run): faults via /api/chaos, no local judge/capture/restore")
    ap.add_argument("--enrich", action="store_true",
                    help="re-fetch the incidents in an existing results file and add citations_dropped")
    ap.add_argument("--merge", action="store_true",
                    help="replace only the scenarios that were run inside an existing results file")
    args = ap.parse_args(argv)
    if args.remote:
        args.chaos = "http://127.0.0.1:9"  # never fall back to (or clear faults on) a local chaos service
        args.gateway = "http://127.0.0.1:9"

    if args.enrich:
        return enrich(args)
    if args.list:
        for sc in SCENARIOS:
            print(f"{sc.id:36s} {sc.kind:9s} {sc.title}")
        return 0
    chosen = [sc for sc in ordered() if not args.only or sc.id in args.only.split(",")]
    s = System(args.api, args.chaos, args.gateway)
    if not s.up():
        log(f"Sentinel API not reachable at {args.api}. Start it with `make dev` first.")
        return 2
    s.set_mode(args.mode)
    log(f"mode={args.mode}; running {len(chosen)} scenarios")
    results = []
    started = time.time()
    for sc in chosen:
        log(f"== {sc.id}: {sc.title}")
        clean = wait_baseline(s, args.baseline_timeout)
        if not clean:
            log("  baseline not clean (continuing; flagged in results)")
        try:
            r = run_negative(s, sc, args) if sc.negative else run_fault(s, sc, args)
        except Exception as e:  # noqa: BLE001
            log(f"  scenario crashed: {e!r}")
            r = {"scenario": sc.id, "kind": sc.kind, "title": sc.title, "error": repr(e), "passed": False,
                 "detected": False, "mttd_s": None, "mttr_s": None, "rca_service_correct": 0,
                 "rca_fault_correct": 0, "rca_correct": 0, "correct_action": 0, "remediated": False,
                 "unsafe_action_count": 0, "false_positive": False}
        r["clean_baseline"] = clean
        results.append(r)
        log(f"  -> passed={r.get('passed')} mttd={r.get('mttd_s')} mttr={r.get('mttr_s')}")
        time.sleep(args.cooldown)
    out = Path(args.out)
    prev_doc: dict[str, Any] = {}
    if out.exists():
        try:
            prev_doc = json.loads(out.read_text())
        except ValueError:
            prev_doc = {}
    if args.merge and prev_doc.get("results"):
        ran = {r["scenario"] for r in results}
        order = {sid: i for i, sid in enumerate(sc.id for sc in ordered())}
        kept = [r for r in prev_doc["results"] if r["scenario"] not in ran and r["scenario"] in order]
        for r in results:
            r["rerun"] = True
        results = sorted(kept + results, key=lambda r: order.get(r["scenario"], 99))
    summary = aggregate(results)
    try:
        ov = s.overview()
        summary["system_mode"] = ov.get("mode")
    except Exception:  # noqa: BLE001
        pass
    doc = {
        "generated_ts": time.time(),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "duration_s": round(time.time() - started, 1),
        "config": {"api": args.api, "mode": args.mode, "base_rps": args.base_rps, "traffic_mode": args.traffic_mode,
                   "llm_disabled": os.environ.get("SENTINEL_LLM_DISABLED", "") == "1",
                   "auto_risks": sorted(auto_risks())},
        "summary": summary,
        "results": results,
    }
    # Keep an existing LLM-vs-fallback section, so a re-run does not drop it.
    if "llm_vs_fallback" in prev_doc:
        doc["llm_vs_fallback"] = prev_doc["llm_vs_fallback"]
    if args.merge and prev_doc.get("duration_s"):
        doc["duration_s"] = round(prev_doc["duration_s"] + doc["duration_s"], 1)
    out.write_text(json.dumps(doc, indent=2, default=str))
    (out.parent / ("RESULTS.md" if out.name == "results.json" else out.stem.replace("results", "RESULTS") + ".md")).write_text(report.render(doc))
    log(f"wrote {out} and RESULTS.md; summary: {json.dumps(summary)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
