"""Plain-language incident history and incident report files.

- :func:`window` answers "what broke between 1 and 2pm?": incidents opened (or still open) in a time window plus the
  chaos injections in it, as short plain-English lines (``sentinelctl incidents --since 13:00 --until 14:00``).
- :func:`resolution_summary` is the 2-4 sentence wrap-up posted when an incident resolves (cause, fix, MTTR).
- :func:`write_report` stores ONE full technical incident report per incident (``VAR/reports/incident-INC-<id>-report.md``),
  served at ``GET /api/incidents/{id}/report.md``.
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

FAULT_TEXT = {
    "memory_leak": "a memory leak", "bad_deploy": "a bad deploy", "db_pool_exhaustion": "database connection pool "
    "exhaustion", "cpu_spike": "a CPU spike", "dependency_timeout": "timeouts calling a dependency",
    "crash": "a crash", "error_burst": "a burst of errors", "latency": "high latency", "traffic_spike": "a traffic "
    "spike", "queue_backlog": "a queue backlog", "cache_corruption": "a corrupted cache", "unknown": "an unknown fault",
}
ACTION_TEXT = {
    "restart": "restarted {svc}", "scale": "scaled {svc} out", "rollback": "rolled back the {svc} deploy",
    "isolate": "isolated {svc}", "unisolate": "brought {svc} back", "clear_cache": "cleared the {svc} cache",
    "set_config": "changed a setting in {svc}", "toggle_feature_flag": "turned off a feature flag in {svc}",
    "resize_pool": "resized the {svc} connection pool", "shed_load": "shed load on {svc}",
    "circuit_break": "opened a circuit breaker on {svc}", "drain": "drained {svc}", "clear_queue": "cleared the "
    "{svc} queue", "traffic_shift": "shifted {svc} traffic off the canary", "remediation_plan": "ran a fix plan on {svc}",
}
_FIXED = {"Asia/Kolkata": 330, "IST": 330, "Asia/Calcutta": 330, "UTC": 0, "GMT": 0, "Z": 0}


_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(am|pm)?")


def default_tz() -> str:
    return os.environ.get("SENTINEL_TZ") or "UTC"


def get_tz(name: str | None) -> tzinfo:
    name = (name or default_tz()).strip()
    m = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2}):?(\d{2})?", name)
    if m:
        mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
        return timezone(timedelta(minutes=mins if m.group(1) == "+" else -mins), name)
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        if name in _FIXED:
            return timezone(timedelta(minutes=_FIXED[name]), name)
        raise ValueError(f"unknown time zone {name!r}")


def parse_time(s: Any, tz: tzinfo, now: float | None = None, past: bool = True) -> float:
    """'13:00', '1pm', '1:30 pm', '2026-12-06 13:00', ISO, epoch seconds, '-2h' / '90m' / '3600' (ago), 'now'.
    A bare clock time is today in ``tz`` (yesterday if that is still in the future)."""
    now = time.time() if now is None else now
    t = str(s).strip().lower()
    if t in ("", "now"):
        return now
    m = re.fullmatch(r"-?(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d)?(?:\s*ago)?", t)
    if m:
        v = float(m.group(1))
        if not m.group(2) and v > 1e9:
            return v  # epoch
        return now - v * {"s": 1, "sec": 1, None: 1, "m": 60, "min": 60, "h": 3600, "hr": 3600,
                          "d": 86400}[m.group(2)]
    m = _CLOCK.fullmatch(t)
    if m:
        h, mi, se = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
        if m.group(4) == "pm" and h < 12:
            h += 12
        if m.group(4) == "am" and h == 12:
            h = 0
        base = datetime.fromtimestamp(now, tz).replace(hour=h, minute=mi, second=se, microsecond=0)
        if past and base.timestamp() > now + 60:
            base -= timedelta(days=1)
        return base.timestamp()
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"cannot read time {s!r} (try 13:00, 1pm, 2026-12-06 13:00, -2h)")
    if d.tzinfo is None:
        d = d.replace(tzinfo=tz)
    return d.timestamp()


def clock(ts: float | None, tz: tzinfo, with_day: bool = False) -> str:
    if not ts:
        return "-"
    d = datetime.fromtimestamp(float(ts), tz)
    return d.strftime("%d %b %H:%M" if with_day else "%H:%M")


def duration(s: float | None) -> str:
    if s is None:
        return "-"
    s = int(round(s))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{s / 3600:.1f} h"


def _fix_text(acts: list[dict]) -> str:
    ok = [a for a in acts if a.get("status") == "succeeded"]
    if not ok:
        pend = [a for a in acts if a.get("status") == "pending_approval"]
        return "a fix is waiting for approval" if pend else "no fix was needed" if not acts else "the fix attempts failed"
    return " and ".join(ACTION_TEXT.get(a["kind"], a["kind"].replace("_", " ") + " on {svc}").format(svc=a["svc"])
                        for a in ok[-2:])


def digest(db, inc: dict, tz: tzinfo) -> dict:
    rca = inc.get("rca") or {}
    acts = db.list_actions(inc["id"])
    closed = inc.get("closed_ts")
    mttr = (closed - inc["opened_ts"]) if closed else None
    cause = FAULT_TEXT.get(rca.get("fault") or "", "") if rca else ""
    line = f"INC-{inc['id']} at {clock(inc['opened_ts'], tz)}: {inc['title']}."
    if cause:
        line += f" Cause: {cause} on {rca.get('root_cause_service') or '?'}."
    if inc.get("status") in ("resolved", "closed"):
        line += f" {_fix_text(acts).capitalize()}; resolved in {duration(mttr)}."
    else:
        line += f" Still {inc.get('status')}."
    return {"id": inc["id"], "title": inc["title"], "severity": inc.get("severity"), "services": inc.get("services"),
            "status": inc.get("status"), "opened": clock(inc["opened_ts"], tz, True),
            "closed": clock(closed, tz, True) if closed else None, "mttr": duration(mttr) if mttr else None,
            "cause": cause or None, "root_cause_service": rca.get("root_cause_service"),
            "fix": _fix_text(acts), "summary": line, "say": say_incident(db, inc, tz)}


def say_incident(db, inc: dict, tz: tzinfo) -> str:
    """One plain sentence for chat: no ids, severities, commands or metric names."""
    from . import plain
    at = clock(inc["opened_ts"], tz)
    what = plain.incident_line(inc)
    if inc.get("status") in ("resolved", "closed"):  # past tense for things that are over
        for a, b in ((" keeps ", " kept "), (" are hanging", " were hanging"), (" is ", " was "), (" has ", " had "),
                     (" have ", " had ")):
            what = what.replace(a, b)
    acts = [a for a in db.list_actions(inc["id"]) if a.get("status") == "succeeded"]
    did = " and ".join(dict.fromkeys(plain.ACTION_PLAIN.get(a["kind"], "fixed {svc}").format(
        svc=plain.svc_name(a["svc"])) for a in acts[-2:]))
    if inc.get("status") in ("resolved", "closed"):
        took = duration((inc.get("closed_ts") or inc["opened_ts"]) - inc["opened_ts"])
        fix = f"we {did} and it was fixed in {took}" if did else f"it recovered on its own in {took}"
        return f"At {at}, {what[0].lower() + what[1:]}; {fix}."
    pend = [a for a in db.list_actions(inc["id"]) if a.get("status") == "pending_approval"]
    return f"At {at}, {what[0].lower() + what[1:]}; " + (
        "a fix is waiting for someone's OK." if pend else "it is still being worked on.")


def chaos_in(db, since: float, until: float, tz: tzinfo) -> list[dict]:
    """Chaos tests active in the window, from the durable chaos_history table (sentinel.judge.history)."""
    from . import judge
    out = []
    for r in reversed(judge.history(db, since - 3600, until, 500)):  # oldest first; 1 h look-back for long faults
        st, dur = float(r.get("ts") or 0), float(r.get("duration_s") or 0)
        if not r.get("ok") or st > until or (dur and st + dur < since) or (not dur and st < since):
            continue
        what = FAULT_TEXT.get(r.get("fault") or "", str(r.get("fault") or "a fault").replace("_", " "))
        inc = f" (it became INC-{r['incident_id']})" if r.get("incident_id") else ""
        out.append({"at": clock(st, tz, True), "service": r.get("svc"), "fault": r.get("fault"),
                    "label": r.get("label"), "incident_id": r.get("incident_id"), "source": r.get("source"),
                    "summary": f"{clock(st, tz)}: chaos test injected {what} into {r.get('svc')}{inc}.",
                    "say": f"At {clock(st, tz)}, a practice test deliberately caused {what} in "
                           f"{_svc_plain(r.get('svc'))}."})
    return out


def window(db, since: Any = "-1h", until: Any = "now", tz_name: str | None = None, limit: int = 50) -> dict:
    tz = get_tz(tz_name)
    now = time.time()
    t0 = parse_time(since, tz, now)
    t1 = parse_time(until, tz, now, past=False)  # "until 1:30am" may be later today
    if t1 < t0 and _CLOCK.fullmatch(str(until).strip().lower()):
        t1 += 86400  # 23:00 -> 01:00 spans midnight
    if t1 < t0:
        t0, t1 = t1, t0
    if t0 <= now:
        t1 = min(t1, now)
    rows = [i for i in db.list_incidents(limit=1000)
            if i["opened_ts"] <= t1 and (i.get("closed_ts") or time.time()) >= t0]
    rows.sort(key=lambda i: i["opened_ts"])
    incs = [digest(db, i, tz) for i in rows[:limit]]
    chaos = chaos_in(db, t0, t1, tz)
    head = (f"{len(incs)} incident(s) between {clock(t0, tz, True)} and {clock(t1, tz, True)} "
            f"({getattr(tz, 'key', None) or tz_name or default_tz()})" + (f", {len(chaos)} chaos test(s)." if chaos else "."))
    return {"window": {"since": clock(t0, tz, True), "until": clock(t1, tz, True),
                       "tz": getattr(tz, "key", None) or tz_name or default_tz(), "since_ts": t0, "until_ts": t1},
            "answer": head, "say": _say_window(incs, chaos, clock(t0, tz), clock(t1, tz)),
            "incidents": incs, "chaos": chaos}


def _svc_plain(svc) -> str:
    from . import plain
    return plain.svc_name(svc)


def _say_window(incs: list[dict], chaos: list[dict], a: str, b: str) -> str:
    """The plain-English answer to "what broke between a and b" (English; the ArcMate translates if needed)."""
    n = len(incs)
    if not n:
        head = f"Nothing broke between {a} and {b}."
    else:
        head = f"{'One thing' if n == 1 else f'{n} things'} broke between {a} and {b}."
    lines = [head] + [i["say"] for i in incs[:5]] + ([f"And {n - 5} more."] if n > 5 else [])
    if chaos:
        lines.append(f"{len(chaos)} of these {'was a practice test' if len(chaos) == 1 else 'were practice tests'} "
                     "we ran on purpose." if n else
                     f"There {'was' if len(chaos) == 1 else 'were'} {len(chaos)} practice test(s), nothing real.")
    return " ".join(lines)


def resolution_summary(db, iid: int, tz_name: str | None = None) -> str:
    """2-4 plain sentences: what broke, the cause, the fix, time to resolve."""
    inc = db.get_incident(int(iid))
    if not inc:
        return ""
    d = digest(db, inc, get_tz(tz_name))
    out = [f"INC-{inc['id']} ({inc['title']}) is resolved."]
    if d["cause"]:
        out.append(f"The cause was {d['cause']} on {d['root_cause_service']}.")
    out.append(f"Fix: {d['fix']}." if d["fix"] else "")
    if d["mttr"]:
        out.append(f"Time to resolve: {d['mttr']}.")
    return " ".join(x for x in out if x)


def report_dir() -> Path:
    v = os.environ.get("SENTINEL_VAR")
    p = (Path(v) if v else Path(__file__).resolve().parent.parent / "var") / "reports"
    p.mkdir(parents=True, exist_ok=True)
    return p


def report_path(iid: int) -> Path:
    return report_dir() / f"incident-INC-{int(iid)}-report.md"


def write_report(reporter, iid: int) -> Path:
    p = report_path(iid)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(reporter.report(int(iid)), encoding="utf-8")
    tmp.replace(p)
    return p
