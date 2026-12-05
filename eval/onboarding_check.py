"""Live check of teammate onboarding: goal -> interview -> confirm -> the new teammate is on duty.

Usage: python -m eval.onboarding_check [--api URL] [--goal "..."] [--out eval/cloud/onboarding.json] [--keep]
Answers every question with its first suggestion ("accept" where offered), then confirms, then reads the
teammate back from GET /api/teammates. Unless --keep is given, the test teammate is deleted afterwards.
Mutating calls send X-Sentinel-Token from SENTINEL_ADMIN_TOKEN when it is set.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import httpx


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default=os.environ.get("SENTINEL_API", "http://127.0.0.1:8000"))
    ap.add_argument("--goal", default="Keep checkout payments fast and error-free; page me before any rollback")
    ap.add_argument("--name", default="Eval Checkout Watch")
    ap.add_argument("--out", default="")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)
    tok = os.environ.get("SENTINEL_ADMIN_TOKEN", "")
    c = httpx.Client(timeout=60, headers={"X-Sentinel-Token": tok} if tok else None)
    api = args.api.rstrip("/")
    t0 = time.time()
    steps = []
    s = c.post(f"{api}/api/teammates/onboard", json={"goal": args.goal, "name": args.name})
    s.raise_for_status()
    sess = s.json()
    sid = sess["sid"]
    steps.append({"step": "start", "inferred": sess.get("inferred"), "questions": [q["id"] for q in sess.get("questions") or []]})
    for _ in range(12):
        if sess.get("done"):
            break
        for q in sess.get("questions") or []:
            sugg = q.get("suggestions") or ["accept"]
            ans = "accept" if "accept" in sugg else sugg[0]
            r = c.post(f"{api}/api/teammates/onboard/{sid}/answer", json={"question_id": q["id"], "answer": ans})
            r.raise_for_status()
            sess = r.json()
            steps.append({"step": "answer", "question": q["id"], "answer": ans})
    r = c.post(f"{api}/api/teammates/onboard/{sid}/confirm")
    r.raise_for_status()
    conf = r.json()
    tm = conf.get("teammate") or conf
    tid = tm.get("id") if isinstance(tm, dict) else None
    roster = c.get(f"{api}/api/teammates").json()
    roster = roster.get("teammates", roster) if isinstance(roster, dict) else roster
    mine = next((t for t in roster if t.get("id") == tid or t.get("name") == args.name), None)
    out = {
        "api": api, "goal": args.goal, "elapsed_s": round(time.time() - t0, 1), "questions_answered": len(steps) - 1,
        "llm_used": sess.get("llm_used"), "scope": (mine or {}).get("scope"), "status": (mine or {}).get("status"),
        "on_duty": bool(mine) and (mine.get("status") == "on_duty"), "teammate_id": tid, "steps": steps,
    }
    if mine and not args.keep and tid is not None:
        d = c.delete(f"{api}/api/teammates/{tid}")
        out["cleanup_deleted"] = d.status_code < 300
    print(json.dumps(out, indent=1))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(out, indent=1))
    return 0 if out["on_duty"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
