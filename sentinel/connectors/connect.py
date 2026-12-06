"""In-app Connect flows for the ArcNave Connectors page.

- GitHub: "Sign in with GitHub" (OAuth web flow, client GITHUB_OAUTH_CLIENT_ID / _SECRET), then the user picks the
  repositories ArcMates may use (GITHUB_REPOS). Admin fallback: paste a fine-grained token (POST .../github/connect).
- Google (Gmail + Drive share one token): "Sign in with Google" (OAuth web flow, client GOOGLE_OAUTH_WEB_CLIENT_ID /
  _SECRET), offline access, prompt=consent. The Gmail send allowlist defaults to the signed-in address.

Every flow: state nonce (single use, 10 min, bound to an HttpOnly cookie), rate limited, audit line without secrets,
credential stored in Secret Manager + hot-loaded (secretstore.put). Tokens are never echoed, logged or returned.
Writes still always go through the approval gate (gate.py); connecting only enables reads + proposals.
"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import quote, urlencode

from . import base, secretstore
from .base import ConnectorError, check_http, client, env

GH_AUTHORIZE = "https://github.com/login/oauth/authorize"
GH_TOKEN = "https://github.com/login/oauth/access_token"
G_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
G_TOKEN = "https://oauth2.googleapis.com/token"
G_REVOKE = "https://oauth2.googleapis.com/revoke"
G_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.file"]
PUBLIC_URL_DEFAULT = "https://sentinel-529734450503.asia-south1.run.app"
DEFAULT_RETURN = "/app/harness/#/connectors"
COOKIE = "sentinel_oauth_state"
STATE_TTL_S = 600
MAX_REPOS = 20
_REPO = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
# classic-token scopes that are broader than the connector needs (we only want repo read + issues/comments)
BROAD_SCOPES = {"admin:org", "admin:repo_hook", "admin:org_hook", "admin:public_key", "admin:gpg_key",
                "admin:enterprise", "delete_repo", "workflow", "write:packages", "delete:packages", "user", "gist",
                "codespace", "project", "admin:ssh_signing_key", "site_admin"}
WARNING = ("This Sentinel app is in open mode: anyone with the link can use these connectors, read what ArcMates "
           "fetch in chat and press Approve on sends, comments and uploads. Connect only accounts and repositories "
           "you are comfortable sharing that way.")


class FlowError(ConnectorError):
    pass


# ------------------------------------------------------------------------------------------- rate limits, state
_hits: dict[str, deque] = {}
_hl = threading.Lock()
_states: dict[str, dict] = {}
_sl = threading.Lock()


def rate_limit(kind: str, ip: str, per_ip: int = 10, total: int = 30, window_s: float = 600) -> None:
    now = time.time()
    with _hl:
        for key, cap in ((f"{kind}:{ip}", per_ip), (kind, total)):
            q = _hits.setdefault(key, deque())
            while q and now - q[0] > window_s:
                q.popleft()
            if len(q) >= cap:
                raise FlowError(f"Too many connect attempts; try again in {int(window_s - (now - q[0])) + 1} s.", 429)
        for key in (f"{kind}:{ip}", kind):
            _hits[key].append(now)


def new_state(provider: str, connector: str, ret: str) -> str:
    nonce = secrets.token_urlsafe(24)
    now = time.time()
    with _sl:
        for k in [k for k, v in _states.items() if now - v["ts"] > STATE_TTL_S]:
            _states.pop(k, None)
        if len(_states) > 200:  # bounded: oldest go first
            for k in sorted(_states, key=lambda k: _states[k]["ts"])[:50]:
                _states.pop(k, None)
        _states[nonce] = {"provider": provider, "connector": connector, "return": ret, "ts": now}
    return nonce


def take_state(provider: str, state: str, cookie: str | None) -> dict:
    with _sl:
        st = _states.pop(state or "", None)
    if not st or time.time() - st["ts"] > STATE_TTL_S or st["provider"] != provider:
        raise FlowError("This sign-in link expired or was already used. Start again from the Connectors page.", 400)
    if not cookie or not secrets.compare_digest(cookie, state):
        raise FlowError("Sign-in must finish in the same browser that started it. Start again.", 400)
    return st


def safe_return(ret: str | None) -> str:
    ret = (ret or "").strip()
    if not ret.startswith("/") or ret.startswith("//") or "\\" in ret or any(c in ret for c in "\r\n\t") or \
            len(ret) > 300:
        return DEFAULT_RETURN
    return ret


def with_result(ret: str, **params: str) -> str:
    """Insert ?k=v before the '#' of a return path like /app/harness/#/connectors."""
    path, sep, frag = safe_return(ret).partition("#")
    q = urlencode({k: str(v)[:200] for k, v in params.items()}, quote_via=quote)
    return f"{path}{'&' if '?' in path else '?'}{q}{sep}{frag}"


def public_url() -> str:
    return (env("SENTINEL_PUBLIC_URL") or PUBLIC_URL_DEFAULT).rstrip("/")


def redirect_uri(provider: str) -> str:
    return f"{public_url()}/api/connectors/{provider}/callback"


# ------------------------------------------------------------------------------------------- client config
def github_client() -> tuple[str, str] | None:
    cid, sec = env("GITHUB_OAUTH_CLIENT_ID"), env("GITHUB_OAUTH_CLIENT_SECRET")
    return (cid, sec) if cid and sec else None


def google_client() -> tuple[str, str] | None:
    cid, sec = env("GOOGLE_OAUTH_WEB_CLIENT_ID"), env("GOOGLE_OAUTH_WEB_CLIENT_SECRET")
    return (cid, sec) if cid and sec else None


def setup_message(provider: str) -> str:
    if provider == "github":
        return ("Sign in with GitHub needs a GitHub OAuth app once. Create one at GitHub > Settings > Developer "
                f"settings > OAuth Apps with the callback URL {redirect_uri('github')}, then store its client id and "
                "secret as the Secret Manager secrets GITHUB_OAUTH_CLIENT_ID and GITHUB_OAUTH_CLIENT_SECRET.")
    return ("Sign in with Google needs an OAuth web client once. In Google Cloud > APIs & Services > Credentials create "
            f"an OAuth client ID of type Web application with the authorized redirect URI {redirect_uri('google')}, "
            "then store its id and secret as the Secret Manager secrets GOOGLE_OAUTH_WEB_CLIENT_ID and "
            "GOOGLE_OAUTH_WEB_CLIENT_SECRET.")


def meta(name: str) -> dict[str, Any]:
    """Connect fields merged into each /api/connectors item (see the API contract in deploy/README.md)."""
    if name == "github":
        ready = github_client() is not None
        src = base.source("GITHUB_TOKEN")
        return {"can_connect": True, "can_disconnect": src == "runtime", "source": src,
                "account": env("GITHUB_ACCOUNT") or None,
                "connect": {"kind": "oauth", "start_url": "/api/connectors/github/start",
                            "token_url": "/api/connectors/github/connect",
                            "repos_url": "/api/connectors/github/repos"},
                "oauth_ready": ready, "oauth_missing": None if ready else setup_message("github"),
                "redirect_uri": redirect_uri("github"), "warning": WARNING}
    ready = google_client() is not None
    src = base.source("GOOGLE_REFRESH_TOKEN") or base.source(f"{name.upper()}_REFRESH_TOKEN")
    return {"can_connect": True, "can_disconnect": base.source("GOOGLE_REFRESH_TOKEN") == "runtime", "source": src,
            "account": env("GOOGLE_ACCOUNT_EMAIL") or None,
            "connect": {"kind": "oauth", "start_url": f"/api/connectors/google/start?connector={name}"},
            "oauth_ready": ready, "oauth_missing": None if ready else setup_message("google"),
            "redirect_uri": redirect_uri("google"), "warning": WARNING}


# ------------------------------------------------------------------------------------------- GitHub
def _gh(token: str, path: str, params: dict | None = None):
    with client() as c:
        return c.get("https://api.github.com" + path, params=params,
                     headers={"authorization": f"Bearer {token}", "accept": "application/vnd.github+json",
                              "x-github-api-version": "2022-11-28"})


def _gh_user(token: str) -> tuple[str, set[str]]:
    r = _gh(token, "/user")
    if r.status_code == 401:
        raise FlowError("GitHub rejected the token (bad credentials or expired).", 401)
    j = check_http(r, "GitHub /user")
    scopes = {s.strip() for s in (r.headers.get("x-oauth-scopes") or "").split(",") if s.strip()}
    return str(j.get("login") or ""), scopes


def _repo_public(repo: str) -> bool:
    with client() as c:
        r = c.get(f"https://api.github.com/repos/{repo}", headers={"accept": "application/vnd.github+json"})
    return r.status_code == 200 and not r.json().get("private")


def github_scope() -> str:
    repos = [r for r in base.csv_env("GITHUB_REPOS") if _REPO.match(r)]
    try:
        if repos and all(_repo_public(r) for r in repos[:MAX_REPOS]):
            return "public_repo"
    except Exception:
        pass
    return "repo"


_HINT_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
_HINT_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,38})$")


def github_start(ret: str | None, login_hint: str | None = None) -> tuple[str, str]:
    cl = github_client()
    if not cl:
        raise FlowError(setup_message("github"), 503)
    state = new_state("github", "github", safe_return(ret))
    q = {"client_id": cl[0], "redirect_uri": redirect_uri("github"), "scope": github_scope(), "state": state,
         "allow_signup": "false"}
    if login_hint and _HINT_LOGIN.match(str(login_hint)):  # GitHub pre-fills the username ("login")
        q["login"] = str(login_hint)
    return f"{GH_AUTHORIZE}?{urlencode(q)}", state


def _check_repos(token: str, repos: list[str]) -> list[str]:
    clean = []
    for r in repos:
        r = str(r).strip()
        if not _REPO.match(r):
            raise FlowError(f"'{r[:80]}' is not owner/repo.", 422)
        if r.lower() not in {x.lower() for x in clean}:
            clean.append(r)
    if not clean:
        raise FlowError("Pick at least one repository.", 422)
    if len(clean) > MAX_REPOS:
        raise FlowError(f"At most {MAX_REPOS} repositories.", 422)
    for r in clean:
        resp = _gh(token, f"/repos/{r}")
        if resp.status_code in (403, 404):
            raise FlowError(f"The token cannot read {r} (not found or no access).", 403)
        check_http(resp, f"GitHub /repos/{r}")
    return clean


def github_callback(code: str, state: str, cookie: str | None, ip: str) -> str:
    st = take_state("github", state, cookie)
    cl = github_client()
    if not cl:
        raise FlowError(setup_message("github"), 503)
    if not code:
        raise FlowError("GitHub did not return a code (sign-in cancelled?).", 400)
    with client() as c:
        r = c.post(GH_TOKEN, headers={"accept": "application/json"},
                   data={"client_id": cl[0], "client_secret": cl[1], "code": code, "redirect_uri": redirect_uri("github")})
    j = check_http(r, "GitHub token exchange")
    tok = j.get("access_token")
    if not tok:
        raise FlowError(f"GitHub sign-in failed: {j.get('error_description') or j.get('error') or 'no token'}", 400)
    login, _ = _gh_user(tok)
    secretstore.put({"GITHUB_TOKEN": tok, "GITHUB_ACCOUNT": login}, actor=f"github-oauth:{login}")
    secretstore.audit("github_connected", method="oauth", account=login, scope=j.get("scope"), ip=ip)
    return st["return"]


def github_repos() -> dict[str, Any]:
    tok = env("GITHUB_TOKEN")
    if not tok:
        raise FlowError("Sign in with GitHub first.", 409)
    selected = {r.lower() for r in base.csv_env("GITHUB_REPOS")}
    out = []
    for page in (1, 2, 3):
        r = _gh(tok, "/user/repos", {"per_page": 100, "page": page, "sort": "updated",
                                    "affiliation": "owner,collaborator,organization_member"})
        items = check_http(r, "GitHub /user/repos")
        for x in items or []:
            p = x.get("permissions") or {}
            out.append({"full_name": x.get("full_name"), "private": bool(x.get("private")),
                        "permissions": {"push": bool(p.get("push")), "pull": bool(p.get("pull")),
                                        "admin": bool(p.get("admin"))},
                        "selected": str(x.get("full_name") or "").lower() in selected})
        if len(items or []) < 100:
            break
    return {"account": env("GITHUB_ACCOUNT") or None, "repos": out}


def github_set_repos(repos: list[str], ip: str) -> None:
    tok = env("GITHUB_TOKEN")
    if not tok:
        raise FlowError("Sign in with GitHub first.", 409)
    if not isinstance(repos, list):
        raise FlowError("repos must be a list of owner/repo.", 422)
    clean = _check_repos(tok, repos)
    secretstore.put({"GITHUB_REPOS": ",".join(clean)}, actor="ui")
    secretstore.audit("github_repos_set", repos=",".join(clean), ip=ip)


def github_token_connect(token: str, repos: list[str], ip: str) -> None:
    """Admin fallback: paste a token. Fine-grained PATs preferred; classic tokens with broad scopes are refused."""
    token = str(token or "").strip()
    if not token or len(token) > 400 or any(c.isspace() for c in token):
        raise FlowError("Paste a GitHub token (fine-grained, starts with github_pat_).", 422)
    login, scopes = _gh_user(token)
    if token.startswith("ghp_") or scopes:
        broad = sorted(s for s in scopes if s in BROAD_SCOPES or s.startswith(("admin:", "write:", "delete:")))
        if broad or not scopes:
            raise FlowError("Classic tokens with broad scopes are refused (" + (", ".join(broad) or "unknown scopes")
                            + "). Create a fine-grained token limited to the repositories ArcMates need.", 422)
    clean = _check_repos(token, repos if isinstance(repos, list) else base.csv_env("GITHUB_REPOS"))
    secretstore.put({"GITHUB_TOKEN": token, "GITHUB_ACCOUNT": login, "GITHUB_REPOS": ",".join(clean)},
                    actor=f"github-token:{login}")
    secretstore.audit("github_connected", method="token", account=login, repos=",".join(clean), ip=ip)


# ------------------------------------------------------------------------------------------- Google
def google_start(connector: str, ret: str | None, login_hint: str | None = None) -> tuple[str, str]:
    cl = google_client()
    if not cl:
        raise FlowError(setup_message("google"), 503)
    connector = connector if connector in ("gmail", "drive") else "gmail"
    state = new_state("google", connector, safe_return(ret))
    q = {"client_id": cl[0], "redirect_uri": redirect_uri("google"), "response_type": "code",
         "scope": " ".join(G_SCOPES), "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
         "state": state}
    if login_hint and _HINT_EMAIL.match(str(login_hint)):  # Google pre-selects / pre-fills that account
        q["login_hint"] = str(login_hint)
    return f"{G_AUTHORIZE}?{urlencode(q)}", state


def google_callback(code: str, state: str, cookie: str | None, ip: str) -> str:
    st = take_state("google", state, cookie)
    cl = google_client()
    if not cl:
        raise FlowError(setup_message("google"), 503)
    if not code:
        raise FlowError("Google did not return a code (sign-in cancelled?).", 400)
    with client() as c:
        r = c.post(G_TOKEN, data={"client_id": cl[0], "client_secret": cl[1], "code": code,
                                  "redirect_uri": redirect_uri("google"), "grant_type": "authorization_code"})
    j = check_http(r, "Google token exchange")
    rt, at = j.get("refresh_token"), j.get("access_token")
    if not rt or not at:
        raise FlowError("Google returned no refresh token. Remove Sentinel's access at myaccount.google.com/"
                        "permissions and sign in again.", 400)
    granted = set(str(j.get("scope") or "").split())
    missing = [s.rsplit("/", 1)[-1] for s in G_SCOPES if s not in granted]
    if missing:
        raise FlowError("Please allow every requested permission (missing: " + ", ".join(missing) + ").", 400)
    with client() as c:
        pr = c.get("https://gmail.googleapis.com/gmail/v1/users/me/profile", headers={"authorization": f"Bearer {at}"})
    email = str(check_http(pr, "Gmail profile").get("emailAddress") or "")
    secretstore.put({"GOOGLE_REFRESH_TOKEN": rt, "GOOGLE_REFRESH_CLIENT": "web", "GOOGLE_ACCOUNT_EMAIL": email},
                    actor=f"google-oauth:{email}")
    secretstore.audit("google_connected", method="oauth", account=email, ip=ip)
    return st["return"]


# ------------------------------------------------------------------------------------------- disconnect
def disconnect(name: str, ip: str) -> None:
    if name == "github":
        if base.source("GITHUB_TOKEN") != "runtime":
            raise FlowError("GitHub was connected by the deploy (env GITHUB_TOKEN); remove it from the Cloud Run "
                            "service instead (gcloud run services update ... --remove-secrets GITHUB_TOKEN).", 409)
        tok, cl = env("GITHUB_TOKEN"), github_client()
        names = ["GITHUB_TOKEN", "GITHUB_ACCOUNT"] + (["GITHUB_REPOS"] if base.source("GITHUB_REPOS") == "runtime"
                                                      else [])
        secretstore.remove(names, actor="ui")
        if cl and tok and not tok.startswith("github_pat_"):  # best effort: revoke the OAuth grant
            try:
                with client() as c:
                    c.request("DELETE", f"https://api.github.com/applications/{cl[0]}/grant", auth=cl,
                              json={"access_token": tok}, headers={"accept": "application/vnd.github+json"})
            except Exception:
                pass
        secretstore.audit("github_disconnected", connector=name, ip=ip)
        return
    if name in ("gmail", "drive", "google"):
        if base.source("GOOGLE_REFRESH_TOKEN") != "runtime":
            raise FlowError("Google was connected by the deploy (env GOOGLE_REFRESH_TOKEN); remove it from the Cloud "
                            "Run service instead.", 409)
        rt = env("GOOGLE_REFRESH_TOKEN")
        secretstore.remove(["GOOGLE_REFRESH_TOKEN", "GOOGLE_REFRESH_CLIENT", "GOOGLE_ACCOUNT_EMAIL"], actor="ui")
        try:
            with client() as c:
                c.post(G_REVOKE, data={"token": rt})
        except Exception:
            pass
        secretstore.audit("google_disconnected", connector=name, note="gmail+drive", ip=ip)
        return
    raise FlowError(f"unknown connector {name}", 404)


def reset() -> None:
    with _hl:
        _hits.clear()
    with _sl:
        _states.clear()
