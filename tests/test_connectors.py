"""Real connectors (GitHub, Gmail, Drive): mocked HTTP, approval gate on writes, allowlists, not-connected state."""
from __future__ import annotations

import base64
import json
import os

import httpx
import pytest

os.environ.setdefault("SENTINEL_LLM_DISABLED", "1")

from sentinel import connectors as conn  # noqa: E402
from sentinel.brain_db import BrainDB  # noqa: E402
from sentinel.connectors import base, gate  # noqa: E402

ENVS = ("GITHUB_TOKEN", "GITHUB_REPOS", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN",
        "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN", "GMAIL_SEND_ALLOWLIST", "GMAIL_QUERY_SCOPE",
        "DRIVE_CLIENT_ID", "DRIVE_CLIENT_SECRET", "DRIVE_REFRESH_TOKEN", "DRIVE_FOLDER_ID", "DRIVE_UPLOAD_FOLDER_ID",
        "SENTINEL_AGENT_SECRET")
GH_TOKEN = "github_pat_" + "A" * 40
RT = "1//refresh-" + "x" * 30


class Fake:
    """Records requests and answers from a route table: (method, url-substring) -> response or callable."""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.routes: list[tuple[str, str, object]] = []

    def on(self, method: str, frag: str, resp):
        self.routes.insert(0, (method, frag, resp))
        return self

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        for m, frag, resp in self.routes:
            if req.method == m and frag in str(req.url):
                r = resp(req) if callable(resp) else resp
                if isinstance(r, httpx.Response):
                    return r
                return httpx.Response(200, json=r)
        return httpx.Response(404, json={"message": "Not Found"})

    def hits(self, method: str, frag: str) -> list[httpx.Request]:
        return [r for r in self.calls if r.method == method and frag in str(r.url)]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    for k in ENVS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    f = Fake()
    f.on("POST", "oauth2.googleapis.com/token", {"access_token": "ya29.test-access-token-0123456789", "expires_in": 3600})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(f))
    conn.reset()
    gate.CARD_HOOKS.clear()
    yield f
    conn.reset()
    gate.CARD_HOOKS.clear()


@pytest.fixture
def db(tmp_path):
    return BrainDB(str(tmp_path / "b.db"))


def gh_env(mp):
    mp.setenv("GITHUB_TOKEN", GH_TOKEN)
    mp.setenv("GITHUB_REPOS", "acme/shop, acme/infra")


def google_env(mp):
    mp.setenv("GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    mp.setenv("GOOGLE_CLIENT_SECRET", "GOCSPX-secretsecret")
    mp.setenv("GOOGLE_REFRESH_TOKEN", RT)


# ------------------------------------------------------------------------------------------ not connected
def test_not_connected_without_env(fake):
    st = {s["name"]: s for s in conn.statuses()}
    assert set(st) == {"github", "gmail", "drive"}
    for s in st.values():
        assert s["connected"] is False and s["state"] == "not_connected"
        assert s["label"] == "Not connected – setup needed" and s["missing_env"]
    assert "GITHUB_TOKEN" in st["github"]["missing_env"]
    assert fake.calls == []  # no network without credentials
    with pytest.raises(conn.NotConnected):
        conn.get("github").read("issues", {})


def test_env_set_but_health_fails_is_not_connected(fake, monkeypatch):
    gh_env(monkeypatch)
    fake.on("GET", "/repos/acme/shop", httpx.Response(401, json={"message": "Bad credentials"}))
    s = conn.get("github").status()
    assert s["connected"] is False and s["state"] == "error" and "Bad credentials" in s["detail"]
    assert GH_TOKEN not in json.dumps(s)


def test_connected_when_health_passes(fake, monkeypatch):
    gh_env(monkeypatch)
    google_env(monkeypatch)
    fake.on("GET", "/repos/acme/", lambda r: {"full_name": r.url.path.split("/repos/")[1]})
    fake.on("GET", "gmail/v1/users/me/profile", {"messagesTotal": 12})
    fake.on("GET", "drive/v3/about", {"user": {"emailAddress": "me@x.com"}})
    st = {s["name"]: s for s in conn.statuses()}
    assert all(s["connected"] and s["label"] == "Connected" for s in st.values()), st
    assert st["github"]["config"]["repos"] == ["acme/shop", "acme/infra"]
    assert fake.hits("GET", "/repos/acme/shop")[0].headers["authorization"] == f"Bearer {GH_TOKEN}"
    blob = json.dumps(st)
    for secret in (GH_TOKEN, RT, "GOCSPX-secretsecret", "ya29."):
        assert secret not in blob
    # health is cached: a second status() does not hit the network again
    n = len(fake.calls)
    conn.statuses()
    assert len(fake.calls) == n


# ------------------------------------------------------------------------------------------ GitHub reads
def test_github_reads(fake, monkeypatch):
    gh_env(monkeypatch)
    gh = conn.get("github")
    fake.on("GET", "/repos/acme/shop/issues", [
        {"number": 1, "title": "bug", "state": "open", "user": {"login": "a"}, "labels": [{"name": "p1"}]},
        {"number": 2, "title": "a PR", "pull_request": {}}])
    r = gh.read("issues", {"repo": "acme/shop"})
    assert [i["number"] for i in r["issues"]] == [1] and r["issues"][0]["labels"] == ["p1"]
    fake.on("GET", "/repos/acme/shop/pulls", [{"number": 3, "title": "fix", "head": {"ref": "f", "sha": "abc"},
                                               "base": {"ref": "main"}}])
    assert gh.read("pulls", {"repo": "acme/shop"})["pulls"][0]["head"] == "f"
    fake.on("GET", "/repos/acme/shop/contents/README.md", {
        "encoding": "base64", "content": base64.b64encode(b"# Shop\n").decode(), "sha": "s1"})
    assert gh.read("file", {"repo": "acme/shop", "path": "README.md"})["text"] == "# Shop\n"
    fake.on("GET", "/commits/main/check-runs", {"check_runs": [
        {"name": "test", "status": "completed", "conclusion": "failure"}]})
    fake.on("GET", "/commits/main/status", {"state": "success", "statuses": []})
    ci = gh.read("ci", {"repo": "acme/shop", "ref": "main"})
    assert ci["overall"] == "failure" and ci["checks"][0]["name"] == "test"


def test_github_repo_allowlist(fake, monkeypatch):
    gh_env(monkeypatch)
    gh = conn.get("github")
    with pytest.raises(conn.NotAllowed):
        gh.read("issues", {"repo": "evil/repo"})
    with pytest.raises(conn.ConnectorError):
        gh.read("file", {"repo": "acme/shop", "path": "../../etc/passwd"})
    assert fake.calls == []


# ------------------------------------------------------------------------------------------ approval gate
def test_github_write_needs_approval_then_runs_once(fake, monkeypatch, db):
    gh_env(monkeypatch)
    cards = []
    gate.CARD_HOOKS.append(lambda a, phase: cards.append((phase, a["status"])))
    fake.on("POST", "/repos/acme/shop/issues", httpx.Response(201, json={"number": 9, "html_url": "https://gh/9"}))
    r = gate.propose(db, "github", "create_issue", {"repo": "acme/shop", "title": "Payments outage", "body": "x"})
    assert r["status"] == "pending_approval" and r["approval_required"] and r["action_id"].startswith("conn-")
    assert fake.hits("POST", "/issues") == []  # nothing written before a human OK
    assert cards == [("approval", "pending_approval")]
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "succeeded" and a["result"]["number"] == 9 and a["decided_by"] == "alice"
    assert json.loads(fake.hits("POST", "/repos/acme/shop/issues")[0].content)["title"] == "Payments outage"
    with pytest.raises(ValueError):
        gate.approve(db, r["id"], "alice")  # never twice
    assert len(fake.hits("POST", "/issues")) == 1
    assert cards[-1] == ("result", "succeeded")


def test_reject_never_writes(fake, monkeypatch, db):
    gh_env(monkeypatch)
    r = gate.propose(db, "github", "comment", {"repo": "acme/infra", "number": 4, "body": "hello"})
    a = gate.reject(db, r["id"], "bob", "no")
    assert a["status"] == "rejected"
    with pytest.raises(ValueError):
        gate.approve(db, r["id"], "bob")
    assert fake.hits("POST", "/comments") == []


def test_write_to_unlisted_repo_is_refused_at_proposal(fake, monkeypatch, db):
    gh_env(monkeypatch)
    with pytest.raises(conn.NotAllowed):
        gate.propose(db, "github", "create_issue", {"repo": "other/repo", "title": "t"})
    assert gate.list_actions(db) == []


def test_killswitch_and_expiry_block_writes(fake, monkeypatch, db):
    gh_env(monkeypatch)

    class Safe:
        killswitch = False
        def record(self, *a, **k): pass
    safe = Safe()
    r = gate.propose(db, "github", "comment", {"repo": "acme/shop", "number": 1, "body": "b"}, safe=safe)
    safe.killswitch = True
    with pytest.raises(PermissionError):
        gate.approve(db, r["id"], "x", safe=safe)
    with pytest.raises(conn.ConnectorError):
        gate.propose(db, "github", "comment", {"repo": "acme/shop", "number": 1, "body": "b"}, safe=safe)
    safe.killswitch = False
    monkeypatch.setattr(gate, "TTL_S", -1)
    with pytest.raises(ValueError, match="expired"):
        gate.approve(db, r["id"], "x", safe=safe)
    assert fake.hits("POST", "/comments") == []


def test_write_rate_limit(fake, monkeypatch, db):
    gh_env(monkeypatch)
    monkeypatch.setattr(gate, "RATE_N", 2)
    for _ in range(2):
        gate.propose(db, "github", "comment", {"repo": "acme/shop", "number": 1, "body": "b"})
    with pytest.raises(conn.ConnectorError) as e:
        gate.propose(db, "github", "comment", {"repo": "acme/shop", "number": 1, "body": "b"})
    assert e.value.status == 429


# ------------------------------------------------------------------------------------------ Gmail
def _gmail_routes(fake):
    fake.on("GET", "/users/me/messages?", {"messages": [{"id": "m1abcdef"}]})
    fake.on("GET", "/users/me/messages/m1abcdef", lambda r: {
        "id": "m1abcdef", "threadId": "t1", "snippet": "pool timeout",
        "payload": {"headers": [{"name": "Subject", "value": "Alert"}, {"name": "From", "value": "mon@x.com"}],
                    "mimeType": "text/plain",
                    "body": {"data": base64.urlsafe_b64encode(b"payments pool exhausted").decode()}}})


def test_gmail_search_and_read(fake, monkeypatch):
    google_env(monkeypatch)
    _gmail_routes(fake)
    g = conn.get("gmail")
    r = g.read("search", {"q": "from:mon"})
    assert r["messages"][0]["subject"] == "Alert"
    assert g.read("read", {"id": "m1abcdef"})["body"] == "payments pool exhausted"
    tok = fake.hits("POST", "oauth2.googleapis.com/token")
    assert len(tok) == 1 and b"grant_type=refresh_token" in tok[0].content  # access token cached


def test_gmail_query_scope_limits_reads(fake, monkeypatch):
    google_env(monkeypatch)
    monkeypatch.setenv("GMAIL_QUERY_SCOPE", "label:sentinel")
    _gmail_routes(fake)
    g = conn.get("gmail")
    with pytest.raises(conn.NotAllowed):
        g.read("read", {"id": "m1abcdef"})  # not returned by a scoped search yet
    g.read("search", {"q": "pool"})
    q = fake.hits("GET", "/users/me/messages?")[0].url.params["q"]
    assert q == "(label:sentinel) pool"
    assert g.read("read", {"id": "m1abcdef"})["subject"] == "Alert"


def test_gmail_send_allowlist_draft_then_approval(fake, monkeypatch, db):
    google_env(monkeypatch)
    monkeypatch.setenv("GMAIL_SEND_ALLOWLIST", "oncall@acme.com,@ops.acme.com")
    fake.on("POST", "/users/me/drafts", {"id": "d1"})
    fake.on("GET", "/users/me/drafts/d1", {"id": "d1", "message": {"payload": {"headers": [
        {"name": "To", "value": "oncall@acme.com, b@ops.acme.com"}]}}})
    fake.on("POST", "/users/me/drafts/send", {"id": "sent1"})
    with pytest.raises(conn.NotAllowed, match="evil@x.com"):
        gate.propose(db, "gmail", "send", {"to": ["oncall@acme.com", "evil@x.com"], "subject": "s", "body": "b"})
    assert fake.hits("POST", "/drafts") == []  # refused before any draft is made
    r = gate.propose(db, "gmail", "send", {"to": "oncall@acme.com, b@ops.acme.com", "subject": "INC-1", "body": "hi"})
    assert r["status"] == "pending_approval"
    assert len(fake.hits("POST", "/users/me/drafts")) == 1 and fake.hits("POST", "/drafts/send") == []
    raw = json.loads(fake.hits("POST", "/users/me/drafts")[0].content)["message"]["raw"]
    assert b"To: oncall@acme.com, b@ops.acme.com" in base64.urlsafe_b64decode(raw)
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "succeeded" and json.loads(fake.hits("POST", "/drafts/send")[0].content) == {"id": "d1"}


def test_gmail_allowlist_rechecked_at_send(fake, monkeypatch, db):
    google_env(monkeypatch)
    monkeypatch.setenv("GMAIL_SEND_ALLOWLIST", "oncall@acme.com")
    fake.on("POST", "/users/me/drafts", {"id": "d2"})
    # the draft was edited by hand after the proposal and now has an extra recipient
    fake.on("GET", "/users/me/drafts/d2", {"id": "d2", "message": {"payload": {"headers": [
        {"name": "To", "value": "oncall@acme.com"}, {"name": "Bcc", "value": "leak@evil.com"}]}}})
    r = gate.propose(db, "gmail", "send", {"to": "oncall@acme.com", "subject": "s", "body": "b"})
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "failed" and "leak@evil.com" in a["result"]["detail"]
    assert fake.hits("POST", "/drafts/send") == []


def test_gmail_send_disabled_without_allowlist_and_reject_deletes_draft(fake, monkeypatch, db):
    google_env(monkeypatch)
    with pytest.raises(conn.NotAllowed, match="empty"):
        gate.propose(db, "gmail", "send", {"to": "a@b.com", "subject": "s", "body": "b"})
    monkeypatch.setenv("GMAIL_SEND_ALLOWLIST", "a@b.com")
    fake.on("POST", "/users/me/drafts", {"id": "d3"})
    fake.on("DELETE", "/users/me/drafts/d3", httpx.Response(204))
    r = gate.propose(db, "gmail", "send", {"to": "a@b.com", "subject": "s", "body": "b"})
    gate.reject(db, r["id"], "bob")
    assert len(fake.hits("DELETE", "/drafts/d3")) == 1


# ------------------------------------------------------------------------------------------ Drive
def test_drive_search_read_and_upload_gate(fake, monkeypatch, db):
    google_env(monkeypatch)
    monkeypatch.setenv("DRIVE_FOLDER_ID", "folder123")
    d = conn.get("drive")
    fake.on("GET", "/drive/v3/files?", {"files": [{"id": "f1abcdef", "name": "postmortem"}]})
    assert d.read("search", {"q": "post'mortem"})["files"][0]["id"] == "f1abcdef"
    q = fake.hits("GET", "/drive/v3/files?")[0].url.params["q"]
    assert "'folder123' in parents" in q and "post\\'mortem" in q
    fake.on("GET", "/drive/v3/files/f1abcdef?", {"id": "f1abcdef", "name": "pm", "parents": ["folder123"],
                                                 "mimeType": "application/vnd.google-apps.document"})
    fake.on("GET", "/files/f1abcdef/export", httpx.Response(200, content=b"root cause: pool"))
    assert d.read("read", {"id": "f1abcdef"})["text"] == "root cause: pool"
    fake.on("GET", "/drive/v3/files/f2abcdef?", {"id": "f2abcdef", "parents": ["elsewhere"], "mimeType": "text/plain"})
    with pytest.raises(conn.NotAllowed):
        d.read("read", {"id": "f2abcdef"})
    fake.on("POST", "upload/drive/v3/files", {"id": "new1", "name": "r.md", "webViewLink": "https://drive/new1"})
    with pytest.raises(conn.NotAllowed):
        gate.propose(db, "drive", "upload_report", {"name": "r", "content": "# r", "folder_id": "otherfolder"})
    r = gate.propose(db, "drive", "upload_report", {"name": "r", "content": "# report"})
    assert r["preview"]["name"] == "r.md" and fake.hits("POST", "upload/drive") == []
    a = gate.approve(db, r["id"], "alice")
    assert a["status"] == "succeeded" and a["result"]["url"] == "https://drive/new1"
    up = fake.hits("POST", "upload/drive/v3/files")[0]
    assert b'"parents": ["folder123"]' in up.content and b"# report" in up.content


# ------------------------------------------------------------------------------------------ API + gateway
@pytest.fixture
def api_client(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("SENTINEL_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("SENTINEL_ENGINE", "0")
    monkeypatch.setenv("SENTINEL_OPEN", "1")
    monkeypatch.delenv("SENTINEL_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("SENTINEL_AGENT_SECRET", "agent-secret-for-tests-0123456789")
    from fastapi.testclient import TestClient
    import sentinel.api as api
    api.ENGINE = None
    with TestClient(api.app) as c:
        yield c, api


def test_api_status_public_reads_agent_only_and_approval(api_client, monkeypatch, fake):
    c, api = api_client
    from sentinel.connectors.agent_auth import HEADER
    st = c.get("/api/connectors").json()
    assert st["managed"] and {s["name"] for s in st["servers"]} == {"github", "gmail", "drive"}
    assert all(s["label"] == "Not connected – setup needed" for s in st["servers"])
    gh_env(monkeypatch)
    conn.reset()
    fake.on("GET", "/repos/acme/", {"full_name": "acme/shop"})
    fake.on("GET", "/repos/acme/shop/issues", [{"number": 1, "title": "t"}])
    body = {"op": "issues", "params": {"repo": "acme/shop"}}
    # anonymous visitor in open mode: no reads of private data, no proposals
    assert c.post("/api/connectors/github/read", json=body).status_code == 403
    assert c.post("/api/connectors/github/read", json=body, headers={HEADER: "wrong"}).status_code == 403
    ag = {HEADER: "agent-secret-for-tests-0123456789", "X-Sentinel-Agent": "arcmate"}
    assert c.post("/api/connectors/github/read", json=body, headers=ag).json()["result"]["issues"][0]["number"] == 1
    r = c.post("/api/connectors/github/propose", headers=ag, json={
        "op": "create_issue", "params": {"repo": "acme/shop", "title": "t"}}).json()
    assert r["status"] == "pending_approval"
    bad = c.post("/api/connectors/github/propose", headers=ag, json={
        "op": "create_issue", "params": {"repo": "evil/x", "title": "t"}})
    assert bad.status_code == 403
    # the agent can never approve; a person (open mode) can
    assert c.post(f"/api/connectors/actions/{r['id']}/approve", headers=ag, json={}).status_code == 403
    fake.on("POST", "/repos/acme/shop/issues", httpx.Response(201, json={"number": 5}))
    a = c.post(f"/api/connectors/actions/{r['id']}/approve", json={"approved": True}).json()
    assert a["status"] == "succeeded"
    assert c.get(f"/api/connectors/actions/{r['id']}").json()["status"] == "succeeded"
    assert "params" not in c.get("/api/connectors/actions").json()[0]


def test_report_email_goes_through_approval(api_client, monkeypatch, fake):
    c, api = api_client
    from sentinel.connectors.agent_auth import HEADER
    google_env(monkeypatch)
    monkeypatch.setenv("GMAIL_SEND_ALLOWLIST", "oncall@acme.com")
    fake.on("POST", "/users/me/drafts", {"id": "d9"})
    iid = api.engine().db.create_incident("payments: down", "sev1", ["payments"], 90)
    ag = {HEADER: "agent-secret-for-tests-0123456789"}
    assert c.post("/api/connectors/report", json={"incident_id": iid, "connector": "gmail",
                                                  "to": ["oncall@acme.com"]}).status_code == 403
    r = c.post("/api/connectors/report", headers=ag, json={"incident_id": iid, "connector": "gmail",
                                                           "to": ["oncall@acme.com"]}).json()
    assert r["status"] == "pending_approval" and "INC-%s" % iid in r["preview"]["subject"]
    raw = json.loads(fake.hits("POST", "/users/me/drafts")[0].content)["message"]["raw"]
    assert b"incident-INC-%d-report.md" % iid in base64.urlsafe_b64decode(raw)
    assert fake.hits("POST", "/drafts/send") == []
    r2 = c.post("/api/connectors/report", headers=ag, json={"incident_id": iid, "connector": "gmail",
                                                            "to": ["x@evil.com"]})
    assert r2.status_code == 403


def test_gateway_forwards_connector_reads_and_proposals_never_approvals():
    from sentinel.agents import arcmate_backend as ab
    ok = [("GET", "/api/connectors"), ("GET", "/api/connectors/gmail"), ("POST", "/api/connectors/github/read"),
          ("POST", "/api/connectors/drive/propose"), ("POST", "/api/connectors/report"),
          ("GET", "/api/connectors/actions/3")]
    no = [("POST", "/api/connectors/actions/3/approve"), ("POST", "/api/connectors/actions/3/reject"),
          ("POST", "/api/connectors/evil/read")]
    match = lambda m, p: any(r[0] == m and r[1].match(p) for r in ab.GATEWAY_RULES)  # noqa: E731
    assert all(match(m, p) for m, p in ok)
    assert not any(match(m, p) for m, p in no)
    from sentinel.connectors.agent_auth import HEADER
    assert HEADER in ab._admin_headers()


def test_redact_scrubs_tokens(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", GH_TOKEN)
    s = base.redact(f"auth {GH_TOKEN} and ya29.abcdefghijklmnopqrstuvwxyz and {RT}")
    assert GH_TOKEN not in s and "ya29.abc" not in s and RT not in s


def test_cli_builds_proposals(monkeypatch, capsys):
    from sentinel import cli
    sent = []
    monkeypatch.setattr(cli, "_req", lambda m, p, params=None, body=None, timeout=30: sent.append((m, p, body)) or
                        {"status": "pending_approval"})
    cli.main(["github", "create-issue", "--repo", "acme/shop", "--title", "T", "--labels", "a,b", "--incident", "INC-3"])
    cli.main(["gmail", "send", "--to", "a@b.com,c@d.com", "--subject", "S", "--body", "B"])
    cli.main(["report", "upload", "INC-4"])
    cli.main(["github", "issues", "--repo", "acme/shop"])
    assert sent[0][1] == "/connectors/github/propose" and sent[0][2]["incident_id"] == 3
    assert sent[0][2]["params"]["labels"] == ["a", "b"] and sent[0][2]["op"] == "create_issue"
    assert sent[1][2]["params"]["to"] == ["a@b.com", "c@d.com"]
    assert sent[2] == ("POST", "/connectors/report", {"incident_id": 4, "connector": "drive", "teammate_id": None,
                                                      "reason": ""})
    assert sent[3][1] == "/connectors/github/read" and sent[3][2]["op"] == "issues"


def test_arcnave_card_shape(fake, monkeypatch, db):
    gh_env(monkeypatch)
    r = gate.propose(db, "github", "create_issue", {"repo": "acme/shop", "title": "T"})
    ev = gate.arcnave_card(gate.get_action(db, r["id"]))
    assert ev["kind"] == "approval" and ev["approval"]["approve_url"] == f"/api/connectors/actions/{r['id']}/approve"
    assert ev["approval"]["action_id"] == f"conn-{r['id']}" and "acme/shop" in ev["data"]["full"]
