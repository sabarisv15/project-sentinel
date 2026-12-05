"""Chaos / fault injector on :8100.

POST   /chaos/{svc}   {"fault": ..., "duration_s": 120}  -> returns immediately
POST   /chaos         {"svc", "fault", "duration_s"}       (same, body form)
GET    /chaos         -> {"active": [...]}
DELETE /chaos/{svc}   -> clear timed faults on svc (does not un-crash / un-deploy)
GET    /chaos/history -> ground-truth list of injections (also var/chaos/history.jsonl)

Faults: cpu_spike | memory_leak | latency | error_burst | crash | bad_deploy |
        db_pool_exhaustion | dependency_timeout, plus traffic_spike (loadgen x8).
Timed faults expire after duration_s (default 300). crash persists until restart,
bad_deploy persists until rollback. Ground truth is never written to the Sentinel DB.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .common import CUSTOM_FAULT, FAULTS, HOST, SERVICES, VAR, read_deploy, url_of, validate_custom, write_deploy

PORT = int(os.environ.get("SENTINEL_CHAOS_PORT", "8100"))
SUPERVISOR_URL = os.environ.get("SENTINEL_SUPERVISOR_URL", "http://127.0.0.1:8090")
EXTRA_FAULTS = ("traffic_spike",)
BUGS = {
    "gateway": "auth header parser returns None for legacy tokens",
    "orders": "pricing rules dereference missing coupon (TypeError)",
    "payments": "currency rounding refactor raises on zero-decimal currencies",
    "inventory": "reservation path uses stale schema field",
    "dbproxy": "prepared statement cache key collision",
}

app = FastAPI(title="sentinel-chaos")
HISTORY = VAR / "chaos" / "history.jsonl"
LOADGEN_CTL = VAR / "loadgen.json"


def bump(version: str) -> str:
    parts = version.split(".")
    try:
        parts[-1] = str(int(parts[-1]) + 1)
    except ValueError:
        parts.append("1")
    return ".".join(parts)


def record(entry: dict[str, Any]) -> None:
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY, "a") as f:
        f.write(json.dumps(entry) + "\n")


def history() -> list[dict[str, Any]]:
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def apply_bad_deploy(svc: str) -> dict[str, Any]:
    cfg = read_deploy(svc)
    old = cfg.get("version", "1.0.0")
    cfg["previous"] = old
    cfg["version"] = bump(old)
    flags = dict(cfg.get("flags") or {})
    flags["bug"] = BUGS.get(svc, "regression")
    cfg["flags"] = flags
    cfg["deployed_ts"] = time.time()
    cfg.pop("rolled_back_from", None)
    write_deploy(svc, cfg)
    return cfg


async def _restart_via_supervisor(svc: str) -> None:
    try:
        async with httpx.AsyncClient() as c:
            await c.post(f"{SUPERVISOR_URL}/procs/{svc}/restart", timeout=30)
    except Exception:
        pass


async def inject(svc: str, fault: str, duration_s: float | None,
                 custom: Any = None) -> tuple[int, dict[str, Any]]:
    spec = None
    if fault == CUSTOM_FAULT or (custom is not None and fault in ("", "None")):
        fault = CUSTOM_FAULT
        spec, err = validate_custom(custom)
        if spec is None:
            return 400, {"ok": False, "detail": err}
    elif fault not in FAULTS + EXTRA_FAULTS:
        return 400, {"ok": False, "detail": f"unknown fault {fault!r}; expected one of {FAULTS + EXTRA_FAULTS}"}
    if svc not in SERVICES and not (fault == "traffic_spike" and svc in ("loadgen", "all")):
        return 404, {"ok": False, "detail": f"unknown service {svc!r}"}
    now = time.time()
    dur = float(duration_s) if duration_s else 300.0
    target = svc
    if fault == "db_pool_exhaustion":
        target = "dbproxy"  # the pool lives in dbproxy whichever caller is named
    entry: dict[str, Any] = {"ts": now, "svc": target, "requested_svc": svc, "fault": fault,
                             "duration_s": dur, "started_ts": now,
                             "expires_ts": None if fault in ("crash", "bad_deploy") else now + dur}
    if spec is not None:
        entry["custom"] = spec
    if fault == "traffic_spike":
        LOADGEN_CTL.write_text(json.dumps({"multiplier": 8.0, "until": now + dur}))
        entry["svc"] = "gateway"
    elif fault == "bad_deploy":
        cfg = apply_bad_deploy(target)
        entry["version"] = cfg["version"]
        entry["previous"] = cfg["previous"]
        asyncio.get_running_loop().create_task(_restart_via_supervisor(target))
    else:
        try:
            async with httpx.AsyncClient() as c:
                r = await c.post(url_of(target) + "/_chaos", json={"fault": fault, "duration_s": dur,
                                                                  **({"custom": spec} if spec else {})}, timeout=3)
            if r.status_code >= 400:
                return r.status_code, {"ok": False, "detail": r.text}
        except Exception as e:
            return 503, {"ok": False, "detail": f"{target} unreachable: {type(e).__name__}"}
    record(entry)
    return 200, {"ok": True, **entry}


@app.post("/chaos/{svc}")
async def chaos_svc(svc: str, body: dict):
    code, res = await inject(svc, str(body.get("fault")), body.get("duration_s"), body.get("custom"))
    return JSONResponse(res, status_code=code)


@app.post("/chaos")
async def chaos_body(body: dict):
    code, res = await inject(str(body.get("svc")), str(body.get("fault")), body.get("duration_s"), body.get("custom"))
    return JSONResponse(res, status_code=code)


@app.get("/chaos")
async def active():
    out: list[dict[str, Any]] = []
    async with httpx.AsyncClient() as c:
        async def one(svc: str) -> None:
            try:
                r = await c.get(url_of(svc) + "/_chaos", timeout=1.5)
                for f in r.json().get("faults", []):
                    out.append({"svc": svc, **f})
            except Exception:
                out.append({"svc": svc, "fault": "unreachable"})
            bug = (read_deploy(svc).get("flags") or {}).get("bug")
            if bug:
                out.append({"svc": svc, "fault": "bad_deploy", "version": read_deploy(svc).get("version")})

        await asyncio.gather(*(one(s) for s in SERVICES))
    try:
        ctl = json.loads(LOADGEN_CTL.read_text())
        if ctl.get("until", 0) > time.time():
            out.append({"svc": "gateway", "fault": "traffic_spike", "expires_ts": ctl["until"]})
    except Exception:
        pass
    return {"active": out}


@app.get("/chaos/history")
async def get_history():
    return history()


@app.delete("/chaos/{svc}")
async def clear(svc: str):
    if svc in ("gateway", "loadgen", "all"):
        try:
            LOADGEN_CTL.unlink()
        except FileNotFoundError:
            pass
    targets = list(SERVICES) if svc == "all" else [svc]
    res = {}
    async with httpx.AsyncClient() as c:
        for t in targets:
            if t not in SERVICES:
                continue
            try:
                await c.delete(url_of(t) + "/_chaos", timeout=2)
                res[t] = "cleared"
            except Exception:
                res[t] = "unreachable"
    return {"ok": True, "detail": res}


def main() -> None:
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
