"""In-app Connect: Sign in with GitHub / Google (mocked OAuth), token fallback, Secret Manager store, disconnect,
rate limits, no secrets in responses or logs, humans only."""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sentinel import connectors as conn
from sentinel.connectors import base, connect, secretstore
from tests.test_connectors import api_client, fake  # noqa: F401  (shared fixtures)

NEW_ENVS = ("GITHUB_ACCOUNT", "GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET", "GOOGLE_REFRESH_CLIENT",
            "GOOGLE_ACCOUNT_EMAIL", "GOOGLE_OAUTH_WEB_CLIENT_ID", "GOOGLE_OAUTH_WEB_CLIENT_SECRET", "K_SERVICE",
            "SENTINEL_SECRET_STORE", "SENTINEL_SECRET_PROJECT", "SENTINEL_PUBLIC_URL")
OAUTH_TOKEN = "gho_" + "B" * 36
G_RT = "1//web-refresh-" + "z" * 30
SECRET_VALUES = (OAUTH_TOKEN, G_RT, "github_pat_" + "C" * 40, "gh-client-secret-123456", "GOCSPX-websecret-123")


@pytest.fixture
def flow(fake, monkeypatch):
    for k in NEW_ENVS:
        monkeypatch.delenv(k, raising=False)
    base.RUNTIME.clear()
    connect.reset()
    secretstore.reset()
    yield fake
    base.RUNTIME.clear()
    connect.reset()


@pytest.fixture
def web(api_client, flow):
    c, api = api_client
    c.follow_redirects = False
    return c, flow


def gh_client(mp):
    mp.setenv("GITHUB_OAUTH_CLIENT_ID", "Iv1.ghclient")
    mp.setenv("GITHUB_OAUTH_CLIENT_SECRET", "gh-client-secret-123456")


def g_client(mp):
    mp.setenv("GOOGLE_OAUTH_WEB_CLIENT_ID", "web.apps.googleusercontent.com")
    mp.setenv("GOOGLE_OAUTH_WEB_CLIENT_SECRET", "GOCSPX-websecret-123")


def no_secrets(text: str) -> None:
    for v in SECRET_VALUES:
        assert v not in text


def github_routes(f, scopes=""):
    f.on("POST", "github.com/login/oauth/access_token", {"access_token": OAUTH_TOKEN, "scope": "repo"})
    f.on("GET", "api.github.com/user", httpx.Response(200, json={"login": "octo"}, headers={"x-oauth-scopes": scopes}))
    f.on("GET", "api.github.com/user/repos", [
        {"full_name": "acme/shop", "private": True, "permissions": {"push": True, "pull": True}},
        {"full_name": "acme/site", "private": False, "permissions": {"pull": True}}])
    f.on("GET", "api.github.com/repos/acme/shop", {"full_name": "acme/shop", "private": True})
    f.on("GET", "api.github.com/repos/acme/site", {"full_name": "acme/site", "private": False})


def test_github_start_needs_oauth_app(web):
    c, _ = web
    r = c.get("/api/connectors/github/start")
    assert r.status_code == 503
    j = r.json()
    assert j["redirect_uri"] == "https://sentinel-529734450503.asia-south1.run.app/api/connectors/github/callback"
    assert "GITHUB_OAUTH_CLIENT_ID" in j["error"] and j["setup_needed"]
    st = c.get("/api/connectors").json()
    gh = next(s for s in st["servers"] if s["name"] == "github")
    assert gh["oauth_ready"] is False and gh["connect"]["kind"] == "oauth" and "open mode" in gh["warning"]


def test_github_sign_in_pick_repos_then_writes_still_need_approval(web, monkeypatch, capsys):
    c, f = web
    gh_client(monkeypatch)
    github_routes(f)
    r = c.get("/api/connectors/github/start", params={"return": "/app/harness/#/connectors"})
    assert r.status_code == 302
    u = urlparse(r.headers["location"])
    q = parse_qs(u.query)
    assert u.netloc == "github.com" and q["scope"] == ["repo"] and q["client_id"] == ["Iv1.ghclient"]
    state = q["state"][0]
    assert c.cookies.get(connect.COOKIE) == state
    # a forged / replayed state is refused
    bad = c.get("/api/connectors/github/callback", params={"code": "x", "state": "forged"})
    assert "error=" in bad.headers["location"] and not base.RUNTIME
    ok = c.get("/api/connectors/github/callback", params={"code": "abc", "state": state})
    assert ok.headers["location"] == "/app/harness/?connected=github#/connectors"
    assert base.RUNTIME["GITHUB_TOKEN"] == OAUTH_TOKEN
    ex = f.hits("POST", "login/oauth/access_token")[0]
    assert b"gh-client-secret-123456" in ex.content and b"code=abc" in ex.content
    again = c.get("/api/connectors/github/callback", params={"code": "abc", "state": state})
    assert "expired" in again.headers["location"]
    st = c.get("/api/connectors/github").json()
    assert st["state"] == "needs_repos" and st["account"] == "octo" and st["can_disconnect"]
    repos = c.get("/api/connectors/github/repos").json()
    assert [x["full_name"] for x in repos["repos"]] == ["acme/shop", "acme/site"]
    assert c.post("/api/connectors/github/repos", json={"repos": ["evil/x"]}).status_code == 403
    r = c.post("/api/connectors/github/repos", json={"repos": ["acme/shop"]})
    assert r.status_code == 200 and r.json()["connector"]["connected"] is True
    assert r.json()["connector"]["config"]["repos"] == ["acme/shop"]
    # connected, but writes are still only proposals waiting for a human
    from sentinel.connectors import gate
    import sentinel.api as api
    p = gate.propose(api.db(), "github", "create_issue", {"repo": "acme/shop", "title": "t"}, "arcmate", "r")
    assert p["status"] == "pending_approval" and not f.hits("POST", "/repos/acme/shop/issues")
    out = capsys.readouterr().out
    assert "[connectors.audit]" in out and "github_connected" in out
    no_secrets(out)
    no_secrets(json.dumps(st) + json.dumps(repos) + c.get("/api/connectors").text)


def test_github_scope_public_repo_when_all_allowed_repos_public(web, monkeypatch):
    c, f = web
    gh_client(monkeypatch)
    monkeypatch.setenv("GITHUB_REPOS", "acme/site")
    f.on("GET", "api.github.com/repos/acme/site", {"full_name": "acme/site", "private": False})
    q = parse_qs(urlparse(c.get("/api/connectors/github/start").headers["location"]).query)
    assert q["scope"] == ["public_repo"]


def test_return_url_cannot_leave_the_app(web, monkeypatch):
    c, f = web
    gh_client(monkeypatch)
    github_routes(f)
    for evil in ("//evil.com/x", "https://evil.com", "/\\evil.com"):
        state = parse_qs(urlparse(c.get("/api/connectors/github/start", params={"return": evil})
                                  .headers["location"]).query)["state"][0]
        loc = c.get("/api/connectors/github/callback", params={"code": "c", "state": state}).headers["location"]
        assert loc.startswith("/app/harness/?connected=github")


def test_format_json_and_agents_refused(web, monkeypatch):
    c, _ = web
    gh_client(monkeypatch)
    g_client(monkeypatch)
    assert c.get("/api/connectors/github/start", params={"format": "json"}).json()["url"].startswith(
        "https://github.com/login/oauth/authorize?")
    from sentinel.connectors.agent_auth import HEADER
    ag = {HEADER: "agent-secret-for-tests-0123456789", "X-Sentinel-Agent": "arcmate"}
    assert c.get("/api/connectors/github/start", headers=ag).status_code == 403
    assert c.get("/api/connectors/google/start", headers=ag).status_code == 403
    assert c.post("/api/connectors/github/connect", headers=ag, json={"token": "x", "repos": []}).status_code == 403
    assert c.post("/api/connectors/github/disconnect", headers=ag).status_code == 403
    assert c.post("/api/connectors/github/repos", headers=ag, json={"repos": []}).status_code == 403
    from sentinel.agents import arcmate_backend as ab
    match = lambda m, p: any(r[0] == m and r[1].match(p) for r in ab.GATEWAY_RULES)  # noqa: E731
    for m, p in (("GET", "/api/connectors/github/start"), ("POST", "/api/connectors/github/connect"),
                 ("POST", "/api/connectors/gmail/disconnect"), ("GET", "/api/connectors/google/start"),
                 ("POST", "/api/connectors/github/repos")):
        assert not match(m, p)


def test_google_sign_in_connects_gmail_and_drive(web, monkeypatch, capsys):
    c, f = web
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "installed.apps.googleusercontent.com")  # deploy installed client: ignored
    g_client(monkeypatch)
    r = c.get("/api/connectors/google/start", params={"connector": "drive", "return": "/app/harness/#/connectors"})
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert set(q["scope"][0].split()) == set(connect.G_SCOPES)
    assert q["redirect_uri"] == ["https://sentinel-529734450503.asia-south1.run.app/api/connectors/google/callback"]

    def token(req):
        body = parse_qs(req.content.decode())
        if body.get("grant_type") == ["authorization_code"]:
            assert body["client_id"] == ["web.apps.googleusercontent.com"]
            return {"access_token": "ya29.first-access-0123456789", "refresh_token": G_RT, "expires_in": 3600,
                    "scope": " ".join(connect.G_SCOPES)}
        assert body["refresh_token"] == [G_RT] and body["client_id"] == ["web.apps.googleusercontent.com"]
        return {"access_token": "ya29.refreshed-0123456789", "expires_in": 3600}
    f.on("POST", "oauth2.googleapis.com/token", token)
    f.on("GET", "/users/me/profile", {"emailAddress": "me@acme.com", "messagesTotal": 3})
    f.on("GET", "/drive/v3/about", {"user": {"emailAddress": "me@acme.com"}})
    loc = c.get("/api/connectors/google/callback", params={"code": "gc", "state": q["state"][0]}).headers["location"]
    assert loc == "/app/harness/?connected=google#/connectors"
    st = {s["name"]: s for s in c.get("/api/connectors?refresh=1").json()["servers"]}
    assert st["gmail"]["connected"] and st["drive"]["connected"] and st["gmail"]["account"] == "me@acme.com"
    assert st["gmail"]["config"]["send_allowlist"] == ["me@acme.com"]  # default: only yourself
    assert conn.get("gmail").allowed("me@acme.com") and not conn.get("gmail").allowed("x@evil.com")
    monkeypatch.setenv("GMAIL_SEND_ALLOWLIST", "oncall@acme.com")
    assert conn.get("gmail").allowlist() == ["oncall@acme.com"]
    out = capsys.readouterr().out
    assert "google_connected" in out
    no_secrets(out + json.dumps(st))


def test_google_missing_scope_is_refused(web, monkeypatch):
    c, f = web
    g_client(monkeypatch)
    q = parse_qs(urlparse(c.get("/api/connectors/google/start").headers["location"]).query)
    f.on("POST", "oauth2.googleapis.com/token", {"access_token": "ya29.a-0123456789", "refresh_token": G_RT,
                                                  "scope": connect.G_SCOPES[0]})
    loc = c.get("/api/connectors/google/callback", params={"code": "gc", "state": q["state"][0]}).headers["location"]
    assert "error=" in loc and "drive.readonly" in loc and "GOOGLE_REFRESH_TOKEN" not in base.RUNTIME


def test_google_start_needs_web_client(web):
    c, _ = web
    r = c.get("/api/connectors/google/start", params={"connector": "gmail"})
    assert r.status_code == 503 and "GOOGLE_OAUTH_WEB_CLIENT_ID" in r.json()["error"]
    assert r.json()["redirect_uri"].endswith("/api/connectors/google/callback")


def test_token_fallback_refuses_broad_classic_and_never_echoes(web, monkeypatch):
    c, f = web
    github_routes(f, scopes="repo, delete_repo, admin:org")
    r = c.post("/api/connectors/github/connect", json={"token": "ghp_" + "D" * 36, "repos": ["acme/shop"]})
    assert r.status_code == 422 and "delete_repo" in r.json()["error"] and "ghp_" not in r.text
    github_routes(f, scopes="")
    pat = "github_pat_" + "C" * 40
    r = c.post("/api/connectors/github/connect", json={"token": pat, "repos": ["acme/nope"]})
    assert r.status_code == 403 and pat not in r.text
    r = c.post("/api/connectors/github/connect", json={"token": pat, "repos": ["acme/shop"]})
    assert r.status_code == 200 and r.json()["connector"]["connected"] and pat not in r.text
    assert base.RUNTIME["GITHUB_TOKEN"] == pat


def test_disconnect_runtime_only(web, monkeypatch):
    c, f = web
    github_routes(f)
    pat = "github_pat_" + "C" * 40
    c.post("/api/connectors/github/connect", json={"token": pat, "repos": ["acme/shop"]})
    r = c.post("/api/connectors/github/disconnect")
    assert r.status_code == 200 and r.json()["connector"]["state"] == "not_connected"
    assert "GITHUB_TOKEN" not in base.RUNTIME
    monkeypatch.setenv("GITHUB_TOKEN", pat)  # set by the deploy: the UI cannot remove it
    r = c.post("/api/connectors/github/disconnect")
    assert r.status_code == 409 and "remove" in r.json()["error"]
    assert c.post("/api/connectors/gmail/disconnect").status_code == 409


def test_connect_rate_limited(web):
    c, f = web
    f.on("GET", "api.github.com/user", httpx.Response(401, json={"message": "Bad credentials"}))
    codes = [c.post("/api/connectors/github/connect", json={"token": "github_pat_x" + str(i) * 30,
                                                            "repos": ["a/b"]}).status_code for i in range(7)]
    assert codes[:5] == [401] * 5 and codes[5] == 429


# ------------------------------------------------------------------------------------------ Secret Manager
class SM:
    """A tiny Secret Manager fake: secrets -> list of [version, state, data]."""

    def __init__(self, f):
        self.s: dict[str, list] = {}
        f.on("GET", "metadata.google.internal", {"access_token": "ya29.sa-token-0123456789", "expires_in": 300})
        f.on("POST", "secretmanager.googleapis.com", self.post)
        f.on("GET", "secretmanager.googleapis.com", self.get)

    def post(self, req):
        path = req.url.path.split("/projects/p/")[1]
        if path == "secrets":
            sid = req.url.params["secretId"]
            if sid in self.s:
                return httpx.Response(409, json={})
            self.s[sid] = []
            return {"name": f"projects/p/secrets/{sid}"}
        if path.endswith(":addVersion"):
            sid = path.split("/")[1].split(":")[0]
            if sid not in self.s:
                return httpx.Response(404, json={"error": {"message": "not found"}})
            v = str(len(self.s[sid]) + 1)
            self.s[sid].append([v, "ENABLED", base64.b64decode(json.loads(req.content)["payload"]["data"]).decode()])
            return {"name": f"projects/p/secrets/{sid}/versions/{v}"}
        if path.endswith(":disable"):
            sid, v = path.split("/")[1], path.split("/")[3].split(":")[0]
            for row in self.s[sid]:
                if row[0] == v:
                    row[1] = "DISABLED"
            return {}
        return httpx.Response(400, json={})

    def get(self, req):
        path = req.url.path.split("/projects/p/")[1]
        sid = path.split("/")[1]
        if sid not in self.s:
            return httpx.Response(404, json={"error": {"message": "not found"}})
        if path.endswith("versions/latest:access"):
            live = [r for r in self.s[sid] if r[1] == "ENABLED"]
            if not live or self.s[sid][-1][1] != "ENABLED":
                return httpx.Response(400, json={"error": {"message": "disabled"}})
            return {"payload": {"data": base64.b64encode(live[-1][2].encode()).decode()}}
        return {"versions": [{"name": f"projects/p/secrets/{sid}/versions/{r[0]}"} for r in self.s[sid]
                             if r[1] == "ENABLED"]}


def test_secret_manager_put_load_remove(flow, monkeypatch, capsys):
    monkeypatch.setenv("SENTINEL_SECRET_STORE", "gsm")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    sm = SM(flow)
    pat = "github_pat_" + "C" * 40
    assert secretstore.put({"GITHUB_TOKEN": "github_pat_old" + "x" * 30, "NOT_ALLOWED": "x"})["persisted"]
    secretstore.put({"GITHUB_TOKEN": pat, "GITHUB_REPOS": "acme/shop"})
    assert "NOT_ALLOWED" not in sm.s
    assert [r[1] for r in sm.s["GITHUB_TOKEN"]] == ["DISABLED", "ENABLED"]  # only one live version
    auth = flow.hits("POST", "secretmanager.googleapis.com")[0].headers["authorization"]
    assert auth == "Bearer ya29.sa-token-0123456789"
    # restart: memory is gone, Secret Manager brings the connection back
    base.RUNTIME.clear()
    got = secretstore.load_persisted()
    assert set(got["loaded"]) == {"GITHUB_TOKEN", "GITHUB_REPOS"} and base.env("GITHUB_TOKEN") == pat
    # env wins over the stored value at startup
    base.RUNTIME.clear()
    monkeypatch.setenv("GITHUB_REPOS", "acme/infra")
    assert "GITHUB_REPOS" not in secretstore.load_persisted()["loaded"]
    secretstore.remove(["GITHUB_TOKEN"])
    assert all(r[1] == "DISABLED" for r in sm.s["GITHUB_TOKEN"]) and not base.env("GITHUB_TOKEN")
    base.RUNTIME.clear()
    assert "GITHUB_TOKEN" not in secretstore.load_persisted()["loaded"]
    out = capsys.readouterr().out
    assert "secret_version_added secret=GITHUB_TOKEN" in out
    assert pat not in out and "github_pat_old" not in out


def test_secret_manager_403_explains_iam(flow, monkeypatch):
    monkeypatch.setenv("SENTINEL_SECRET_STORE", "gsm")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "p")
    flow.on("GET", "metadata.google.internal", {"access_token": "ya29.sa-token-0123456789", "expires_in": 300})
    flow.on("POST", "secretmanager.googleapis.com", httpx.Response(403, json={"error": {"message": "denied"}}))
    with pytest.raises(secretstore.StoreError) as e:
        secretstore.put({"GITHUB_TOKEN": "github_pat_" + "C" * 40})
    assert "roles/secretmanager" in str(e.value) and "GITHUB_TOKEN" not in base.RUNTIME


def test_memory_only_outside_cloud_run(flow):
    assert not secretstore.enabled()
    assert secretstore.put({"GITHUB_TOKEN": "github_pat_" + "C" * 40})["persisted"] is False
    assert not flow.hits("POST", "secretmanager.googleapis.com")
