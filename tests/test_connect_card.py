"""Sign-in card in the ArcMate's chat: the ArcMate asks, a person signs in, the mate resumes."""
from __future__ import annotations

import json
import os
import urllib.parse

import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import cli  # noqa: E402
from sentinel.agents import arcmate_backend as ab  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.connectors import ConnectorError, connect, connectcard  # noqa: E402

BASE = "https://sentinel.example.run.app"
NOT = lambda c: {"connected": False}  # noqa: E731


@pytest.fixture
def db(tmp_path):
    return BrainDB(str(tmp_path / "c.db"))


def test_card_event_shape_with_login_hint(db):
    posts = []
    r = connectcard.post_card(db, "new-helper-e497", "gmail", "sabarisv15@gmail.com", "follow new mail",
                              status_fn=NOT, post_fn=lambda t, e: posts.append((t, e)) or (201, {}), base=BASE)
    assert r["posted"] and r["card_id"] == "connect-card-1" and "Sign in with Google card" in r["say"]
    assert "test user" in r["say"]  # Google blocks accounts that are not test users of the app
    t, ev = posts[0]
    assert t == "new-helper-e497" and ev["kind"] == "info" and ev["title"] == "Sign in to Gmail"
    d = ev["data"]
    assert d["step"] == "connect_card" and d["card_id"] == "connect-card-1"
    assert d["connector"] == {"id": "gmail", "title": "Gmail", "provider": "google", "state": "not_connected",
                              "account_hint": "sabarisv15@gmail.com", "account": None, "icon": "gmail"}
    assert d["action"]["label"] == "Sign in with Google" and d["action"]["open"] == "popup"
    u = urllib.parse.urlsplit(d["action"]["connect_url"])
    assert f"{u.scheme}://{u.netloc}{u.path}" == BASE + "/api/connectors/google/start"
    assert urllib.parse.parse_qs(u.query) == {"connector": ["gmail"], "login_hint": ["sabarisv15@gmail.com"]}
    assert ev["link"] == d["action"]["connect_url"]
    assert "password" in ev["body"] and "sabarisv15@gmail.com" in ev["body"]


def test_github_and_drive_cards(db):
    posts = []
    connectcard.post_card(db, "tm1", "github", "sabarisv15", status_fn=NOT, post_fn=lambda t, e: posts.append(e))
    connectcard.post_card(db, "tm1", "google_drive", None, status_fn=NOT, post_fn=lambda t, e: posts.append(e))
    assert posts[0]["data"]["action"] == {"label": "Sign in with GitHub", "open": "popup",
                                          "connect_url": "/api/connectors/github/start?login_hint=sabarisv15"}
    assert posts[1]["data"]["connector"]["id"] == "drive" and posts[1]["data"]["action"]["connect_url"] == \
        "/api/connectors/google/start?connector=drive"


def test_no_card_when_already_connected(db):
    r = connectcard.post_card(db, "tm1", "gmail", status_fn=lambda c: {"connected": True, "account": "vldeena2008@gmail.com"},
                              post_fn=lambda t, e: pytest.fail("no card when connected"))
    assert not r["posted"] and r["connected"] and r["say"] == ("Gmail is already connected as vldeena2008@gmail.com, "
                                                               "so no sign-in is needed.")


@pytest.mark.parametrize("conn,acct", [("gmail", "not an email"), ("github", "a@b.com"), ("slack", None)])
def test_bad_input_refused(db, conn, acct):
    with pytest.raises(ConnectorError):
        connectcard.post_card(db, "tm1", conn, acct, status_fn=NOT, post_fn=lambda t, e: None)


def test_connected_replaces_card_and_resumes(db):
    posts, notes = [], []
    connectcard.post_card(db, "tm1", "gmail", task="summarise unread mail", status_fn=NOT, post_fn=lambda t, e: None)
    connectcard.post_card(db, "tm2", "github", status_fn=NOT, post_fn=lambda t, e: None)
    n = connectcard.on_connected(db, "google", "vldeena2008@gmail.com", post_fn=lambda t, e: posts.append((t, e)),
                                 message_fn=lambda t, x: notes.append((t, x)))
    assert n == 1 and posts[0][0] == "tm1"
    ev = posts[0][1]
    assert ev["title"] == "Gmail connected as vldeena2008@gmail.com" and ev["replace"] is True
    assert ev["dedupe_key"] == "connect-card-1" and ev["data"]["connector"]["state"] == "connected"
    assert notes[0][0] == "tm1" and "<sentinel_context>" in notes[0][1] and "summarise unread mail" in notes[0][1]
    assert connectcard.on_connected(db, "google", "x", post_fn=lambda t, e: pytest.fail("twice"),
                                    message_fn=lambda t, x: None) == 0  # handled once
    assert [r["status"] for r in connectcard._rows(db)] == ["done", "pending"]  # github card still open


def test_newer_card_replaces_older_one(db):
    for _ in range(2):
        connectcard.post_card(db, "tm1", "gmail", status_fn=NOT, post_fn=lambda t, e: None)
    assert [r["status"] for r in connectcard._rows(db)] == ["replaced", "pending"]


def test_oauth_start_carries_login_hint(monkeypatch):
    monkeypatch.setattr(connect, "google_client", lambda: ("cid", "sec"))
    monkeypatch.setattr(connect, "github_client", lambda: ("gid", "gsec"))
    monkeypatch.setattr(connect, "new_state", lambda *a: "st")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(connect.google_start("gmail", None, "a.b@gmail.com")[0]).query)
    assert q["login_hint"] == ["a.b@gmail.com"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(connect.google_start("gmail", None, "x<script>")[0]).query)
    assert "login_hint" not in q
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(connect.github_start(None, "sabarisv15")[0]).query)
    assert q["login"] == ["sabarisv15"]


def test_sentinelctl_connector_card(monkeypatch, capsys, tmp_path):
    seen = []
    monkeypatch.setattr(cli, "_req", lambda m, p, body=None, **k: seen.append((m, p, body)) or {"posted": True})
    monkeypatch.delenv("ARCMATE_TEAMMATE_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["connector", "card", "gmail"]) == 2  # no teammate known
    assert cli.main(["connector", "card", "gmail", "--teammate", "New Helper", "--account", "sabarisv15@gmail.com",
                     "--task", "follow new mail"]) == 0
    assert seen == [("POST", "/connectors/card", {"teammate": "New Helper", "connector": "gmail",
                                                  "account": "sabarisv15@gmail.com", "task": "follow new mail"})]


def test_connector_ok_points_to_the_card(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_req", lambda m, p, **k: {"connected": False})
    assert cli.main(["connector", "ok", "gmail"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert "Connectors" not in out["say"] and out["next"].startswith("sentinelctl connector card gmail")


def test_gateway_allows_card_but_not_oauth():
    ok = lambda m, p: any(r[0] == m and r[1].match(p) for r in ab.GATEWAY_RULES)  # noqa: E731
    assert ok("POST", "/api/connectors/card")
    assert not ok("GET", "/api/connectors/google/start") and not ok("POST", "/api/connectors/github/connect")


def test_instructions_never_say_cant():
    y = (ab.REPO / "arcmate" / "sentinel.yaml").read_text()
    sk = (ab.SKILL_BIN / "SKILL.md").read_text()
    for t in (y, sk):
        assert "sentinelctl connector card gmail" in t and "never say you can't open a sign-in card" in t.replace(
            "Never say", "never say")
    gm = next(d for d in ab.connector_defs("https://x") if d["id"] == "gmail")
    assert "connector card gmail" in gm["auth"]["hint"]


def test_api_card_agent_only(tmp_path, monkeypatch):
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
    monkeypatch.setattr(arcnave, "_am", lambda m, p, body=None, timeout=0: (200, {"teammates": [
        {"id": "new-helper-e497", "name": "New Helper"}]}))
    posts = []
    monkeypatch.setattr(connectcard, "_status", NOT)
    monkeypatch.setattr(connectcard, "_post", lambda t, e: posts.append((t, e)) or (201, {}))
    api.ENGINE = None
    ag = {HEADER: "agent-secret-for-tests-0123456789", "X-Sentinel-Agent": "arcmate"}
    with TestClient(api.app) as c:
        assert c.post("/api/connectors/card", json={"teammate": "New Helper", "connector": "gmail"}).status_code == 403
        r = c.post("/api/connectors/card", headers=ag, json={"teammate": "New Helper", "connector": "gmail",
                                                             "account": "sabarisv15@gmail.com"}).json()
        assert r["posted"] and posts[0][0] == "new-helper-e497"
        assert "login_hint=sabarisv15%40gmail.com" in posts[0][1]["data"]["action"]["connect_url"]
        assert c.post("/api/connectors/card", headers=ag, json={"teammate": "New Helper",
                                                                "connector": "gmail", "account": "x"}).status_code == 422
