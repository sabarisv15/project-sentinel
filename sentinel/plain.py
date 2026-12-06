"""Plain-language chat text for ArcNave (non-engineer managers read the ArcMate chats).

Every ArcMate-authored message mirrored into chat during incident work goes through :func:`rewrite` (cheap Qwen
model, short prompt); the original text stays in the incident report and in the card's ``data.full`` ("Show more").
When the model call fails or returns jargon, a deterministic template is used instead:
"<Service> had a problem (<plain fault name>). I <plain action>. Fixed in <3 min 37 s>."
"""
from __future__ import annotations

import re
import time

FAULT_PLAIN = {
    "dependency_timeout": "calls to another service were hanging",
    "db_pool_exhaustion": "the database ran out of connections",
    "memory_leak": "memory kept growing",
    "bad_deploy": "a bad release",
    "cpu_spike": "the CPU was maxed out",
    "error_burst": "a burst of errors",
    "latency": "it got slow",
    "crash": "it crashed",
    "traffic_spike": "a sudden rush of traffic",
    "queue_backlog": "work piled up in a queue",
    "cache_corruption": "its cache went bad",
    "unknown": "an unclear fault",
}

ACTION_PLAIN = {
    "restart": "restarted {svc}", "scale": "added capacity to {svc}", "rollback": "rolled back the bad release of {svc}",
    "isolate": "took {svc} out of service", "unisolate": "brought {svc} back", "clear_cache": "cleared {svc}'s cache",
    "set_config": "adjusted {svc}'s settings", "toggle_feature_flag": "switched off a feature in {svc}",
    "resize_pool": "gave {svc} more connections", "shed_load": "eased the load on {svc}",
    "circuit_break": "paused {svc}'s calls to the failing service", "drain": "moved traffic off {svc}",
    "clear_queue": "cleared {svc}'s backlog", "traffic_shift": "moved {svc}'s traffic back to the stable version",
    "remediation_plan": "ran a fix on {svc}",
}

SERVICE_PLAIN = {"dbproxy": "the database proxy", "gateway": "the gateway", "payments": "payments",
                 "orders": "orders", "inventory": "inventory", "auth": "sign-in", "search": "search"}

DEP_PLAIN = {"dbproxy": "the database", "inventory": "the stock service"}

FINAL_PROMPT = ("Rewrite for a non-engineer manager in at most 3 short sentences: what broke, what you did, is it "
                "fixed now. No config keys, no numbers except time to fix, no jargon. Write as the ArcMate (\"I\"). "
                "Reply with the rewritten text only.")
PROGRESS_PROMPT = ("Rewrite for a non-engineer manager in at most 2 short sentences: what you found or what you are "
                   "doing now. No config keys, no numbers, no jargon, no service internals. Write as the ArcMate "
                   "(\"I\"). Reply with the rewritten text only.")

_JARGON = re.compile(r"\w+=\S|\b\w+_\w+\b|`|\bp\d\d\b|\bconfidence\b|\brps\b|\bms\b|\bINC-\d+:|\bRCA\b", re.I)
_CACHE: dict[tuple[str, str], str] = {}


def svc_name(svc: str | None) -> str:
    s = str(svc or "").strip()
    return SERVICE_PLAIN.get(s.lower(), s.replace("_", " ").replace("-", " ") or "A service")


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def dur_words(seconds: float | None) -> str:
    """Time to fix in words ("3 min 37 s", "49 s", "1 h 5 min") - "03:37" reads like a clock time."""
    if seconds is None:
        return "?"
    s = max(0, int(round(float(seconds))))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60} s" if s % 60 else f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60} min" if s % 3600 // 60 else f"{s // 3600} h"


def mmss(seconds: float | None) -> str:
    s = max(0, int(round(seconds or 0)))
    return f"{s // 60:02d}:{s % 60:02d}"


def plain_ok(text: str, max_sentences: int = 3) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 420 or _JARGON.search(t):
        return False
    return len([x for x in re.split(r"(?<=[.!?])\s+", t) if x.strip()]) <= max_sentences


def _approver(a: dict | None) -> str | None:
    """Who OK'd an action: a person's name, or None when ArcNave's policy let it run on its own (auto)."""
    by = str((a or {}).get("approved_by") or "")
    if not by or by.startswith(("policy:", "auto", "engine", "arcmate", "system")):
        return None
    return by.split(":", 1)[-1] if by.startswith(("human:", "ui:")) else by


def approval_note(a: dict | None) -> str:
    who = _approver(a)
    return f"after {who}'s OK" if who else "safe, no approval needed"


def facts(db, iid: int | None) -> dict:
    """The structured truth every plain sentence about an incident is checked against."""
    if db is None or iid is None:
        return {}
    inc = db.get_incident(int(iid)) or {}
    if not inc:
        return {}
    rca = inc.get("rca") or {}
    services = [x for x in (inc.get("services") or []) if x]
    title = str(inc.get("title") or "")
    head, _, rest = title.partition(":")
    svc = rca.get("root_cause_service") or (head.strip() if rest else (services[0] if services else ""))
    fault = str(rca.get("fault") or "") or fault_key(rest or title)
    acts = db.list_actions(int(iid)) or []
    done = [a for a in acts if a.get("status") == "succeeded"]
    last = done[-1] if done else None
    resolved = str(inc.get("status") or "") in ("resolved", "closed")
    dur = (inc.get("closed_ts") or 0) - (inc.get("opened_ts") or 0) if resolved and inc.get("closed_ts") else None
    did = [ACTION_PLAIN.get(a["kind"], "ran a fix on {svc}").format(svc=svc_name(a["svc"])).replace("s's ", "s' ")
           for a in done[-2:]]
    what_i_did = (f"I {_join(list(dict.fromkeys(did)))} ({approval_note(last)})." if did
                  else "It recovered without a fix from me.")
    return {"incident_id": int(iid), "title": title, "service": svc, "services": services,
            "dependency": rca.get("dependency"), "fault": fault, "fault_plain": FAULT_PLAIN.get(fault, ""),
            "actions": [{"id": a.get("id"), "kind": a.get("kind"), "svc": a.get("svc"), "status": a.get("status"),
                         "approved_by": _approver(a), "auto": _approver(a) is None and bool(a.get("approved_by"))}
                        for a in acts],
            "action": (last or {}).get("kind"), "target": (last or {}).get("svc"),
            "approved_by": _approver(last), "resolved": resolved,
            "duration_s": round(dur) if dur is not None else None,
            "what_broke": incident_line(inc) + ".", "what_i_did": what_i_did,
            "report_url": f"/api/incidents/{int(iid)}/report.md"}


def template(db, iid: int) -> str:
    """Deterministic final message, built only from the incident's facts."""
    f = facts(db, iid)
    if not f:
        return "The problem is fixed."
    out = [f"{_cap(svc_name(f['service']))} had a problem ({f['fault_plain'] or 'something went wrong'})."]
    out.append(f["what_i_did"])
    if f["resolved"]:
        out.append(f"Fixed in {dur_words(f['duration_s'])} and healthy again.")
    else:
        out.append("I'm still working on it.")
    return " ".join(out)


# ------------------------------------------------------------------ fact check for model rewrites
_SVC_WORDS = {"gateway": r"gateway", "orders": r"orders?(?: service)?", "payments": r"payments?",
              "inventory": r"inventory|stock service", "dbproxy": r"database proxy|db ?proxy|dbproxy",
              "auth": r"sign-in|auth", "search": r"search"}
_ACTION_WORDS = [  # past-tense claims of something done -> the action kinds they can describe
    (r"\brestart(?:ed)?\b|\brebooted\b", {"restart"}),
    (r"\brolled back\b|\brollback\b|\breverted\b|\bundid the (?:bad )?release\b", {"rollback", "traffic_shift"}),
    (r"\bscaled\b|\badded (?:more )?capacity\b|\bmore (?:replicas|instances|copies)\b", {"scale"}),
    (r"\bcleared\b[^.]{0,30}\bcache\b|\bflushed\b", {"clear_cache"}),
    (r"\btook\b[^.]{0,30}\bout of service\b|\bisolated\b", {"isolate"}),
    (r"\bmore (?:database )?connections\b|\bresized\b|\bbigger pool\b", {"resize_pool"}),
    (r"\bdrained\b", {"drain"}),
    (r"\beased the load\b|\bshed\b", {"shed_load"}),
    (r"\bpaused\b[^.]{0,40}\bcalls\b|\bcircuit\b", {"circuit_break"}),
    (r"\bswitched off\b[^.]{0,30}\bfeature\b|\bfeature flag\b", {"toggle_feature_flag"}),
    (r"\bcleared\b[^.]{0,30}\bbacklog\b", {"clear_queue"}),
]
_FAULT_WORDS = [  # symptom words -> faults they may describe
    (r"\bslow(?:ly|ness|er|ed|ing)?\b|\blatency\b|\bsluggish\b",
     {"latency", "dependency_timeout", "db_pool_exhaustion", "cpu_spike", "traffic_spike", "queue_backlog",
      "memory_leak"}),
    (r"\bcrash(?:ed|ing|es)?\b|\bwent down\b|\bwas down\b|\bkept restarting\b", {"crash", "memory_leak", "bad_deploy"}),
    (r"\bmemory\b", {"memory_leak"}),
    (r"\bcpu\b|\bprocessor\b", {"cpu_spike"}),
    (r"\b(?:bad|faulty|broken) (?:release|deploy|deployment|version)\b", {"bad_deploy"}),
    (r"\b(?:rush|spike|surge) (?:of|in) traffic\b|\btraffic (?:spike|surge)\b", {"traffic_spike"}),
    (r"\bran out of (?:database )?connections\b|\bconnection pool\b", {"db_pool_exhaustion"}),
]
_SELF_APPROVED = re.compile(r"\bI(?:'ve| have)? (?:approved|signed off|okayed|gave (?:it )?(?:the |my )?(?:ok|approval))\b|"
                            r"\bapproved by me\b|\bmy approval\b|\bI approve\b", re.I)
_HUMAN_OK = re.compile(r"\byou approved\b|\byour (?:ok|approval)\b|\bapproved by\b|\bafter [\w .'-]+'s? ok\b", re.I)
_AUTO = re.compile(r"\bno approval needed\b|\bautomatically\b|\bon its own\b|\bwithout (?:an? )?(?:ok|approval)\b", re.I)


def _svcs_in(text: str) -> set[str]:
    return {k for k, rx in _SVC_WORDS.items() if re.search(rf"\b(?:{rx})\b", text, re.I)}


def check(text: str, f: dict, final: bool = False) -> list[str]:
    """Problems with a plain sentence against the incident's facts ([] = consistent). Rules: an ArcMate never
    approves; every claimed action must be a real action (succeeded, for the final message) on the service named
    in that sentence; symptom words must fit the fault; the approval wording must match who approved; a stated
    time to fix must match the incident's duration."""
    t = text or ""
    bad = []
    if _SELF_APPROVED.search(t):
        bad.append("the ArcMate never approves anything")
    if not f:
        return bad
    acts = [a for a in f.get("actions") or [] if not final or a.get("status") == "succeeded"]
    known = set(f.get("services") or []) | {f.get("service"), f.get("dependency")} | {a.get("svc") for a in acts}
    for sent in re.split(r"(?<=[.!?])\s+", t):
        claimed: set[str] = set()
        for rx, kinds in _ACTION_WORDS:
            if re.search(rx, sent, re.I):
                claimed |= kinds
        named = _svcs_in(sent)
        if named - {x for x in known if x}:
            bad.append(f"names a service not in this incident: {', '.join(sorted(named - known))}")
        if claimed:
            match = [a for a in acts if a.get("kind") in claimed]
            if not match:
                bad.append(f"claims an action that did not happen ({'/'.join(sorted(claimed))})")
            elif named and not named & {a.get("svc") for a in match}:
                bad.append("names the wrong service for the action")
    fault = f.get("fault") or ""
    if fault and fault != "unknown":
        for rx, ok in _FAULT_WORDS:
            if re.search(rx, t, re.I) and fault not in ok:
                bad.append(f"describes the fault wrongly (it was {fault})")
                break
    if final and f.get("action"):
        if f.get("approved_by") is None and _HUMAN_OK.search(t):
            bad.append("says a person approved, but it ran automatically")
        if f.get("approved_by") and _AUTO.search(t):
            bad.append(f"says it ran automatically, but {f['approved_by']} approved it")
    dur = f.get("duration_s")
    if dur is not None:
        for m, s_ in re.findall(r"\b(\d{1,3}):(\d{2})\b", t):
            if abs(int(m) * 60 + int(s_) - dur) > 5:
                bad.append("wrong time to fix")
        for h_, m_, s_ in re.findall(r"\b(?:(\d{1,2})\s*(?:h|hours?)\s*)?(?:(\d{1,3})\s*(?:min|mins|minutes?)\s*)?"
                                     r"(?:(\d{1,2})\s*(?:s|sec|secs|seconds?)\b)?", t):
            if not (h_ or m_ or s_):
                continue
            said = int(h_ or 0) * 3600 + int(m_ or 0) * 60 + int(s_ or 0)
            if abs(said - dur) > (5 if s_ else 90):
                bad.append("wrong time to fix")
    return bad


def progress_template(text: str) -> str:
    """Deterministic fallback for a progress message: its first plain sentence, jargon removed."""
    t = re.sub(r"\*\*|`", "", text or "")
    t = re.sub(r"^\s*[A-Z][\w &-]{0,30}:\s*", "", t.strip())
    for s in re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", t)):
        s = re.sub(r"\([^)]*\)", "", s)
        s = re.sub(r"\b\w+=\S+", "", s)
        s = re.sub(r"[\d.]+\s*(?:→|->|to)\s*[\d.]+|—|\bmetric\b", "", s)
        s = re.sub(r"\b(\w+)_(\w+)\b", lambda m: f"{m.group(1)} {m.group(2)}", s)
        s = re.sub(r"\s+([.,!?;:])", r"\1", re.sub(r"\s{2,}", " ", s)).strip(" ,;:-")
        if len(s.split()) >= 4 and not re.search(r"\d{3,}", s):
            return _cap(s if s[-1:] in ".!?" else s + ".")
    return "I'm looking into it."


def _llm(prompt: str, text: str, context: str) -> str | None:
    try:
        from . import llm
        out = llm.complete_text(prompt, (f"Context: {context}\n\n" if context else "") + "Text to rewrite:\n" + text,
                                max_tokens=220)
    except Exception:
        return None
    return re.sub(r"\s+", " ", out or "").strip().strip('"') or None


def context_line(db, iid: int | None, f: dict | None = None) -> str:
    """The facts the model must stay within (it rewrites wording only)."""
    f = f if f is not None else facts(db, iid)
    if not f:
        return ""
    parts = [f"Service: {svc_name(f['service'])}"]
    if f.get("fault_plain"):
        parts.append(f"what broke: {f['fault_plain']}")
    done = [a for a in f.get("actions") or [] if a.get("status") == "succeeded"]
    if done:
        a = done[-1]
        parts.append(f"what was done: {ACTION_PLAIN.get(a['kind'], 'ran a fix on {svc}').format(svc=svc_name(a['svc']))}"
                     f" ({'approved by ' + a['approved_by'] if a.get('approved_by') else 'automatic, no approval needed'})")
    else:
        parts.append("no fix has been applied yet")
    if f.get("resolved") and f.get("duration_s") is not None:
        parts.append(f"fixed now, time to fix {dur_words(f['duration_s'])} (write it exactly like that)")
    parts.append("never say you (the ArcMate) approved anything; do not name other services or actions")
    return "; ".join(parts)


def rewrite(text: str, db=None, iid: int | None = None, final: bool = False) -> str:
    """Plain 1-3 sentence version of an ArcMate message (LLM, fact-checked, then the deterministic template)."""
    f = facts(db, iid) if db is not None and iid is not None else {}
    key = ("F" if final else "P", text or "", repr(sorted((k, str(v)) for k, v in f.items())))
    if key in _CACHE:
        return _CACHE[key]
    out = _llm(FINAL_PROMPT if final else PROGRESS_PROMPT, text or "", context_line(db, iid, f))
    if not out or not plain_ok(out, 3 if final else 2) or check(out, f, final):
        out = template(db, iid) if final else progress_template(text)
        if not final and check(out, f):
            out = "I'm looking into it."
    if final and "incident report" not in out.lower():
        out += " Full details in the incident report."
    if len(_CACHE) > 2000:
        _CACHE.clear()
    _CACHE[key] = out
    return out


# the same faults, said while it is happening, after the service name ("Gateway memory keeps growing")
FAULT_NOW = {
    "dependency_timeout": "calls to another service are hanging",
    "db_pool_exhaustion": "has run out of database connections",
    "memory_leak": "memory keeps growing",
    "bad_deploy": "has a bad release",
    "cpu_spike": "CPU is maxed out",
    "error_burst": "is throwing a burst of errors",
    "latency": "has got slow",
    "crash": "has crashed",
    "traffic_spike": "is getting a sudden rush of traffic",
    "queue_backlog": "has work piling up",
    "cache_corruption": "has a bad cache",
}
_ALIAS = {"db_pool": "db_pool_exhaustion", "pool_exhaustion": "db_pool_exhaustion", "memory": "memory_leak",
          "deploy": "bad_deploy", "cpu": "cpu_spike", "errors": "error_burst", "slow": "latency", "timeout":
          "dependency_timeout", "down": "crash"}


def fault_key(text: str | None) -> str:
    t = re.sub(r"[^a-z]+", "_", str(text or "").lower()).strip("_")
    for k in FAULT_NOW:
        if k in t:
            return k
    for a, k in _ALIAS.items():
        if a in t:
            return k
    return ""


def incident_line(inc: dict) -> str:
    """"Gateway memory keeps growing" from the incident's RCA or its title ("gateway: memory leak (+2 impacted)")."""
    rca = inc.get("rca") or {}
    title = str(inc.get("title") or "")
    head, _, rest = title.partition(":")
    services = inc.get("services") or []
    svc = rca.get("root_cause_service") or (head.strip() if rest else (services[0] if services else ""))
    key = str(rca.get("fault") or "") or fault_key(rest or title)
    what = FAULT_NOW.get(key, "has a problem")
    name = _cap(svc_name(svc))
    if key == "dependency_timeout":  # "Payments calls to the database are hanging"
        dep = rca.get("dependency") or next((x for x in services if x and x != svc), None)
        if dep:
            return f"{name} calls to {DEP_PLAIN.get(str(dep), svc_name(dep))} are hanging"
    if what.split()[0] in ("memory", "CPU", "calls"):
        return f"{name}{chr(39) if name.endswith('s') else chr(39) + 's'} {what}"
    return f"{name} {what}"


# ArcNave's friendly ArcMate names: fleet name -> (name, description, what it watches in plain words)
FRIENDLY = {
    "Payments On-call": ("Payments On-call", "Keeps an eye on payments so customers can always pay.", "Payments"),
    "Edge & Orders Guardian": ("Edge & Orders Guardian", "Makes sure the website loads and orders go through.",
                               "Website and orders"),
    "Database Guardian": ("Database Guardian", "Looks after the database so nothing gets stuck or lost.",
                          "Database and stock"),
    "Release Guard": ("Release Guard", "Checks every new release and undoes a bad one.", "New releases"),
    "Cost & Capacity Analyst": ("Cost & Capacity Analyst", "Spots waste and suggests ways to spend less.", "Spending and capacity"),
}


def display_name(name: str | None) -> str:
    return FRIENDLY.get(str(name or ""), (str(name or ""),))[0]


def action_text(kind: str | None, svc: str | None) -> str:
    t = ACTION_PLAIN.get(str(kind or ""), "fix {svc}").format(svc=svc_name(svc))
    for past, now in (("restarted", "restart"), ("added", "add"), ("rolled back", "roll back"), ("took", "take"),
                      ("brought", "bring"), ("cleared", "clear"), ("adjusted", "adjust"), ("switched", "switch"),
                      ("gave", "give"), ("eased", "ease"), ("paused", "pause"), ("moved", "move"), ("ran", "run")):
        if t.startswith(past):
            return now + t[len(past):]
    return t


def _join(xs: list[str]) -> str:
    xs = [x for x in xs if x]
    return ", ".join(xs[:-1]) + f" and {xs[-1]}" if len(xs) > 1 else (xs[0] if xs else "")


def details(db, iid: int, step: str | None = None) -> str:
    """The "What happened" panel: 3-5 short plain sentences (what broke, who was affected, what the ArcMate did,
    where things stand). No ids, config keys or jargon; deterministic (no model call)."""
    inc = (db.get_incident(int(iid)) if db is not None else None) or {}
    if not inc:
        return ""
    rca = inc.get("rca") or {}
    services = [x for x in (inc.get("services") or []) if x]
    root = rca.get("root_cause_service") or (services[0] if services else "")
    out = [incident_line(inc) + "."]
    others = [svc_name(x) for x in services if x != root]
    if others:
        out.append(f"It also affected {_join(others)}, so some customers may have seen errors or slow pages.")
    else:
        out.append(f"Customers using {svc_name(root)} may have seen errors or slow pages.")
    acts = db.list_actions(int(iid)) if db is not None else []
    done = [ACTION_PLAIN.get(a["kind"], "ran a fix on {svc}").format(svc=svc_name(a["svc"]))
            for a in acts if a.get("status") == "succeeded"]
    waiting = [action_text(a["kind"], a["svc"]) for a in acts if a.get("status") in ("pending", "pending_approval")]
    resolved = str(inc.get("status") or "") == "resolved"
    if done:
        out.append(f"I {_join(list(dict.fromkeys(done))[-2:])}.")
    elif not resolved:
        out.append("I'm working out what caused it, with my helpers checking in parallel.")
    if waiting and not resolved:
        out.append(f"I'm waiting for your OK to {waiting[-1]}.")
    if resolved:
        took = (inc.get("closed_ts") or 0) - (inc.get("opened_ts") or 0)
        out.append(f"It's fixed now. It took {max(1, round(took / 60))} min." if took > 0 else "It's fixed now.")
    else:
        out.append("It isn't fixed yet. I'll post here as soon as it is.")
    return " ".join(out[:5])


# ------------------------------------------------------------------ plain one-liners for system timeline steps
NOISE = re.compile(r"^\s*(Delivered to [^:]+:|\[interrupted\]|interrupted\s*$|Incident report pending|"
                   r"Noted, I'll take that into account|[\w ]+analyst:\s*\[interrupted\])|Right now: thinking", re.I)


def is_noise(text: str | None) -> bool:
    return bool(NOISE.search(text or ""))


def _past(kind: str | None, svc: str | None) -> str:
    return ACTION_PLAIN.get(str(kind or ""), "ran a fix on {svc}").format(svc=svc_name(svc))


def _ks(text: str) -> tuple[str | None, str | None]:
    """'clear_cache inventory proposed …' / 'Executing clear_cache on inventory' -> (kind, svc)."""
    for k, svc in re.findall(r"\b([a-z]+(?:_[a-z]+)*) (?:on )?([a-z][\w-]*)\b", text or ""):
        if k in ACTION_PLAIN:
            return k, svc
    return None, None


def step_line(kind: str, text: str, actor: str = "", inc: dict | None = None) -> str | None:
    """One plain sentence for a Sentinel timeline step, or None when the step is internal bookkeeping."""
    inc = inc or {}
    text = str(text or "")
    actor = str(actor or "")
    if is_noise(text):
        return None
    if kind == "detected":
        return f"Monitoring noticed a problem: {incident_line(inc)[0].lower() + incident_line(inc)[1:]}."
    if kind == "assigned":
        m = re.match(r"assigned to (.+?)(?: \(|$)", text)
        return f"{display_name(m.group(1)) if m else 'An ArcMate'} took ownership of the problem."
    if kind == "rca":
        rca = inc.get("rca") or {}
        f = FAULT_PLAIN.get(str(rca.get("fault") or fault_key(text)), "")
        svc = rca.get("root_cause_service")
        return f"Found the cause: {f} in {svc_name(svc)}." if f and svc else "Found the cause."
    if kind == "action_proposed":
        k, s = _ks(text)
        if not k:
            return "Suggested a fix."
        auto = "approved" in text and ("autonomous" in text or "auto-approved" in text)
        blocked = "blocked" in text or "denied" in text
        tail = (" It was safe, so it went ahead automatically." if auto else
                " ArcNave's safety rules did not allow it." if blocked else
                " It needed a person's OK." if "approval" in text or "pending" in text else "")
        return f"Suggested a fix: {action_text(k, s)}.{tail}"
    if kind == "action_executed":
        k, s = _ks(text)
        return f"Done: {_past(k, s)}." if k else "The fix was applied."
    if kind == "action_failed":
        k, s = _ks(text)
        return f"The fix did not work ({action_text(k, s)})." if k else "The fix did not work."
    if kind == "verified":
        return "Checked again: everything is healthy."
    if kind == "verification_failed":
        return "Checked again: it was still not healthy."
    if kind == "approval_timeout":
        return "No one approved the fix in time."
    if kind == "auto_revert":
        return "The fix was undone automatically because it did not help."
    if kind in ("resolved", "reporting"):
        return "The problem was marked as fixed."
    if kind == "consult":
        m = re.match(r"consulting (.+)$", text)
        return f"Asked {display_name(m.group(1)) if m else 'another ArcMate'} for a second opinion."
    if kind == "consult_reply":
        m = re.match(r"teammate:(.+)$", actor)
        return f"{display_name(m.group(1)) if m else 'Another ArcMate'} shared their view."
    if kind == "fallback":
        return "The AI investigation got stuck, so ArcNave's built-in checks took over."
    if kind == "escalation":
        return "Started a deeper investigation with helpers."
    if kind == "replanned":
        return "Picked a different fix."
    if kind in ("next_cause", "rediagnosed"):
        return "Took another look at the cause."
    if actor.startswith("human"):
        return "A person stepped in: " + " ".join(text.split())[:200]
    return None


def action_card(db, kind: str, text: str, evidence=None, inc: dict | None = None) -> tuple[str, str] | None:
    """(title, body) for an action step, from the structured action record - never from model text. The ArcMate
    never approves: auto fixes say "(safe, no approval needed)", a person's OK is named as theirs."""
    a = None
    aid = evidence.get("action_id") if isinstance(evidence, dict) else None
    if db is not None and aid is not None:
        try:
            a = db.get_action(int(aid))
        except Exception:
            a = None
    k, svc = (a["kind"], a["svc"]) if a else _ks(text)
    if not k:
        return None
    if kind == "action_proposed":
        st = str((a or {}).get("status") or "")
        if not a:
            st = ("approved" if "-> approved" in text else "pending_approval" if "pending" in text
                  else "blocked" if "blocked" in text else "proposed")
        if st in ("approved", "executing", "succeeded") and _approver(a) is None:
            return "Auto-fix", f"I {_past(k, svc)} (safe, no approval needed)."
        if st == "blocked":
            return "Fix not allowed", f"I wanted to {action_text(k, svc)}, but ArcNave's safety rules did not allow it."
        if st in ("pending_approval", "approved", "executing", "succeeded", "failed"):
            return "Needs approval", f"I'd like to {action_text(k, svc)}. It needs a person's OK first."
        return "Suggested fix", f"I suggest we {action_text(k, svc)}."
    if kind == "approved":
        who = _approver(a) if a else None
        return "Approved", (f"{who} approved: {action_text(k, svc)}." if who else f"Approved: {action_text(k, svc)}.")
    if kind == "action_executed":
        return "Done", f"Done: {_past(k, svc)}."
    if kind == "action_failed":
        return "Fix failed", f"The fix did not work ({action_text(k, svc)})."
    return None


def closing_note(db, iid: int, owner_name: str) -> str:
    """The short closing reply for every other ArcMate chat that took part ("Incident 1 is fixed by ...")."""
    f = facts(db, iid)
    if not f:
        return f"Incident {iid} is fixed by {owner_name}."
    did = f["what_i_did"]
    did = (owner_name + did[1:]) if did.startswith("I ") else did
    tail = f" Fixed in {dur_words(f['duration_s'])} and healthy again." if f.get("duration_s") is not None else ""
    return (f"Incident {iid} is fixed by {owner_name}: {svc_name(f['service'])} had a problem "
            f"({f['fault_plain'] or 'something went wrong'}). {did}{tail}")


def final_reply(db, iid: int, draft: str = "") -> str:
    """The owner ArcMate's ONE closing chat reply: what broke, what was done, who approved (or auto), how long,
    healthy now - 2-4 plain sentences, fact-checked (template when the model's wording does not match the facts)."""
    out = rewrite(draft or template(db, iid), db, iid, final=True)
    f = facts(db, iid)
    if f.get("action") and f.get("approved_by") is None and "no approval needed" not in out and not _AUTO.search(out):
        out = template(db, iid)  # the reply must say who approved, or that it ran on its own
    if f.get("approved_by") and f["approved_by"].lower() not in out.lower():
        out = template(db, iid)
    if f.get("resolved") and f.get("duration_s") is not None and dur_words(f["duration_s"]) not in out:
        out = template(db, iid)
    return out


METRIC_PLAIN = {"rss_mb": "memory use (MB)", "cpu": "CPU use", "rps": "requests per second",
                "latency_p95_ms": "response time (ms)", "error_rate": "error rate", "pool_in_use": "connections in use",
                "pool_wait_ms": "wait for a connection (ms)", "queue_depth": "work waiting"}


def metric_name(name: str | None) -> str:
    n = str(name or "")
    return METRIC_PLAIN.get(n, n.replace("_", " "))
