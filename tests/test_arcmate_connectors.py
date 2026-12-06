"""ArcMates use Sentinel's GitHub / Gmail / Drive sign-in: public links, catalog override, sign-in probe, Gmail
follow-up replies (approval-gated), and no credential form or internal 127.0.0.1 link for these services."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from sentinel import arcnave, cli
from sentinel import connectors as conn
from sentinel.agents import arcmate_backend as ab
from sentinel.connectors import gate
from tests.test_arcnave import _client, var  # noqa: F401
from tests.test_connectors import db, fake, google_env  # noqa: F401

PUB = "https://sentinel-529734450503.asia-south1.run.app"


# ------------------------------------------------------------------ public URL in ArcMate's config
def test_public_url_sources(monkeypatch):
    monkeypatch.delenv("SENTINEL_PUBLIC_URL", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    assert ab.public_url() == ""
    monkeypatch.setenv("K_SERVICE", "sentinel")
    assert ab.public_url() == PUB
    monkeypatch.setenv("SENTINEL_PUBLIC_URL", "https://ops.example.com/")
    assert ab.public_url() == "https://ops.example.com"
    monkeypatch.setenv("SENTINEL_PUBLIC_URL", "https://x.com/evil\nserver: {}")
    assert ab.public_url() == ""  # never injected into YAML unless it is a plain origin


def test_runtime_config_sets_public_url_and_connectors_link(tmp_path):
    src = tmp_path / "sentinel.yaml"
    src.write_text(ab.CONFIG.read_text())
    out = ab.runtime_config(src, PUB)
    assert out.parent == src.parent and out.name == ".sentinel.runtime.yaml"
    text = out.read_text()
    assert f'server: {{host: 127.0.0.1, port: 47970, token_env: ARCMATE_TOKEN, public_url: "{PUB}"}}' in text
    assert "__CONNECTORS_URL__" not in text  # sign-in now goes through the in-chat connect card
    import yaml
    cfg = yaml.safe_load(text)
    assert cfg["server"]["public_url"] == PUB and cfg["server"]["port"] == 47970
    # idempotent: re-running on a file that already has public_url replaces it
    again = ab.runtime_config(out, "https://b.example.com")
    assert yaml.safe_load(again.read_text())["server"]["public_url"] == "https://b.example.com"
    # local dev (no public URL): relative Connectors link, no public_url
    local = yaml.safe_load(ab.runtime_config(src, "").read_text())
    assert "public_url" not in local["server"] and "__CONNECTORS_URL__" not in local["profile"]["instructions"]


def test_runtime_config_falls_back_on_write_error(tmp_path, monkeypatch):
    src = tmp_path / "sentinel.yaml"
    src.write_text("server: {host: 127.0.0.1, port: 1}\n")
    from pathlib import Path
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(PermissionError("ro")))
    assert ab.runtime_config(src, PUB) == src


# ------------------------------------------------------------------ connector catalog override
def test_catalog_defs_use_sentinel_sign_in_not_forms():
    defs = {d["id"]: d for d in ab.connector_defs(PUB)}
    assert set(defs) == {"gmail", "email", "google_drive", "github"}
    for d in defs.values():
        assert d["kind"]["type"] == "cli" and d["kind"]["bin"] == "sentinelctl"
        assert d["kind"]["auth_check"][:3] == ["sentinelctl", "connector", "ok"]
        assert d["auth"]["method"] == "cli_login" and "fields" not in d["auth"]  # never a credential form
        assert f"{PUB}/app/harness/#/connectors" in d["auth"]["hint"] and "Sign in" in d["auth"]["hint"]
        assert "127.0.0.1" not in json.dumps(d) and "password" in d["auth"]["hint"]
    assert defs["email"]["kind"]["auth_check"][-1] == "gmail" and defs["google_drive"]["kind"]["auth_check"][-1] == "drive"
    assert "gmail reply" in defs["gmail"]["kind"]["usage"]


def test_seed_merges_and_keeps_other_state(tmp_path):
    p = tmp_path / "connectors" / "state" / "connectors.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"records": {"notion": {"accounts": [{"id": "a", "state": "CONNECTED"}]},
                                         "email": {"accounts": [{"id": "default", "state": "DISCONNECTED"}]}},
                             "custom": [{"id": "mine", "name": "Mine"}, {"id": "gmail", "name": "old"}]}))
    ab.seed_connectors(tmp_path, PUB)
    disk = json.loads(p.read_text())
    assert "notion" in disk["records"] and "email" not in disk["records"]
    ids = [c["id"] for c in disk["custom"]]
    assert ids.count("gmail") == 1 and "mine" in ids and {"email", "google_drive", "github"} <= set(ids)
    assert next(c for c in disk["custom"] if c["id"] == "gmail")["name"] == "Gmail"
    ab.seed_connectors(tmp_path / "fresh", "")  # no file yet / corrupt file are fine
    (tmp_path / "bad" / "connectors" / "state").mkdir(parents=True)
    (tmp_path / "bad" / "connectors" / "state" / "connectors.json").write_text("{nope")
    assert json.loads(ab.seed_connectors(tmp_path / "bad").read_text())["records"] == {}


def test_arcmate_env_puts_sentinelctl_on_path(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    env = ab._arcmate_env()
    assert env["PATH"].split(":")[0] == str(ab.SKILL_BIN) and (ab.SKILL_BIN / "sentinelctl").exists()


# ------------------------------------------------------------------ sentinelctl connector ok
@pytest.mark.parametrize("st,code", [({"connected": True, "account": "me@x.com"}, 0),
                                     ({"connected": False, "state": "not_connected"}, 1), (None, 1)])
def test_sentinelctl_connector_ok(monkeypatch, capsys, st, code):
    seen = []
    monkeypatch.setattr(cli, "_req", lambda m, path, **k: seen.append((m, path)) or st)
    assert cli.main(["connector", "ok", "gmail"]) == code
    assert seen == [("GET", "/connectors/gmail")]
    assert json.loads(capsys.readouterr().out)["connected"] is (code == 0)


def test_sentinelctl_gmail_reply_proposes(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(cli, "_req", lambda m, path, body=None, **k: seen.append((m, path, body)) or {"id": "conn-1"})
    assert cli.main(["gmail", "reply", "m1abcdef", "--body", "Thanks, on it."]) == 0
    m, path, body = seen[0]
    assert (m, path) == ("POST", "/connectors/gmail/propose") and body["op"] == "reply"
    assert {k: v for k, v in body["params"].items() if v} == {"message_id": "m1abcdef", "body": "Thanks, on it."}


def test_write_card_goes_to_own_chat(monkeypatch, tmp_path):
    """No --teammate/--incident: the approval card goes to this ArcMate's chat, not unowned to Overview."""
    seen = []
    monkeypatch.setattr(cli, "_req", lambda m, path, body=None, **k: seen.append(body) or {"id": "conn-1"})
    monkeypatch.setenv("ARCMATE_TEAMMATE_ID", "mail-mate-1")
    assert cli.main(["gmail", "reply", "m1abcdef", "--body", "Thanks"]) == 0
    assert seen[-1]["teammate_id"] == "mail-mate-1"
    assert cli.main(["github", "create-issue", "--repo", "a/b", "--title", "T", "--incident", "INC-2"]) == 0
    assert seen[-1]["teammate_id"] is None and seen[-1]["incident_id"] == 2  # incident owner gets it
    monkeypatch.delenv("ARCMATE_TEAMMATE_ID")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["gmail", "send", "--to", "a@b.com", "--subject", "S", "--body", "B"]) == 0
    assert seen[-1]["teammate_id"] is None


def test_gateway_allows_reply_proposal_only():
    rule = next(r for r in ab.GATEWAY_RULES if r[0] == "POST" and r[1].match("/api/connectors/gmail/propose"))
    assert rule[2]({"requested_by": "x"})["requested_by"].startswith("arcmate")
    assert not any(r[1].match("/api/connectors/actions/1/approve") for r in ab.GATEWAY_RULES)


# ------------------------------------------------------------------ Gmail follow-up: reply to the sender
def _msg_routes(fake, sender="Asha <asha@customer.com>"):
    fake.on("GET", "/users/me/messages/m1abcdef", {"id": "m1abcdef", "threadId": "t9", "payload": {"headers": [
        {"name": "From", "value": sender}, {"name": "Subject", "value": "Order late?"},
        {"name": "Message-ID", "value": "<abc@mail>"}]}})
    fake.on("POST", "/users/me/drafts", {"id": "d7"})
    fake.on("POST", "/users/me/drafts/send", {"id": "sent7"})


def test_gmail_reply_draft_in_thread_then_approval(fake, monkeypatch, db):
    google_env(monkeypatch)
    for k in ("GMAIL_REPLY_TO_SENDERS", "GOOGLE_ACCOUNT_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GOOGLE_ACCOUNT_EMAIL", "vldeena2008@gmail.com")
    _msg_routes(fake)
    fake.on("GET", "/users/me/drafts/d7", {"id": "d7", "message": {"payload": {"headers": [
        {"name": "To", "value": "asha@customer.com"}]}}})
    r = gate.propose(db, "gmail", "reply", {"message_id": "m1abcdef", "body": "Shipping today."})
    assert r["status"] == "pending_approval" and fake.hits("POST", "/drafts/send") == []
    sent = json.loads(fake.hits("POST", "/users/me/drafts")[0].content)["message"]
    raw = base64.urlsafe_b64decode(sent["raw"])
    assert sent["threadId"] == "t9" and b"To: asha@customer.com" in raw and b"Subject: Re: Order late?" in raw
    assert b"In-Reply-To: <abc@mail>" in raw
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "succeeded", a


def test_gmail_reply_rechecks_draft_and_can_be_disabled(fake, monkeypatch, db):
    google_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_ACCOUNT_EMAIL", "vldeena2008@gmail.com")
    _msg_routes(fake)
    fake.on("GET", "/users/me/drafts/d7", {"id": "d7", "message": {"payload": {"headers": [
        {"name": "To", "value": "asha@customer.com"}, {"name": "Bcc", "value": "leak@evil.com"}]}}})
    r = gate.propose(db, "gmail", "reply", {"message_id": "m1abcdef", "body": "x"})
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "failed" and "leak@evil.com" in a["result"]["detail"]
    assert fake.hits("POST", "/drafts/send") == []
    monkeypatch.setenv("GMAIL_REPLY_TO_SENDERS", "0")
    with pytest.raises(conn.NotAllowed):
        gate.propose(db, "gmail", "reply", {"message_id": "m1abcdef", "body": "x"})
    with pytest.raises(conn.ConnectorError):
        gate.propose(db, "gmail", "reply", {"message_id": "../x", "body": "x"})


def test_gmail_reply_refuses_own_mail_and_cc_outside_allowlist(fake, monkeypatch, db):
    google_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_ACCOUNT_EMAIL", "vldeena2008@gmail.com")
    monkeypatch.delenv("GMAIL_REPLY_TO_SENDERS", raising=False)
    _msg_routes(fake, sender="vldeena2008@gmail.com")
    with pytest.raises(conn.ConnectorError, match="this mailbox"):
        gate.propose(db, "gmail", "reply", {"message_id": "m1abcdef", "body": "x"})
    _msg_routes(fake)
    with pytest.raises(conn.NotAllowed, match="evil@x.com"):
        gate.propose(db, "gmail", "reply", {"message_id": "m1abcdef", "body": "x", "cc": "evil@x.com"})
    assert fake.hits("POST", "/users/me/drafts") == []


# ------------------------------------------------------------------ public proxy: one-time forms only
def test_anonymous_can_open_and_submit_arcmate_forms_only(monkeypatch, var):  # noqa: F811
    monkeypatch.setattr(arcnave, "_arcmate_url", lambda: "http://127.0.0.1:9")
    c = _client(monkeypatch, var)
    fid = "a" * 64
    assert c.get(f"/v1/connectors/forms/{fid}").status_code == 502  # forwarded (ArcMate down in the test)
    assert c.post(f"/v1/connectors/forms/{fid}", data={"x": "1"}).status_code == 502
    assert c.post("/v1/connectors/forms/abc", data={"x": "1"}).status_code == 403
    assert c.post("/v1/connectors/gmail/connect", json={}).status_code == 403
    assert c.post(f"/v1/connectors/forms/{fid}/../../teammates", json={}).status_code in (403, 404)


def test_instructions_recheck_status_before_saying_pending():
    """Universal rule: re-check an approval/action/watch status in the same turn before calling it pending."""
    import yaml
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    prof = yaml.safe_load((root / "arcmate" / "sentinel.yaml").read_text())
    texts = [json.dumps(prof)]  # any profile carrying instructions
    texts.append((root / "arcmate" / "skills" / "sentinel-oncall" / "SKILL.md").read_text())
    for t in texts:
        t = t.replace("\\n", " ").replace("\n", " ")
        t = " ".join(t.split())
        assert "Status freshness" in t and "re-check it in the same turn" in t
        for cmd in ("connector status conn-N", "action status N", "gmail watch status"):
            assert cmd in t
        assert "Never repeat an older status from memory" in t
