"""Mail ArcMates: the connection check is the only truth, accounts are verbatim, and "I'm watching" needs a real watch."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import cli  # noqa: E402
from sentinel.agents import arcmate_backend as ab  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.connectors import ConnectorError, mailwatch  # noqa: E402

ACCT = "vldeena2008@gmail.com"


@pytest.fixture
def db(tmp_path):
    return BrainDB(str(tmp_path / "w.db"))


def mail(i, frm="Asha Rao <asha@customer.com>", subj="Order late?"):
    return {"id": f"m{i:06d}", "from": frm, "subject": subj, "snippet": f"hello   {i}", "date": "Sun, 6 Dec 2026"}


CONNECTED = lambda: {"connected": True, "account": ACCT}  # noqa: E731


# ------------------------------------------------------------------ sentinelctl connector ok
def test_connector_ok_says_account_verbatim(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_req", lambda m, p, **k: {"connected": True, "account": ACCT})
    assert cli.main(["connector", "ok", "gmail"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["account"] == ACCT and out["say"] == f"Gmail is connected as {ACCT}." and out["state"] == "connected"


def test_connector_ok_not_connected_never_shows_stale_account(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_req", lambda m, p, **k: {"connected": False, "account": ACCT})
    assert cli.main(["connector", "ok", "gmail"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["account"] is None and "Sign in with Google" in out["say"] and ACCT not in out["say"]


def test_connector_ok_unreachable_is_exit_3_not_not_signed_in(monkeypatch, capsys):
    def boom(*a, **k):
        raise SystemExit(1)
    monkeypatch.setattr(cli, "_req", boom)
    assert cli.main(["connector", "ok", "email"]) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["connected"] is None and out["state"] == "unknown" and "sign in" not in out["say"].lower()


def test_sentinelctl_proxy_refused_falls_back_to_direct_gateway(monkeypatch, capsys):
    import urllib.error
    import urllib.request

    class R:
        def __init__(self): self.n = 0
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"connected": True, "account": ACCT}).encode()

    calls = []

    def build(handler):
        prox = bool(handler.proxies)

        class O:
            def open(self, req, timeout=0):
                calls.append(prox)
                if prox:
                    raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
                return R()
        return O()
    monkeypatch.setattr(cli, "IN_SANDBOX", True)
    monkeypatch.setattr(urllib.request, "build_opener", build)
    assert cli.main(["connector", "ok", "gmail"]) == 0
    assert calls == [True, False] and json.loads(capsys.readouterr().out)["account"] == ACCT


# ------------------------------------------------------------------ sentinelctl gmail unread / watch
def test_gmail_unread_cleans_senders(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_req", lambda m, p, body=None, **k: {"result": {"messages": [mail(1), mail(2, "b@x.com")]}})
    assert cli.main(["gmail", "unread"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [m["from"] for m in out["messages"]] == ["Asha Rao", "b@x.com"] and out["count"] == 2
    assert out["messages"][0]["snippet"] == "hello 1"


def test_watch_start_uses_teammate_from_workspace(monkeypatch, capsys, tmp_path):
    seen = []
    monkeypatch.setattr(cli, "_req", lambda m, p, body=None, params=None, **k: seen.append((m, p, body, params)) or {})
    monkeypatch.delenv("ARCMATE_TEAMMATE_ID", raising=False)
    ws = tmp_path / "workspaces" / "tm-new-helper-e497"
    ws.mkdir(parents=True)
    monkeypatch.chdir(ws)
    assert cli.main(["gmail", "watch", "start", "--every", "5"]) == 0
    assert seen[0][:2] == ("POST", "/connectors/gmail/watch")
    assert seen[0][2] == {"teammate": "new-helper-e497", "query": "", "every_min": 5.0}
    assert cli.main(["gmail", "watch", "status", "--teammate", "New Helper"]) == 0
    assert seen[1][:2] == ("GET", "/connectors/gmail/watch") and seen[1][3] == {"teammate": "New Helper"}


def test_watch_start_without_teammate_is_usage_error(monkeypatch, tmp_path):
    monkeypatch.delenv("ARCMATE_TEAMMATE_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_req", lambda *a, **k: pytest.fail("no request without a teammate"))
    assert cli.main(["gmail", "watch", "start"]) == 2


def test_gateway_allows_watch_routes():
    ok = lambda m, p: any(r[0] == m and r[1].match(p) for r in ab.GATEWAY_RULES)  # noqa: E731
    assert ok("POST", "/api/connectors/gmail/watch") and ok("POST", "/api/connectors/gmail/watch/stop")
    assert ok("GET", "/api/connectors/gmail/watch") and not ok("POST", "/api/connectors/gmail/watch/1/delete")


# ------------------------------------------------------------------ the watch itself
def test_no_watch_while_gmail_not_connected(db):
    with pytest.raises(ConnectorError) as e:
        mailwatch.start(db, "new-helper-e497", search_fn=lambda q, n: [], connected_fn=lambda: {"connected": False})
    assert e.value.status == 409
    assert mailwatch.status(db)["watches"] == [] and "No mail watch" in mailwatch.status(db)["say"]


def test_start_returns_first_pass_and_real_state(db):
    r = mailwatch.start(db, "new-helper-e497", "New Helper", "", 300, search_fn=lambda q, n: [mail(1), mail(2)],
                        connected_fn=CONNECTED, now=1000)
    assert r["account"] == ACCT and r["first_pass"]["count"] == 2 and r["first_pass"]["messages"][0]["from"] == "Asha Rao"
    assert r["watch"]["running"] and r["watch"]["query"] == "is:unread in:inbox" and r["watch"]["every"] == "5 minutes"
    assert ACCT in r["say"]
    st = mailwatch.status(db, "new-helper-e497")
    assert st["running"] and "every 5 minutes" in st["say"]
    # same mate + query again: one watch, not two
    mailwatch.start(db, "new-helper-e497", "New Helper", "", 60, search_fn=lambda q, n: [], connected_fn=CONNECTED)
    assert len(mailwatch.status(db)["watches"]) == 1 and mailwatch.status(db)["watches"][0]["every"] == "minute"


def test_tick_posts_only_new_mail_once_oldest_first(db):
    mailwatch.start(db, "tm1", search_fn=lambda q, n: [mail(1)], connected_fn=CONNECTED, now=1000)
    posts = []
    inbox = [mail(3, subj="Invoice"), mail(2, "Bala <bala@x.com>", "Meeting"), mail(1)]
    assert mailwatch.tick(db, lambda t, ev: posts.append((t, ev)), lambda q, n: inbox, now=1100) == 0  # not due yet
    assert mailwatch.tick(db, lambda t, ev: posts.append((t, ev)), lambda q, n: inbox, now=1400) == 2
    assert [p[1]["title"] for p in posts] == ["New mail from Bala: Meeting", "New mail from Asha Rao: Invoice"]
    assert {p[0] for p in posts} == {"tm1"} and posts[0][1]["dedupe_key"] == "mail-watch-1-m000002"
    assert mailwatch.tick(db, lambda t, ev: posts.append((t, ev)), lambda q, n: inbox, now=1800) == 0
    assert mailwatch.status(db)["watches"][0]["notified"] == 2


def test_tick_caps_cards_and_reports_errors_once(db):
    mailwatch.start(db, "tm1", search_fn=lambda q, n: [], connected_fn=CONNECTED, now=0)
    posts = []
    many = [mail(i) for i in range(20, 8, -1)]
    mailwatch.tick(db, lambda t, ev: posts.append(ev), lambda q, n: many, now=400)
    assert len(posts) == mailwatch.CARDS_PER_PASS + 1 and posts[-1]["title"] == "7 more new mails"

    def down(q, n):
        raise ConnectorError("Gmail is not connected", 409)
    posts.clear()
    mailwatch.tick(db, lambda t, ev: posts.append(ev), down, now=800)
    mailwatch.tick(db, lambda t, ev: posts.append(ev), down, now=1200)
    assert [p["title"] for p in posts] == ["Mail watch can't reach Gmail"]
    assert mailwatch.status(db)["watches"][0]["last_error"]


def test_stop(db):
    mailwatch.start(db, "tm1", search_fn=lambda q, n: [], connected_fn=CONNECTED)
    assert mailwatch.stop(db, "tm1")["stopped"] == ["mail-watch-1"]
    assert not mailwatch.status(db, "tm1")["running"]
    assert mailwatch.tick(db, lambda t, ev: pytest.fail("stopped watch posted"), lambda q, n: [mail(9)],
                          now=10 ** 10) == 0


# ------------------------------------------------------------------ prompt rules
def test_profile_and_skill_carry_the_rules():
    y = (ab.REPO / "arcmate" / "sentinel.yaml").read_text()
    sk = (ab.SKILL_BIN / "SKILL.md").read_text()
    for t in (y, sk):
        assert "sentinelctl connector ok gmail" in t and "gmail watch start" in t and "already signed in" in t
    assert "character for character" in y and "ONLY after the command that creates it succeeded" in y
    gm = next(d for d in ab.connector_defs("https://x") if d["id"] == "gmail")
    assert gm["kind"]["usage"].startswith("First run `sentinelctl connector ok gmail`")
    assert "connector ok gmail" in gm["auth"]["hint"]


def test_dockerfiles_put_sentinelctl_on_every_mates_path():
    for f in ("Dockerfile", "Dockerfile.quick"):
        assert "/usr/local/bin/sentinelctl" in (ab.REPO / "deploy" / f).read_text()


def test_plain_feature_flag_grammar():
    from sentinel import history, plain
    assert plain.ACTION_PLAIN["toggle_feature_flag"].format(svc="orders") == "switched off a feature in orders"
    assert history.ACTION_TEXT["toggle_feature_flag"].format(svc="orders") == "turned off a feature flag in orders"


def test_api_watch_routes_agent_only_and_name_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_OPEN", "1")
    monkeypatch.setenv("SENTINEL_MAIL_WATCH", "0")
    monkeypatch.delenv("SENTINEL_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("SENTINEL_AGENT_SECRET", "agent-secret-for-tests-0123456789")
    from fastapi.testclient import TestClient
    import sentinel.api as api
    from sentinel import arcnave
    from sentinel.connectors.agent_auth import HEADER
    tms = {"teammates": [{"id": "new-helper-e497", "name": "New Helper"}, {"id": "x1", "name": "Old", "archived": True}]}
    monkeypatch.setattr(arcnave, "_am", lambda m, p, body=None, timeout=0: (200, tms))
    monkeypatch.setattr(mailwatch, "_gmail_status", CONNECTED)
    monkeypatch.setattr(mailwatch, "_search", lambda q, n: [mail(1)])
    api.ENGINE = None
    ag = {HEADER: "agent-secret-for-tests-0123456789", "X-Sentinel-Agent": "arcmate"}
    with TestClient(api.app) as c:
        assert c.post("/api/connectors/gmail/watch", json={"teammate": "New Helper"}).status_code == 403
        assert c.get("/api/connectors/gmail/watch").status_code == 403
        r = c.post("/api/connectors/gmail/watch", json={"teammate": "new helper", "every_min": 5}, headers=ag).json()
        assert r["watch"]["teammate"] == "new-helper-e497" and r["account"] == ACCT and r["first_pass"]["count"] == 1
        assert c.post("/api/connectors/gmail/watch", json={"teammate": "Old"}, headers=ag).status_code == 404
        assert c.get("/api/connectors/gmail/watch", params={"teammate": "New Helper"}, headers=ag).json()["running"]
        assert c.post("/api/connectors/gmail/watch/stop", json={"teammate": "New Helper"},
                      headers=ag).json()["stopped"] == [r["watch"]["watch_id"]]
