#!/usr/bin/env python3
"""Get a Google OAuth refresh token for Sentinel's Gmail + Drive connectors (installed-app / loopback flow).

    python3 scripts/google_oauth_token.py --client-secrets client_secret_XXXX.json        # Desktop-app client JSON
    python3 scripts/google_oauth_token.py --client-id ID --client-secret SECRET           # or the two values
    python3 scripts/google_oauth_token.py ... --only gmail | --only drive                 # fewer scopes

It opens the Google consent page (or prints the URL), listens on http://127.0.0.1:<random port>/ for the redirect,
exchanges the code (PKCE) for tokens and prints ONLY the refresh token, so you can pipe it straight into
Secret Manager:

    python3 scripts/google_oauth_token.py --client-secrets cs.json | \
        gcloud secrets versions add GOOGLE_REFRESH_TOKEN --data-file=-

Standard library only. Nothing is written to disk. Scopes: gmail.readonly + gmail.compose (search/read, drafts and
send) and drive.readonly + drive.file (search/read, upload files this app creates).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = {"gmail": ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"],
          "drive": ["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.file"]}


def load_client(a) -> tuple[str, str]:
    if a.client_secrets:
        with open(a.client_secrets) as f:
            j = json.load(f)
        c = j.get("installed") or j.get("web") or {}
        return c["client_id"], c["client_secret"]
    if a.client_id and a.client_secret:
        return a.client_id, a.client_secret
    sys.exit("pass --client-secrets FILE or --client-id and --client-secret")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--client-secrets", help="Desktop-app OAuth client JSON downloaded from Google Cloud Console")
    p.add_argument("--client-id")
    p.add_argument("--client-secret")
    p.add_argument("--only", choices=sorted(SCOPES), help="request only this service's scopes")
    p.add_argument("--no-browser", action="store_true", help="print the URL instead of opening a browser")
    p.add_argument("--port", type=int, default=0, help="loopback port (default: random free port)")
    a = p.parse_args()
    cid, csec = load_client(a)
    scopes = SCOPES[a.only] if a.only else SCOPES["gmail"] + SCOPES["drive"]

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    got: dict = {}
    done = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if q.get("state") != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"state mismatch")
                return
            got.update(q)
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(b"<p>Done. You can close this tab and go back to the terminal.</p>")
            done.set()

    srv = http.server.HTTPServer(("127.0.0.1", a.port), H)
    redirect = f"http://127.0.0.1:{srv.server_address[1]}/"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": " ".join(scopes),
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    print(f"Open this URL and allow access (scopes: {', '.join(s.rsplit('/', 1)[-1] for s in scopes)}):\n\n{url}\n",
          file=sys.stderr)
    if not a.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    if not done.wait(600):
        sys.exit("timed out waiting for the Google redirect")
    srv.shutdown()
    if "code" not in got:
        sys.exit(f"Google returned an error: {got.get('error', 'unknown')}")
    body = urllib.parse.urlencode({"code": got["code"], "client_id": cid, "client_secret": csec,
                                   "redirect_uri": redirect, "grant_type": "authorization_code",
                                   "code_verifier": verifier}).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST",
                                 headers={"content-type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"token exchange failed: HTTP {e.code} {e.read().decode(errors='replace')[:300]}")
    rt = tok.get("refresh_token")
    if not rt:
        sys.exit("no refresh_token returned (revoke the app at https://myaccount.google.com/permissions and retry)")
    print("Got a refresh token. Store it in Secret Manager (it is printed on stdout only):", file=sys.stderr)
    print(rt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
