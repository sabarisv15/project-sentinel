"""Gmail and Google Drive connectors over one Google OAuth installed-app client.

Credentials (env only): GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN for Gmail,
DRIVE_CLIENT_ID / DRIVE_CLIENT_SECRET / DRIVE_REFRESH_TOKEN for Drive; either falls back to the shared
GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_REFRESH_TOKEN. Get a refresh token with scripts/google_oauth_token.py.

Gmail: reads search + read. Writes: send (a draft is created at proposal time; sending the draft needs a human OK and
every recipient must be in GMAIL_SEND_ALLOWLIST). Optional GMAIL_QUERY_SCOPE (e.g. "label:sentinel") is ANDed into
every search, and then only messages returned by a scoped search can be read.
Drive: reads search + read. Writes: upload_report (.md, approval only) into DRIVE_UPLOAD_FOLDER_ID (or
DRIVE_FOLDER_ID). Optional DRIVE_FOLDER_ID limits search/read to files in that folder.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections import OrderedDict
from email.message import EmailMessage
from email.utils import getaddresses
from typing import Any

from .base import ConnectorError, Connector, NotAllowed, check_http, client, clip, csv_env, env

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SCOPES = {"gmail": ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"],
          "drive": ["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.file"]}
_EMAIL = re.compile(r"^[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+$")
_ID = re.compile(r"^[A-Za-z0-9_\-]{6,200}$")
MAX_REPORT = 2_000_000


class _Token:
    """Access token from a refresh token; cached until 60 s before expiry. Never logged or returned."""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self._tok: tuple[str, float] | None = None
        self._lock = threading.Lock()

    def creds(self) -> dict[str, str]:
        p = self.prefix
        if env("GOOGLE_REFRESH_CLIENT") == "web" and not env(f"{p}_REFRESH_TOKEN"):
            # connected with "Sign in with Google": the refresh token belongs to the OAuth web client
            return {"client_id": env("GOOGLE_OAUTH_WEB_CLIENT_ID"),
                    "client_secret": env("GOOGLE_OAUTH_WEB_CLIENT_SECRET"),
                    "refresh_token": env("GOOGLE_REFRESH_TOKEN")}
        return {"client_id": env(f"{p}_CLIENT_ID", "GOOGLE_CLIENT_ID"),
                "client_secret": env(f"{p}_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET"),
                "refresh_token": env(f"{p}_REFRESH_TOKEN", "GOOGLE_REFRESH_TOKEN")}

    def missing(self) -> list[str]:
        p = self.prefix
        if env("GOOGLE_REFRESH_CLIENT") == "web" and not env(f"{p}_REFRESH_TOKEN"):
            return [k for k, n in (("GOOGLE_OAUTH_WEB_CLIENT_ID", "client_id"),
                                   ("GOOGLE_OAUTH_WEB_CLIENT_SECRET", "client_secret"),
                                   ("GOOGLE_REFRESH_TOKEN", "refresh_token")) if not self.creds()[n]]
        return [f"{p}_{k.upper()} (or GOOGLE_{k.upper()})" for k, v in self.creds().items() if not v]

    def get(self) -> str:
        with self._lock:
            if self._tok and time.time() < self._tok[1] - 60:
                return self._tok[0]
            with client() as c:
                r = c.post(TOKEN_URL, data={**self.creds(), "grant_type": "refresh_token"})
            j = check_http(r, "Google token refresh")
            if not j.get("access_token"):
                raise ConnectorError("Google token refresh returned no access token")
            self._tok = (j["access_token"], time.time() + float(j.get("expires_in") or 3600))
            return self._tok[0]

    def clear(self) -> None:
        with self._lock:
            self._tok = None


class _Google(Connector):
    prefix = "GOOGLE"

    def __init__(self) -> None:
        super().__init__()
        self.token = _Token(self.prefix)

    def missing_env(self) -> list[str]:
        return self.token.missing()

    def _raw(self, method: str, url: str, what: str, **kw):
        extra = kw.pop("headers", {}) or {}
        for attempt in (0, 1):
            with client() as c:
                r = c.request(method, url, headers={"authorization": f"Bearer {self.token.get()}", **extra}, **kw)
            if r.status_code == 401 and attempt == 0:
                self.token.clear()  # expired/revoked access token: refresh once
                continue
            break
        if r.status_code >= 400:
            check_http(r, what)
        return r

    def _req(self, method: str, url: str, what: str, **kw) -> Any:
        return check_http(self._raw(method, url, what, **kw), what)


# ------------------------------------------------------------------------------------------------- Gmail
def _addrs(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [a.strip().lower() for _, a in getaddresses([str(x) for x in (v or [])]) if a.strip()]


class Gmail(_Google):
    name = "gmail"
    title = "Gmail"
    prefix = "GMAIL"
    description = "Search and read email; send (to allowlisted recipients only) after your OK."
    reads = {"search": "search messages (Gmail query syntax)", "read": "read one message by id"}
    writes = {"send": "send an email (a draft is created first; recipients must be in GMAIL_SEND_ALLOWLIST)",
              "reply": "reply in-thread to the sender of a message in this mailbox (a draft is created first)"}

    def __init__(self) -> None:
        super().__init__()
        self._seen: OrderedDict[str, float] = OrderedDict()  # ids returned by scoped searches

    def allowlist(self) -> list[str]:
        # default after "Sign in with Google": only the signed-in account itself
        return [a.lower() for a in (csv_env("GMAIL_SEND_ALLOWLIST") or csv_env("GOOGLE_ACCOUNT_EMAIL"))]

    def allowed(self, addr: str) -> bool:
        addr = addr.strip().lower()
        if not _EMAIL.match(addr):
            return False
        for a in self.allowlist():
            if a.startswith("@") and addr.endswith(a) and addr.count("@") == 1:
                return True
            if a == addr:
                return True
        return False

    def config_summary(self) -> dict[str, Any]:
        return {"send_allowlist": self.allowlist(), "query_scope": env("GMAIL_QUERY_SCOPE") or None}

    def check(self) -> str:
        j = self._req("GET", f"{GMAIL}/profile", "Gmail profile")
        return f"mailbox reachable ({j.get('messagesTotal', '?')} messages)"

    def r_search(self, q: str = "", limit: int = 10):
        scope = env("GMAIL_QUERY_SCOPE")
        query = f"({scope}) {q}".strip() if scope else str(q or "")
        lst = self._req("GET", f"{GMAIL}/messages", "Gmail search",
                        params={"q": query, "maxResults": max(1, min(int(limit), 50))})
        out = []
        for m in lst.get("messages") or []:
            j = self._req("GET", f"{GMAIL}/messages/{m['id']}", "Gmail message", params={
                "format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
            hd = {h["name"].lower(): h["value"] for h in (j.get("payload") or {}).get("headers") or []}
            out.append({"id": j.get("id"), "thread_id": j.get("threadId"), "from": hd.get("from"), "to": hd.get("to"),
                        "subject": hd.get("subject"), "date": hd.get("date"), "snippet": j.get("snippet"),
                        "labels": j.get("labelIds")})
            self._seen[str(j.get("id"))] = time.time()
        while len(self._seen) > 2000:
            self._seen.popitem(last=False)
        return {"query": query, "messages": out}

    @staticmethod
    def _text(part: dict) -> str:
        mt = part.get("mimeType") or ""
        if mt == "text/plain" and (part.get("body") or {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
        texts = [Gmail._text(p) for p in part.get("parts") or []]
        t = "\n".join(x for x in texts if x)
        if not t and mt == "text/html" and (part.get("body") or {}).get("data"):
            html = base64.urlsafe_b64decode(part["body"]["data"] + "==").decode("utf-8", "replace")
            t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        return t

    def r_read(self, id: str):
        mid = str(id or "")
        if not _ID.match(mid):
            raise ConnectorError("id must be a Gmail message id", 422)
        if env("GMAIL_QUERY_SCOPE") and mid not in self._seen:
            raise NotAllowed("GMAIL_QUERY_SCOPE is set: only messages returned by a search can be read")
        j = self._req("GET", f"{GMAIL}/messages/{mid}", "Gmail message", params={"format": "full"})
        hd = {h["name"].lower(): h["value"] for h in (j.get("payload") or {}).get("headers") or []}
        return {"id": j.get("id"), "thread_id": j.get("threadId"), "from": hd.get("from"), "to": hd.get("to"),
                "cc": hd.get("cc"), "subject": hd.get("subject"), "date": hd.get("date"),
                "body": clip(self._text(j.get("payload") or {}))}

    # ---- send: prepare = validate allowlist + create the draft; execute = send that draft
    def _check_recipients(self, to: list[str], cc: list[str]) -> None:
        if not self.allowlist():
            raise NotAllowed("GMAIL_SEND_ALLOWLIST is empty: sending is disabled")
        bad = [a for a in to + cc if not self.allowed(a)]
        if bad:
            raise NotAllowed(f"recipient(s) not in GMAIL_SEND_ALLOWLIST: {', '.join(bad)}")

    def p_send(self, to: Any, subject: str, body: str, cc: Any = None, attachment_name: str | None = None,
               attachment_text: str | None = None):
        to_l, cc_l = _addrs(to), _addrs(cc)
        if not to_l:
            raise ConnectorError("at least one recipient (to) is required", 422)
        if len(to_l) + len(cc_l) > 10:
            raise ConnectorError("at most 10 recipients", 422)
        self._check_recipients(to_l, cc_l)
        subject = re.sub(r"[\r\n]+", " ", str(subject or "")).strip()[:250]
        if not subject:
            raise ConnectorError("subject is required", 422)
        if len(body or "") > MAX_REPORT:
            raise ConnectorError("body is too large", 422)
        msg = EmailMessage()
        msg["To"] = ", ".join(to_l)
        if cc_l:
            msg["Cc"] = ", ".join(cc_l)
        msg["Subject"] = subject
        msg.set_content(body or "")
        if attachment_name and attachment_text is not None:
            msg.add_attachment(attachment_text.encode(), maintype="text", subtype="markdown",
                               filename=re.sub(r"[^A-Za-z0-9._ -]", "_", attachment_name)[:120])
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        d = self._req("POST", f"{GMAIL}/drafts", "Gmail create draft", json={"message": {"raw": raw}})
        p = {"draft_id": d.get("id"), "to": to_l, "cc": cc_l, "subject": subject}
        return p, {"summary": f"Send email to {', '.join(to_l + cc_l)}: {subject}", "to": to_l, "cc": cc_l,
                   "subject": subject, "body": clip(body or "", 1500), "draft_id": d.get("id"),
                   "attachment": attachment_name}

    def x_send(self, draft_id: str, to: list[str], cc: list[str] | None = None, subject: str = ""):
        self._check_recipients(list(to or []), list(cc or []))  # allowlist re-checked at send time
        d = self._req("GET", f"{GMAIL}/drafts/{draft_id}", "Gmail get draft", params={"format": "metadata"})
        hd = {h["name"].lower(): h["value"] for h in ((d.get("message") or {}).get("payload") or {}).get("headers")
              or []}
        actual = _addrs([hd.get("to", "")]) + _addrs([hd.get("cc", "")]) + _addrs([hd.get("bcc", "")])
        self._check_recipients(actual, [])  # the draft may have been edited by hand since: check what it holds now
        j = self._req("POST", f"{GMAIL}/drafts/send", "Gmail send draft", json={"id": draft_id})
        return {"ok": True, "detail": f"sent to {', '.join(actual)}", "message_id": j.get("id")}

    # ---- reply: answer the sender of a message that is in this mailbox, in the same thread. The one recipient is the
    # message's Reply-To / From (never chosen by the model). Allowed when that address is in the send allowlist or,
    # unless GMAIL_REPLY_TO_SENDERS=0, because it wrote to this mailbox. Always a draft + an Approve card first.
    def _reply_ok(self, addr: str) -> bool:
        return self.allowed(addr) or (env("GMAIL_REPLY_TO_SENDERS") or "1") != "0" and bool(_EMAIL.match(addr))

    def p_reply(self, message_id: str, body: str, cc: Any = None):
        mid = str(message_id or "")
        if not _ID.match(mid):
            raise ConnectorError("message_id must be a Gmail message id", 422)
        if env("GMAIL_QUERY_SCOPE") and mid not in self._seen:
            raise NotAllowed("GMAIL_QUERY_SCOPE is set: only messages returned by a search can be answered")
        if not str(body or "").strip() or len(body) > MAX_REPORT:
            raise ConnectorError("body is required", 422)
        j = self._req("GET", f"{GMAIL}/messages/{mid}", "Gmail message", params={
            "format": "metadata", "metadataHeaders": ["From", "Reply-To", "Subject", "Message-ID", "References"]})
        hd = {h["name"].lower(): h["value"] for h in (j.get("payload") or {}).get("headers") or []}
        to = (_addrs([hd.get("reply-to", "")]) or _addrs([hd.get("from", "")]))[:1]
        if not to:
            raise ConnectorError("the message has no sender address to reply to", 422)
        me = env("GOOGLE_ACCOUNT_EMAIL").lower()
        if me and to[0] == me:
            raise ConnectorError("that message is from this mailbox itself; nothing to reply to", 422)
        if not self._reply_ok(to[0]):
            raise NotAllowed(f"replying to {to[0]} is not allowed (GMAIL_SEND_ALLOWLIST / GMAIL_REPLY_TO_SENDERS)")
        cc_l = _addrs(cc)
        bad = [a for a in cc_l if not self.allowed(a)]
        if bad:
            raise NotAllowed(f"cc recipient(s) not in GMAIL_SEND_ALLOWLIST: {', '.join(bad)}")
        subj = re.sub(r"[\r\n]+", " ", hd.get("subject") or "").strip()
        subj = (subj if subj.lower().startswith("re:") else f"Re: {subj}".strip())[:250]
        msg = EmailMessage()
        msg["To"] = to[0]
        if cc_l:
            msg["Cc"] = ", ".join(cc_l)
        msg["Subject"] = subj
        if hd.get("message-id"):
            msg["In-Reply-To"] = hd["message-id"]
            msg["References"] = f"{hd.get('references', '')} {hd['message-id']}".strip()
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        d = self._req("POST", f"{GMAIL}/drafts", "Gmail create draft",
                      json={"message": {"raw": raw, "threadId": j.get("threadId")}})
        p = {"draft_id": d.get("id"), "to": to, "cc": cc_l, "subject": subj, "reply_to": to[0]}
        return p, {"summary": f"Reply to {to[0]}: {subj}", "to": to, "cc": cc_l, "subject": subj,
                   "body": clip(body, 1500), "draft_id": d.get("id"), "in_reply_to": mid}

    def x_reply(self, draft_id: str, to: list[str], reply_to: str, cc: list[str] | None = None, subject: str = ""):
        d = self._req("GET", f"{GMAIL}/drafts/{draft_id}", "Gmail get draft", params={"format": "metadata"})
        hd = {h["name"].lower(): h["value"] for h in ((d.get("message") or {}).get("payload") or {}).get("headers")
              or []}
        actual = _addrs([hd.get("to", "")]) + _addrs([hd.get("cc", "")]) + _addrs([hd.get("bcc", "")])
        bad = [a for a in actual if not (self.allowed(a) or a == reply_to and self._reply_ok(a))]
        if bad or not actual:
            raise NotAllowed(f"the draft now has recipient(s) that are not allowed: {', '.join(bad) or 'none'}")
        j = self._req("POST", f"{GMAIL}/drafts/send", "Gmail send draft", json={"id": draft_id})
        return {"ok": True, "detail": f"replied to {', '.join(actual)}", "message_id": j.get("id")}

    def discard(self, op: str, params: dict[str, Any]) -> None:
        if op in ("send", "reply") and params.get("draft_id"):
            try:
                self._raw("DELETE", f"{GMAIL}/drafts/{params['draft_id']}", "Gmail delete draft")
            except Exception:
                pass


# ------------------------------------------------------------------------------------------------- Drive
_NAME = re.compile(r"[^A-Za-z0-9._ ()-]")
_EXPORT = {"application/vnd.google-apps.document": "text/plain",
           "application/vnd.google-apps.spreadsheet": "text/csv",
           "application/vnd.google-apps.presentation": "text/plain"}


class Drive(_Google):
    name = "drive"
    title = "Google Drive"
    prefix = "DRIVE"
    description = "Search and read files; upload incident reports (.md) after your OK."
    reads = {"search": "search files by name/text", "read": "read a file's text by id"}
    writes = {"upload_report": "upload a Markdown report"}

    def folder(self) -> str:
        return env("DRIVE_FOLDER_ID")

    def upload_folder(self) -> str:
        return env("DRIVE_UPLOAD_FOLDER_ID", "DRIVE_FOLDER_ID")

    def config_summary(self) -> dict[str, Any]:
        return {"read_folder": self.folder() or None, "upload_folder": self.upload_folder() or None}

    def check(self) -> str:
        j = self._req("GET", f"{DRIVE}/about", "Drive about", params={"fields": "user(emailAddress)"})
        return "drive reachable" + (" (scoped to one folder)" if self.folder() else "")

    @staticmethod
    def _esc(s: str) -> str:
        return str(s).replace("\\", "\\\\").replace("'", "\\'")

    def r_search(self, q: str = "", limit: int = 10):
        terms = ["trashed = false"]
        if q:
            terms.append(f"(name contains '{self._esc(q)}' or fullText contains '{self._esc(q)}')")
        if self.folder():
            terms.append(f"'{self._esc(self.folder())}' in parents")
        j = self._req("GET", f"{DRIVE}/files", "Drive search", params={
            "q": " and ".join(terms), "pageSize": max(1, min(int(limit), 50)),
            "fields": "files(id,name,mimeType,modifiedTime,size,webViewLink)"})
        return {"files": j.get("files") or []}

    def r_read(self, id: str):
        fid = str(id or "")
        if not _ID.match(fid):
            raise ConnectorError("id must be a Drive file id", 422)
        meta = self._req("GET", f"{DRIVE}/files/{fid}", "Drive file",
                         params={"fields": "id,name,mimeType,size,parents,webViewLink"})
        if self.folder() and self.folder() not in (meta.get("parents") or []):
            raise NotAllowed("DRIVE_FOLDER_ID is set: this file is outside the allowed folder")
        mt = meta.get("mimeType") or ""
        if mt in _EXPORT:
            r = self._raw("GET", f"{DRIVE}/files/{fid}/export", "Drive export", params={"mimeType": _EXPORT[mt]})
        elif mt.startswith("text/") or mt in ("application/json", "text/markdown", "application/x-yaml"):
            if int(meta.get("size") or 0) > 5_000_000:
                raise ConnectorError("file is over 5 MB", 422)
            r = self._raw("GET", f"{DRIVE}/files/{fid}", "Drive download", params={"alt": "media"})
        else:
            return {**meta, "text": None, "detail": f"{mt} is not a text file"}
        return {**meta, "text": clip(r.content.decode("utf-8", "replace"))}

    def p_upload_report(self, name: str, content: str, folder_id: str | None = None):
        name = _NAME.sub("_", str(name or "").strip())[:120]
        if not name:
            raise ConnectorError("name is required", 422)
        if not name.lower().endswith(".md"):
            name += ".md"
        if not str(content or "").strip() or len(content) > MAX_REPORT:
            raise ConnectorError(f"content is required (max {MAX_REPORT} chars)", 422)
        allowed = self.upload_folder()
        folder = (folder_id or allowed or "").strip()
        if folder_id and allowed and folder_id != allowed:
            raise NotAllowed("uploads go only to DRIVE_UPLOAD_FOLDER_ID")
        if folder and not _ID.match(folder):
            raise ConnectorError("folder_id is not a Drive id", 422)
        p = {"name": name, "content": content, "folder_id": folder or None}
        return p, {"summary": f"Upload {name} to Google Drive" + (" (report folder)" if folder else " (My Drive)"),
                   "name": name, "folder_id": folder or None, "bytes": len(content.encode()),
                   "body": clip(content, 1500)}

    def x_upload_report(self, name: str, content: str, folder_id: str | None = None):
        allowed = self.upload_folder()
        if allowed and folder_id != allowed:
            raise NotAllowed("uploads go only to DRIVE_UPLOAD_FOLDER_ID")
        meta = {"name": name, "mimeType": "text/markdown"}
        if folder_id:
            meta["parents"] = [folder_id]
        boundary = "sentinel-" + base64.urlsafe_b64encode(str(time.time()).encode()).decode().strip("=")
        body = (f"--{boundary}\r\ncontent-type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
                f"--{boundary}\r\ncontent-type: text/markdown; charset=UTF-8\r\n\r\n").encode() + \
            content.encode() + f"\r\n--{boundary}--\r\n".encode()
        j = self._req("POST", UPLOAD, "Drive upload", params={"uploadType": "multipart",
                                                               "fields": "id,name,webViewLink"},
                      content=body, headers={"content-type": f"multipart/related; boundary={boundary}"})
        return {"ok": True, "detail": f"uploaded {j.get('name') or name}", "file_id": j.get("id"),
                "url": j.get("webViewLink")}
