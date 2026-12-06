"""Real connectors for ArcMates: GitHub, Gmail, Google Drive. See base.py (rules) and gate.py (approval gate)."""
from __future__ import annotations

from . import base
from .base import Connector, ConnectorError, NotAllowed, NotConnected  # noqa: F401
from .github import GitHub
from .google import Drive, Gmail

REGISTRY: dict[str, Connector] = {}


def registry() -> dict[str, Connector]:
    if not REGISTRY:
        for c in (GitHub(), Gmail(), Drive()):
            REGISTRY[c.name] = c
    return REGISTRY


def get(name: str) -> Connector:
    c = registry().get(str(name or "").lower())
    if c is None:
        raise ConnectorError(f"unknown connector {name}; available: {sorted(registry())}", 404)
    return c


def statuses(force: bool = False) -> list[dict]:
    return [status(c.name, force) for c in registry().values()]


def status(name: str, force: bool = False) -> dict:
    """Connector status plus the Connect fields the ArcNave page needs (connect.meta)."""
    from . import connect
    c = get(name)
    return c.status(force) | connect.meta(c.name)


def reset() -> None:
    """Tests: drop cached health/tokens."""
    REGISTRY.clear()


base._RUNTIME_HOOKS.append(reset)  # new credentials -> fresh connectors (no stale health or access tokens)
