"""User OAuth connections survive a redeploy: callback -> Secret Manager, startup load (with retries), periodic
re-sync, disconnect removes them everywhere."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx

from sentinel import connectors as conn
from sentinel.connectors import base, connect, secretstore
from tests.test_connect_flow import G_RT, SM, flow, g_client, no_secrets, web  # noqa: F401
from tests.test_connectors import api_client, fake  # noqa: F401


def _gsm(mp):
    mp.setenv("SENTINEL_SECRET_STORE", "gsm")
    mp.setenv("GOOGLE_CLOUD_PROJECT", "p")
    mp.setattr(secretstore, "_sleep", lambda s: None)


def _google_sign_in(c, f, mp):
    g_client(mp)
    q = parse_qs(urlparse(c.get("/api/connectors/google/start", params={"connector": "gmail"})
                          .headers["location"]).query)

    def token(req):
        body = parse_qs(req.content.decode())
        if body.get("grant_type") == ["authorization_code"]:
            return {"access_token": "ya29.first-access-0123456789", "refresh_token": G_RT, "expires_in": 3600,
                    "scope": " ".join(connect.G_SCOPES)}
        return {"access_token": "ya29.refreshed-0123456789", "expires_in": 3600}
    f.on("POST", "oauth2.googleapis.com/token", token)
    f.on("GET", "/users/me/profile", {"emailAddress": "vldeena2008@gmail.com", "messagesTotal": 3})
    f.on("GET", "/drive/v3/about", {"user": {"emailAddress": "vldeena2008@gmail.com"}})
    r = c.get("/api/connectors/google/callback", params={"code": "gc", "state": q["state"][0]})
    assert r.status_code == 302 and "connected=google" in r.headers["location"]


def _status(c):
    return {s["name"]: s for s in c.get("/api/connectors?refresh=1").json()["servers"]}


def test_google_sign_in_survives_redeploy_and_disconnect_clears_it(web, monkeypatch, capsys):
    c, f = web
    _gsm(monkeypatch)
    sm = SM(f)
    _google_sign_in(c, f, monkeypatch)
    for n in ("GOOGLE_REFRESH_TOKEN", "GOOGLE_REFRESH_CLIENT", "GOOGLE_ACCOUNT_EMAIL"):
        assert [r[1] for r in sm.s[n]] == ["ENABLED"], n
    assert sm.s["GOOGLE_REFRESH_TOKEN"][0][2] == G_RT and sm.s["GOOGLE_ACCOUNT_EMAIL"][0][2] == "vldeena2008@gmail.com"
    # redeploy: a new process has no memory; startup loads from Secret Manager
    base.RUNTIME.clear()
    conn.reset()
    assert not _status(c)["gmail"]["connected"]
    got = secretstore.load_persisted()
    assert {"GOOGLE_REFRESH_TOKEN", "GOOGLE_ACCOUNT_EMAIL", "GOOGLE_REFRESH_CLIENT"} <= set(got["loaded"])
    st = _status(c)
    assert st["gmail"]["connected"] and st["drive"]["connected"] and st["gmail"]["account"] == "vldeena2008@gmail.com"
    assert st["gmail"]["source"] == "runtime"
    # disconnect: secrets disabled, memory cleared, the next redeploy stays disconnected
    assert c.post("/api/connectors/gmail/disconnect").status_code == 200
    assert all(r[1] == "DISABLED" for n in ("GOOGLE_REFRESH_TOKEN", "GOOGLE_ACCOUNT_EMAIL") for r in sm.s[n])
    base.RUNTIME.clear()
    conn.reset()
    assert "GOOGLE_REFRESH_TOKEN" not in secretstore.load_persisted()["loaded"]
    assert not _status(c)["gmail"]["connected"]
    out = capsys.readouterr().out
    assert "google_disconnected connector=gmail" in out
    no_secrets(out)


def test_startup_load_retries_transient_errors(flow, monkeypatch):
    _gsm(monkeypatch)
    sm = SM(flow)
    secretstore.put({"GOOGLE_REFRESH_TOKEN": G_RT, "GOOGLE_ACCOUNT_EMAIL": "vldeena2008@gmail.com"})
    base.RUNTIME.clear()
    calls = {"n": 0}

    def flaky(req):  # cold start: the first round of Secret Manager reads fails
        calls["n"] += 1
        if calls["n"] <= len(secretstore.PERSISTED):
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return sm.get(req)
    flow.on("GET", "secretmanager.googleapis.com", flaky)
    got = secretstore.load_persisted()
    assert not got["errors"] and base.env("GOOGLE_REFRESH_TOKEN") == G_RT


def test_resync_picks_up_changes_from_elsewhere(flow, monkeypatch):
    _gsm(monkeypatch)
    sm = SM(flow)
    base.RUNTIME.clear()
    assert secretstore.load_persisted(sync=True)["loaded"] == []
    # signed in on another instance / revision
    sm.s["GOOGLE_REFRESH_TOKEN"] = [["1", "ENABLED", G_RT]]
    secretstore.load_persisted(retries=1, sync=True, quiet=True)
    assert base.env("GOOGLE_REFRESH_TOKEN") == G_RT
    # disconnected elsewhere: the value is dropped here too
    sm.s["GOOGLE_REFRESH_TOKEN"][0][1] = "DISABLED"
    assert secretstore.load_persisted(retries=1, sync=True)["cleared"] == ["GOOGLE_REFRESH_TOKEN"]
    assert not base.env("GOOGLE_REFRESH_TOKEN")
    # a read error never drops a connection
    base.set_runtime({"GOOGLE_REFRESH_TOKEN": G_RT})
    flow.on("GET", "secretmanager.googleapis.com", httpx.Response(503, json={}))
    secretstore.load_persisted(retries=1, sync=True)
    assert base.env("GOOGLE_REFRESH_TOKEN") == G_RT


def test_resync_loop_stops(flow, monkeypatch):
    import threading
    _gsm(monkeypatch)
    SM(flow)
    stop = threading.Event()
    stop.set()
    secretstore.resync_loop(stop, every_s=0)  # returns at once when stopped
