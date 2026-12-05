"""Plain-language history ("what broke between 1 and 2pm?"), resolution summary and the incident report download."""
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from sentinel import history as h
from sentinel.brain_db import BrainDB

IST = h.get_tz("Asia/Kolkata")


def _at(hh, mm, day=6):
    return datetime(2026, 12, day, hh, mm, tzinfo=IST).timestamp()


def test_parse_time_formats():
    now = _at(15, 0)
    assert h.parse_time("13:00", IST, now) == _at(13, 0)
    assert h.parse_time("1pm", IST, now) == _at(13, 0)
    assert h.parse_time("2:30 pm", IST, now) == _at(14, 30)
    assert h.parse_time("16:00", IST, now) == _at(16, 0, day=5)  # later today -> yesterday
    assert h.parse_time("2026-12-06 13:00", IST, now) == _at(13, 0)
    assert h.parse_time("-2h", IST, now) == now - 7200
    assert h.get_tz("+05:30").utcoffset(None).total_seconds() == 19800
    with pytest.raises(ValueError):
        h.parse_time("lunchtime", IST, now)


def _seed(db):
    a = db.create_incident("payments: memory growth", "sev2", ["payments"], 50)
    db.update_incident(a, opened_ts=_at(13, 10), closed_ts=_at(13, 14), status="resolved",
                       rca={"fault": "memory_leak", "root_cause_service": "payments", "summary": "leak",
                            "confidence": 0.9, "evidence": []})
    act = db.create_action(a, "restart", "payments", {}, "succeeded", "low")
    b = db.create_incident("gateway: errors", "sev1", ["gateway"], 80)
    db.update_incident(b, opened_ts=_at(15, 30))
    return a, b, act


def test_window_and_resolution_summary(tmp_path):
    db = BrainDB(str(tmp_path / "h.db"))
    a, b, _ = _seed(db)
    w = h.window(db, _at(13, 0), _at(14, 0), "Asia/Kolkata")
    assert [i["id"] for i in w["incidents"]] == [a]
    line = w["incidents"][0]["summary"]
    assert "13:10" in line and "memory leak on payments" in line and "Restarted payments" in line and "4 min" in line
    assert w["answer"].startswith("1 incident(s)") and "Asia/Kolkata" in w["answer"]
    s = h.resolution_summary(db, a)
    assert "memory leak on payments" in s and "Restarted payments".lower() in s.lower() and "4 min" in s
    assert not any(ch.isdigit() and len(tok) >= 9 for tok in s.split() for ch in tok[:1])  # no epoch numbers


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "a.db"))
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_LLM_DISABLED", "1")
    from sentinel import api
    api.ENGINE = None
    with TestClient(api.app) as c:
        yield c, api


def test_incident_report_download_and_history_api(client):
    c, api = client
    a, b, _ = _seed(api.db())
    r = c.get(f"/api/incidents/{a}/report.md")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert "attachment" in r.headers["content-disposition"] and f"incident-INC-{a}-report.md" in r.headers[
        "content-disposition"]
    first = r.text.splitlines()[0]
    assert first.startswith("# Incident report: ") and "INC-" not in first and len(first) > 20  # plain title only
    assert h.report_path(a).exists()
    assert c.get("/api/incidents/999/report.md").status_code == 404
    j = c.get("/api/history", params={"since": "2026-12-06 13:00", "until": "2026-12-06 14:00",
                                      "tz": "Asia/Kolkata"}).json()
    assert [i["id"] for i in j["incidents"]] == [a]
    assert c.get("/api/history", params={"since": "whenever"}).status_code == 422


def test_resolved_card_has_summary_and_download(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    from sentinel import arcnave
    from sentinel.teammates import Fleet
    db = BrainDB(str(tmp_path / "r.db"))
    fl = Fleet(db)
    a, _, _ = _seed(db)
    fl.route(a, ["payments"], "payments: memory")
    evs = []
    m = arcnave.Mirror(db, post_fn=lambda aid, ev: evs.append(ev) or (201, {}))
    for e in [{"incident_id": a, "actor": "engine", "kind": "reporting", "text": "Incident resolved: verified",
               "ts": time.time()},
              {"incident_id": a, "actor": "reporter", "kind": "report", "text": "Incident report written; KB entry #3"}]:
        for tid, ev in m.translate(e):
            m._send(tid, ev)
    res = [e for e in evs if e["kind"] == "resolved"]
    assert len(res) == 1 and res[0]["data"]["report_url"] == f"/api/incidents/{a}/report.md"
    assert "memory kept growing" in res[0]["body"] and "Fixed in 04:00" in res[0]["body"]
    assert "memory leak on payments" in res[0]["data"]["full"]
    assert res[0]["data"]["report_label"] == "Download incident report (.md)"
    assert all("KB entry" not in e["body"] and "ostmortem" not in str(e) for e in evs)


def test_sentinelctl_window_flags(monkeypatch, capsys):
    from sentinel import cli
    seen = {}
    monkeypatch.setattr(cli, "_req", lambda m, p, params=None, body=None, timeout=30.0: seen.update(
        path=p, params=params) or {"answer": "0 incident(s)"})
    assert cli.main(["incidents", "--since", "13:00", "--until", "14:00", "--tz", "Asia/Kolkata"]) == 0
    assert seen["path"] == "/history" and seen["params"] == {"since": "13:00", "until": "14:00", "tz": "Asia/Kolkata"}


def test_window_until_later_today_and_midnight(monkeypatch, tmp_path):
    db = BrainDB(str(tmp_path / "w.db"))
    now = _at(1, 4, day=6)
    monkeypatch.setattr(h.time, "time", lambda: now)
    w = h.window(db, "12:30am", "1:30am", "Asia/Kolkata")
    assert w["window"]["since"] == "06 Dec 00:30" and w["window"]["until"] == "06 Dec 01:04"
    w = h.window(db, "23:00", "00:30", "Asia/Kolkata")
    assert w["window"]["since"] == "05 Dec 23:00" and w["window"]["until"] == "06 Dec 00:30"


def test_card_scrubs_epochs(monkeypatch):
    monkeypatch.setenv("SENTINEL_TZ", "Asia/Kolkata")
    from sentinel import arcnave
    body, _ = arcnave.summarise("payments deployed 3.0.8 (deploy_ts 1796499151.18) and health dropped. "
                                "error_rate=0.66 deploy_ts=1796499151.18")
    assert "1796499151" not in body and "deploy ts" not in body and "error rate 0.66" in body


def test_window_includes_chaos_history(tmp_path, monkeypatch):
    from sentinel import judge
    db = BrainDB(str(tmp_path / "c.db"))
    a, _, _ = _seed(db)
    judge.history_add(db, {"id": "inj-1", "started_at": _at(13, 9), "fault": "memory_leak", "service": "payments",
                           "duration_s": 120, "ok": True}, "judge")
    judge.history_add(db, {"id": "inj-2", "started_at": _at(9, 0), "fault": "crash", "service": "gateway",
                           "duration_s": 60, "ok": True}, "judge")
    w = h.window(db, _at(13, 0), _at(14, 0), "Asia/Kolkata")
    assert [c["fault"] for c in w["chaos"]] == ["memory_leak"]
    assert "13:09" in w["chaos"][0]["summary"] and f"INC-{a}" in w["chaos"][0]["summary"]
    assert "1 chaos test" in w["answer"]
