"""Who may call connector reads/proposals: the agent gateway (ArcMates via sentinelctl) or an admin-token holder.

The app runs in open mode on the public internet, so "anyone with the link" must NOT be able to read the owner's
mail, Drive or private repos through the API. The agent gateway (sentinel/agents/arcmate_backend.py, loopback
:8010) adds a per-deployment secret header; the API checks it with a constant-time compare. The secret is
SENTINEL_AGENT_SECRET, or a random value kept in $SENTINEL_VAR/agent_gateway.secret (0600) shared by the API and the
gateway processes. It is never logged or returned, and the ArcMate sandbox only reaches the gateway.
"""
from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

HEADER = "X-Sentinel-Agent-Secret"
_cached: str | None = None


def _path() -> Path:
    var = os.environ.get("SENTINEL_VAR") or str(Path(__file__).resolve().parents[2] / "var")
    return Path(var) / "agent_gateway.secret"


def secret() -> str:
    global _cached
    v = (os.environ.get("SENTINEL_AGENT_SECRET") or "").strip()
    if v:
        return v
    if _cached:
        return _cached
    p = _path()
    try:
        if p.is_file() and p.stat().st_size >= 32:
            _cached = p.read_text().strip()
            return _cached
        p.parent.mkdir(parents=True, exist_ok=True)
        tok = secrets.token_urlsafe(32)
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok)
        _cached = tok
    except FileExistsError:  # the other process won the race
        _cached = p.read_text().strip()
    except OSError:
        _cached = secrets.token_urlsafe(32)  # unwritable var: in-process only (gateway inside the API process)
    return _cached


def is_agent(headers) -> bool:
    got = headers.get(HEADER) or ""
    return bool(got) and hmac.compare_digest(got.encode(), secret().encode())
