"""`make demo [FAULT=db_pool_exhaustion SVC=dbproxy]`: inject a fault and watch Sentinel self-heal.

Needs `make dev` running. Prints service health and the incident timeline as it unfolds.
"""
from __future__ import annotations

import os
import sys
import time

import httpx

API = os.environ.get("SENTINEL_API", f"http://127.0.0.1:{os.environ.get('SENTINEL_API_PORT', '8000')}")
CHAOS = os.environ.get("SENTINEL_CHAOS_URL", "http://127.0.0.1:8100")
DEFAULT_SVC = {"db_pool_exhaustion": "dbproxy", "bad_deploy": "orders", "memory_leak": "payments",
               "cpu_spike": "inventory", "crash": "inventory", "latency": "payments", "error_burst": "inventory",
               "dependency_timeout": "orders", "traffic_spike": "gateway"}


def main(argv: list[str]) -> int:
    fault = argv[0] if argv else "db_pool_exhaustion"
    svc = argv[1] if len(argv) > 1 and argv[1] else DEFAULT_SVC.get(fault, "orders")
    duration = float(os.environ.get("DURATION", "180"))
    watch_s = float(os.environ.get("WATCH_S", "240"))
    c = httpx.Client(timeout=10)
    print(f"==> injecting {fault} into {svc} for {duration:.0f}s")
    try:
        r = c.post(f"{API}/api/chaos", json={"svc": svc, "fault": fault, "duration_s": duration})
        r.raise_for_status()
    except Exception:
        r = c.post(f"{CHAOS}/chaos/{svc}", json={"fault": fault, "duration_s": duration})
    print("   ", r.json())
    t0 = time.time()
    seen: set[tuple] = set()
    inc_id = None
    while time.time() - t0 < watch_s:
        try:
            ov = c.get(f"{API}/api/overview").json()
            line = "  ".join(f"{s['name']}:{s['status']}/{s.get('latency_p95_ms') or 0:.0f}ms/"
                             f"{(s.get('error_rate') or 0) * 100:.0f}%" for s in ov.get("services", []))
            print(f"[{time.time() - t0:5.0f}s] {line}")
            incs = c.get(f"{API}/api/incidents").json()
            if incs:
                inc = max(incs, key=lambda i: i.get("opened_ts") or 0)
                if (inc.get("opened_ts") or 0) >= t0 - 5:
                    inc_id = inc["id"]
            if inc_id is not None:
                d = c.get(f"{API}/api/incidents/{inc_id}").json()
                for ev in d.get("timeline", []):
                    k = (ev.get("ts"), ev.get("kind"), ev.get("text"))
                    if k not in seen:
                        seen.add(k)
                        print(f"        {ev.get('actor', '?'):>12} | {ev.get('kind', ''):<10} | {ev.get('text', '')}")
                if d.get("status") in ("resolved", "closed"):
                    print(f"==> incident {inc_id} {d['status']} in {time.time() - t0:.0f}s")
                    try:
                        print(c.get(f"{API}/api/report/{inc_id}").text[:3000])
                    except Exception:
                        pass
                    return 0
        except Exception as e:
            print(f"[{time.time() - t0:5.0f}s] api not reachable yet ({type(e).__name__}); is `make dev` running?")
        time.sleep(3)
    print("==> watch window ended")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
