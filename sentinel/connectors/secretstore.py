"""Connector credentials that are connected from the ArcNave UI (Sign in with GitHub / Google, admin token fallback).

Values live in two places only:
- Secret Manager (one secret per name, e.g. GITHUB_TOKEN), written through the REST API with the Cloud Run service
  account's metadata-server token, so a redeploy or restart keeps the connection;
- this process's memory (`base.RUNTIME`), so a new connection works at once without a redeploy.

Nothing here logs, prints or returns a secret value. Audit lines name the secret and the action only.
Outside Cloud Run (no K_SERVICE and no SENTINEL_SECRET_STORE=gsm) the store is memory-only: tests and local runs never
touch Google Cloud.
"""
from __future__ import annotations

import base64
import os
import threading
import time
from typing import Any

from . import base

SM = "https://secretmanager.googleapis.com/v1"
META = "http://metadata.google.internal/computeMetadata/v1"
# every name the UI flows may write (and the startup loader may read back)
PERSISTED = ("GITHUB_TOKEN", "GITHUB_REPOS", "GITHUB_ACCOUNT", "GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET",
             "GOOGLE_REFRESH_TOKEN", "GOOGLE_REFRESH_CLIENT", "GOOGLE_ACCOUNT_EMAIL",
             "GOOGLE_OAUTH_WEB_CLIENT_ID", "GOOGLE_OAUTH_WEB_CLIENT_SECRET",
             "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GMAIL_SEND_ALLOWLIST", "GMAIL_QUERY_SCOPE",
             "DRIVE_FOLDER_ID", "DRIVE_UPLOAD_FOLDER_ID")
IAM_HINT = ("the runtime service account needs Secret Manager access: gcloud projects add-iam-policy-binding PROJECT "
            "--member serviceAccount:RUNTIME_SA --role roles/secretmanager.admin (or pre-create the secret and grant "
            "roles/secretmanager.secretVersionManager + roles/secretmanager.secretAccessor on it)")
_tok: tuple[str, float] | None = None
_sleep = time.sleep  # tests patch this
_lock = threading.Lock()


class StoreError(base.ConnectorError):
    pass


def enabled() -> bool:
    mode = (os.environ.get("SENTINEL_SECRET_STORE") or "").lower()
    if mode in ("memory", "off", "0"):
        return False
    return mode == "gsm" or bool(os.environ.get("K_SERVICE"))


def audit(event: str, **kw: Any) -> None:
    """One plain line for Cloud Logging. Callers pass names/ids only, never values; redact() is a second guard."""
    bits = " ".join(f"{k}={str(v)[:120]}" for k, v in kw.items() if v not in (None, ""))
    print(base.redact(f"[connectors.audit] {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {event} {bits}"),
          flush=True)


def _project() -> str:
    p = (os.environ.get("SENTINEL_SECRET_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if p:
        return p
    with base.client() as c:
        r = c.get(f"{META}/project/project-id", headers={"metadata-flavor": "Google"})
    if r.status_code != 200 or not r.text.strip():
        raise StoreError("Secret Manager: cannot find the Google Cloud project (set GOOGLE_CLOUD_PROJECT)", 503)
    return r.text.strip()


def _token() -> str:
    global _tok
    with _lock:
        if _tok and time.time() < _tok[1] - 60:
            return _tok[0]
        with base.client() as c:
            r = c.get(f"{META}/instance/service-accounts/default/token", headers={"metadata-flavor": "Google"})
        if r.status_code != 200:
            raise StoreError(f"Secret Manager: no service account token from the metadata server (HTTP {r.status_code})",
                             503)
        j = r.json()
        _tok = (j["access_token"], time.time() + float(j.get("expires_in") or 300))
        return _tok[0]


def _call(method: str, path: str, **kw):
    with base.client() as c:
        return c.request(method, f"{SM}/projects/{_project()}/{path}",
                         headers={"authorization": f"Bearer {_token()}"}, **kw)


def _fail(r, what: str) -> StoreError:
    hint = f"; {IAM_HINT}" if r.status_code == 403 else ""
    try:
        msg = (r.json().get("error") or {}).get("message") or ""
    except ValueError:
        msg = ""
    return StoreError(f"Secret Manager {what}: HTTP {r.status_code} {msg[:200]}{hint}".strip(),
                      403 if r.status_code == 403 else 502)


def _add_version(name: str, value: str) -> str:
    data = base64.b64encode(value.encode()).decode()
    r = _call("POST", f"secrets/{name}:addVersion", json={"payload": {"data": data}})
    if r.status_code == 404:  # first time: create the secret, then add
        cr = _call("POST", "secrets", params={"secretId": name}, json={"replication": {"automatic": {}},
                                                                       "labels": {"sentinel": "connector"}})
        if cr.status_code not in (200, 409):
            raise _fail(cr, f"create {name}")
        r = _call("POST", f"secrets/{name}:addVersion", json={"payload": {"data": data}})
    if r.status_code != 200:
        raise _fail(r, f"add version to {name}")
    return str(r.json().get("name", "")).rsplit("/", 1)[-1]


def _enabled_versions(name: str) -> list[str]:
    r = _call("GET", f"secrets/{name}/versions", params={"filter": "state:ENABLED", "pageSize": 50})
    if r.status_code == 404:
        return []
    if r.status_code != 200:
        raise _fail(r, f"list versions of {name}")
    return [str(v.get("name", "")).rsplit("/", 1)[-1] for v in r.json().get("versions", []) if v.get("name")]


def _disable_all(name: str, keep: str | None = None) -> int:
    n = 0
    for v in _enabled_versions(name):
        if v == keep:
            continue
        r = _call("POST", f"secrets/{name}/versions/{v}:disable", json={})
        if r.status_code != 200:
            raise _fail(r, f"disable {name} version {v}")
        n += 1
    return n


def _access(name: str) -> str | None:
    r = _call("GET", f"secrets/{name}/versions/latest:access")
    if r.status_code in (404, 400, 412):  # no secret / no enabled version / latest disabled
        return None
    if r.status_code != 200:
        raise _fail(r, f"read {name}")
    return base64.b64decode(r.json()["payload"]["data"]).decode()


def put(values: dict[str, str], actor: str = "ui") -> dict[str, Any]:
    """Persist (when Secret Manager is enabled) then hot-load. Older versions are disabled so only one stays live."""
    values = {k: str(v) for k, v in values.items() if k in PERSISTED}
    persisted = False
    if enabled():
        for k, v in values.items():
            ver = _add_version(k, v)
            try:
                _disable_all(k, keep=ver)
            except StoreError as e:  # the new version is live; an old one staying enabled is not fatal
                audit("secret_prune_failed", secret=k, error=str(e)[:160])
            audit("secret_version_added", secret=k, version=ver, actor=actor)
        persisted = True
    base.set_runtime(values)
    return {"persisted": persisted, "names": sorted(values)}


def remove(names: list[str], actor: str = "ui") -> dict[str, Any]:
    names = [n for n in names if n in PERSISTED]
    persisted = False
    if enabled():
        for n in names:
            k = _disable_all(n)
            audit("secret_disabled", secret=n, versions=k, actor=actor)
        persisted = True
    base.clear_runtime(names)
    return {"persisted": persisted, "names": names}


def load_persisted(retries: int = 3, sync: bool = False, quiet: bool = False) -> dict[str, Any]:
    """Startup: names whose env is empty are read back from Secret Manager, so a redeploy keeps the connection.
    Transient failures (metadata server or Secret Manager not ready on a cold start) are retried with backoff.
    sync=True (periodic re-sync): also drops runtime values whose secret has no enabled version any more (a
    disconnect on another instance), but never on a read error, and only for names that came from runtime."""
    if not enabled():
        return {"loaded": [], "enabled": False}
    got: dict[str, str] = {}
    gone: list[str] = []
    todo = [n for n in PERSISTED if not (os.environ.get(n) or "").strip()]
    errors: dict[str, str] = {}
    for attempt in range(max(1, retries)):
        errors = {}
        for n in todo:
            try:
                v = _access(n)
            except Exception as e:
                errors[n] = base.redact(e)[:160]
                continue
            if v:
                got[n] = v
            elif base.source(n) == "runtime":
                gone.append(n)
        todo = list(errors)
        if not todo:
            break
        if attempt + 1 < retries:
            global _tok
            _tok = None  # a stale/failed metadata token is fetched again
            _sleep(min(10.0, 1.5 * 3 ** attempt))
    changed = {k: v for k, v in got.items() if base.RUNTIME.get(k) != v}
    if changed:
        base.set_runtime(changed)
    if sync and gone:
        base.clear_runtime(gone)
    if not quiet or changed or (sync and gone) or errors:
        audit("secrets_synced" if sync else "secrets_loaded", names=",".join(sorted(got)) or "none",
              changed=",".join(sorted(changed)) if sync else None, cleared=",".join(sorted(gone)) if sync else None,
              errors=len(errors))
    for n, e in list(errors.items())[:3]:
        audit("secret_load_error", secret=n, detail=e)
    return {"loaded": sorted(got), "enabled": True, "errors": [f"{n}: {e}" for n, e in errors.items()],
            "cleared": sorted(gone) if sync else []}


def resync_loop(stop: threading.Event, every_s: float | None = None) -> None:
    """Background: re-read the persisted connector secrets every SENTINEL_SECRET_RESYNC_S (default 300 s), so a
    connection made or removed on another instance (or a startup load that failed) converges without a restart."""
    every = float(every_s if every_s is not None else os.environ.get("SENTINEL_SECRET_RESYNC_S") or 300)
    while not stop.wait(max(15.0, every)):
        try:
            load_persisted(retries=1, sync=True, quiet=True)
        except Exception as e:
            audit("secret_resync_failed", error=base.redact(e)[:160])


def reset() -> None:
    global _tok
    _tok = None
