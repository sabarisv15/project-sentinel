"""Shared plumbing for Sentinel's real connectors (GitHub, Gmail, Google Drive).

Rules every connector follows:
- Credentials come from the environment only (Cloud Run --set-secrets from Secret Manager). Nothing is stored on
  disk, written to logs or returned by the API. `redact()` scrubs every secret value from any text we pass on.
- A connector is "connected" only when its env is complete AND a live health check passed recently. Otherwise it
  reports "not_connected" (env missing: setup needed) or "error" (env set, health check failed).
- Reads run directly. Writes are never executed here: they become a pending connector action (see gate.py) that a
  human approves in ArcNave; only then does `Connector.execute()` run.
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

import httpx

# tests swap this for httpx.MockTransport; production uses the default transport
TRANSPORT: httpx.BaseTransport | None = None
TIMEOUT_S = float(os.environ.get("SENTINEL_CONNECTOR_TIMEOUT_S", "15"))
HEALTH_TTL_S = float(os.environ.get("SENTINEL_CONNECTOR_HEALTH_TTL_S", "120"))
MAX_TEXT = 60_000  # characters returned by any single read

# credentials connected from the UI at runtime (see secretstore.py); they win over the deploy env
RUNTIME: dict[str, str] = {}
_RUNTIME_HOOKS: list = []  # called after RUNTIME changes (drop cached health / access tokens)

SECRET_ENVS = ("GITHUB_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_WEB_CLIENT_SECRET", "GITHUB_TOKEN", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN", "DRIVE_CLIENT_SECRET",
               "DRIVE_REFRESH_TOKEN", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "GMAIL_CLIENT_ID",
               "DRIVE_CLIENT_ID", "GOOGLE_CLIENT_ID")
_TOKEN_RE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ya29\.[A-Za-z0-9._\-]{20,}|"
                       r"1//[A-Za-z0-9._\-]{20,}|GOCSPX-[A-Za-z0-9_\-]{10,})")


class ConnectorError(Exception):
    """A read/write failed. The message is safe to show (secrets redacted)."""

    def __init__(self, msg: str, status: int = 502):
        super().__init__(redact(msg))
        self.status = status


class NotConnected(ConnectorError):
    def __init__(self, name: str, missing: list[str]):
        super().__init__(f"{name} is not connected: setup needed (missing env: {', '.join(missing) or 'none'}; "
                         "see deploy/README.md 'Connectors')", 409)


class NotAllowed(ConnectorError):
    def __init__(self, msg: str):
        super().__init__(msg, 403)


def redact(text: Any) -> str:
    s = str(text)
    for k in SECRET_ENVS:
        for v in (os.environ.get(k), RUNTIME.get(k)):
            if v and len(v) >= 6:
                s = s.replace(v, "[redacted]")
    s = _TOKEN_RE.sub("[redacted]", s)
    return re.sub(r"(?i)(bearer\s+|access_token[\"':=\s]+|refresh_token[\"':=\s]+)[A-Za-z0-9._\-/]{8,}",
                  r"\1[redacted]", s)


def env(*names: str) -> str:
    """First non-empty env value of `names` (stripped)."""
    for n in names:
        v = (RUNTIME.get(n) or os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def source(name: str) -> str | None:
    """Where a value comes from: 'runtime' (connected in the UI / Secret Manager), 'env' (deploy) or None."""
    if (RUNTIME.get(name) or "").strip():
        return "runtime"
    return "env" if (os.environ.get(name) or "").strip() else None


def set_runtime(values: dict[str, str]) -> None:
    RUNTIME.update({k: v for k, v in values.items() if v})
    for h in list(_RUNTIME_HOOKS):
        h()


def clear_runtime(names) -> None:
    for n in names:
        RUNTIME.pop(n, None)
    for h in list(_RUNTIME_HOOKS):
        h()


def csv_env(*names: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\s]+", env(*names)) if x.strip()]


def client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_S, transport=TRANSPORT, follow_redirects=False,
                        headers={"user-agent": "sentinel-arcnave-connectors/1"})


def clip(text: str, n: int = MAX_TEXT) -> str:
    text = text or ""
    return text if len(text) <= n else text[:n] + f"\n...[truncated {len(text) - n} chars]"


class Connector:
    """Base: env-driven config, cached live health, reads + approval-gated writes."""

    name = "base"
    title = "Base"
    description = ""
    reads: dict[str, str] = {}
    writes: dict[str, str] = {}

    def __init__(self) -> None:
        self._health: dict[str, Any] | None = None
        self._lock = threading.Lock()

    # ---- config
    def missing_env(self) -> list[str]:  # names of the env vars still needed
        raise NotImplementedError

    def configured(self) -> bool:
        return not self.missing_env()

    def require(self) -> None:
        miss = self.missing_env()
        if miss:
            raise NotConnected(self.title, miss)

    def config_summary(self) -> dict[str, Any]:
        """Non-secret configuration shown in the UI (allowlists, folder ids)."""
        return {}

    # ---- health
    def check(self) -> str:
        """Live health call. Returns a short non-secret detail or raises ConnectorError."""
        raise NotImplementedError

    def health(self, force: bool = False) -> dict[str, Any]:
        if not self.configured():
            return {"ok": False, "ts": time.time(), "detail": "setup needed"}
        with self._lock:
            h = self._health
            age = time.time() - h["ts"] if h else 1e9
            if h and (age < HEALTH_TTL_S and not force or age < 15):  # forced re-checks at most every 15 s
                return h
        try:
            h = {"ok": True, "ts": time.time(), "detail": self.check()}
        except ConnectorError as e:
            h = {"ok": False, "ts": time.time(), "detail": str(e)}
        except Exception as e:  # network errors etc.
            h = {"ok": False, "ts": time.time(), "detail": redact(f"{type(e).__name__}: {e}")[:300]}
        with self._lock:
            self._health = h
        return h

    def status(self, force: bool = False) -> dict[str, Any]:
        miss = self.missing_env()
        base = {"name": self.name, "id": self.name, "title": self.title, "description": self.description,
                "reads": sorted(self.reads), "writes": sorted(self.writes), "writes_need_approval": True,
                "managed": True}
        if miss:
            return base | {"connected": False, "state": "not_connected", "status": "not_connected",
                           "label": "Not connected – setup needed", "missing_env": miss,
                           "detail": "Set " + ", ".join(miss) + " (see deploy/README.md, Connectors)."}
        h = self.health(force)
        if h["ok"]:
            return base | {"connected": True, "state": "connected", "status": "connected", "label": "Connected",
                           "detail": h["detail"], "checked_ts": h["ts"], "config": self.config_summary()}
        return base | {"connected": False, "state": "error", "status": "error",
                       "label": "Not connected – setup needed", "detail": f"health check failed: {h['detail']}",
                       "checked_ts": h["ts"], "config": self.config_summary()}

    # ---- operations
    def read(self, op: str, params: dict[str, Any]) -> Any:
        if op not in self.reads:
            raise ConnectorError(f"{self.name}: unknown read '{op}'; reads: {sorted(self.reads)}", 422)
        self.require()
        return getattr(self, "r_" + op)(**(params or {}))

    def prepare(self, op: str, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Validate a write BEFORE it is queued for approval -> (normalised params, preview shown to the human).
        Raises NotAllowed / ConnectorError. Must not perform the write itself."""
        if op not in self.writes:
            raise ConnectorError(f"{self.name}: unknown write '{op}'; writes: {sorted(self.writes)}", 422)
        self.require()
        return getattr(self, "p_" + op)(**(params or {}))

    def execute(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
        """Run an APPROVED write. Re-validates (allowlists may have changed since the proposal)."""
        if op not in self.writes:
            raise ConnectorError(f"{self.name}: unknown write '{op}'", 422)
        self.require()
        return getattr(self, "x_" + op)(**params)

    def discard(self, op: str, params: dict[str, Any]) -> None:
        """Clean up after a rejected/expired write (e.g. delete the Gmail draft). Best effort."""


def check_http(r: httpx.Response, what: str) -> Any:
    if r.status_code >= 400:
        try:
            j = r.json()
            msg = j.get("message") or (j.get("error") or {}).get("message") if isinstance(j, dict) else None
            if isinstance(j, dict) and isinstance(j.get("error"), str):
                msg = j.get("error_description") or j["error"]
        except ValueError:
            msg = r.text[:200]
        code = r.status_code if r.status_code in (401, 403, 404, 409, 422) else 502
        raise ConnectorError(f"{what}: HTTP {r.status_code} {msg or ''}".strip(), code)
    if not r.content:
        return {}
    try:
        return r.json()
    except ValueError:
        return {"text": r.text}
