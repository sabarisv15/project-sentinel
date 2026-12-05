"""Open-loop load generator for the demo app (steady + diurnal-ish + noise).

Env: SENTINEL_LOAD_RPS (base rps, default 8), SENTINEL_LOAD_PERIOD_S (diurnal period, default 600).
A spike multiplier is read from var/loadgen.json {"multiplier": 8, "until": <epoch>} (written by chaos
`traffic_spike`).
Run: python -m services.loadgen
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import time

import httpx

from .common import VAR, url_of

BASE_RPS = float(os.environ.get("SENTINEL_LOAD_RPS", "8"))
PERIOD_S = float(os.environ.get("SENTINEL_LOAD_PERIOD_S", "600"))
MAX_INFLIGHT = int(os.environ.get("SENTINEL_LOAD_MAX_INFLIGHT", "400"))
CTL = VAR / "loadgen.json"


def multiplier(now: float) -> float:
    try:
        ctl = json.loads(CTL.read_text())
        if float(ctl.get("until", 0)) > now:
            return float(ctl.get("multiplier", 1.0))
    except Exception:
        pass
    return 1.0


def target_rps(now: float, base: float = BASE_RPS, period: float = PERIOD_S) -> float:
    diurnal = 1.0 + 0.35 * math.sin(2 * math.pi * now / period)
    return max(0.5, base * diurnal * multiplier(now))


def pick_request() -> tuple[str, str, dict | None]:
    r = random.random()
    if r < 0.55:
        return "POST", "/api/checkout", {"sku": f"sku-{random.randint(0, 7):03d}", "qty": random.randint(1, 3)}
    if r < 0.9:
        return "GET", "/api/catalog", None
    return "GET", f"/api/orders/{random.getrandbits(40):010x}", None


async def run() -> None:
    base = url_of("gateway")
    inflight = 0
    limits = httpx.Limits(max_connections=MAX_INFLIGHT, max_keepalive_connections=100)
    async with httpx.AsyncClient(limits=limits, timeout=10.0) as client:
        async def one() -> None:
            nonlocal inflight
            inflight += 1
            m, p, body = pick_request()
            try:
                await client.request(m, base + p, json=body)
            except Exception:
                pass
            finally:
                inflight -= 1

        tick = 0.1
        while True:
            now = time.time()
            lam = target_rps(now) * tick
            n = 0  # Poisson arrivals in this tick
            L, k, pr = math.exp(-lam), 0, 1.0
            while True:
                pr *= random.random()
                if pr <= L:
                    break
                k += 1
            n = k
            for _ in range(n):
                if inflight < MAX_INFLIGHT:
                    asyncio.get_running_loop().create_task(one())
            await asyncio.sleep(tick)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
