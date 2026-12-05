"""Remediation executors.

Interface (every call returns {"ok": bool, "detail": str, ...} and is idempotent):
  restart(svc), scale(svc, replicas), rollback(svc), isolate(svc), unisolate(svc),
  clear_cache(svc), status(svc), plan(kind, svc, **params) (dry-run: what would happen + rollback plan)

Backends:
  LocalExecutor    - talks to sentinel/supervisor.py control API and var/deploy/<svc>.json
  CloudRunExecutor - Cloud Run Admin REST API v2 via google-auth
Pick with get_executor() using env SENTINEL_EXECUTOR=local|cloudrun (default local).
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from services.common import SERVICES, read_deploy, url_of, write_deploy

MAX_REPLICAS = int(os.environ.get("SENTINEL_MAX_REPLICAS", "10"))
ACTIONS = ("restart", "scale", "rollback", "isolate", "unisolate", "clear_cache")


def _res(ok: bool, detail: str, **extra: Any) -> dict[str, Any]:
    return {"ok": bool(ok), "detail": detail, **extra}


def _audit(svc: str, detail: str) -> None:
    try:
        from sentinel.store import Store

        s = Store()
        s.add_event(svc, "action", detail)
        s.close()
    except Exception:
        pass


ROLLBACK_PLANS = {
    "restart": "stateless restart; nothing to undo (process state is rebuilt from config)",
    "scale": "scale back to the previous replica count ({prev})",
    "rollback": "roll forward to {version} if the previous release is also unhealthy",
    "isolate": "unisolate {svc} (re-enable traffic) via circuit breaker reset",
    "unisolate": "isolate {svc} again",
    "clear_cache": "cache warms up automatically; nothing to undo",
}


class Executor:
    name = "base"

    def restart(self, svc: str) -> dict[str, Any]: raise NotImplementedError
    def scale(self, svc: str, replicas: int) -> dict[str, Any]: raise NotImplementedError
    def rollback(self, svc: str) -> dict[str, Any]: raise NotImplementedError
    def isolate(self, svc: str) -> dict[str, Any]: raise NotImplementedError
    def unisolate(self, svc: str) -> dict[str, Any]: raise NotImplementedError
    def clear_cache(self, svc: str) -> dict[str, Any]: raise NotImplementedError
    def status(self, svc: str) -> dict[str, Any]: raise NotImplementedError

    def execute(self, kind: str, svc: str, **params: Any) -> dict[str, Any]:
        """Dispatch by action kind (used by the Remediator)."""
        if kind not in ACTIONS:
            return _res(False, f"unknown action {kind}")
        try:
            if kind == "scale":
                return self.scale(svc, int(params.get("replicas", 2)))
            return getattr(self, kind)(svc)
        except Exception as e:  # executors never raise to the agent loop
            return _res(False, f"{kind} {svc} failed: {type(e).__name__}: {e}")

    def plan(self, kind: str, svc: str, **params: Any) -> dict[str, Any]:
        st = {}
        try:
            st = self.status(svc)
        except Exception:
            pass
        prev = st.get("replicas", 1)
        version = st.get("version", "?")
        desc = {
            "restart": f"restart {svc} ({self.name})",
            "scale": f"scale {svc} from {prev} to {params.get('replicas', 2)} replicas",
            "rollback": f"roll back {svc} from {version} to {st.get('previous', '?')}",
            "isolate": f"isolate {svc} (callers use fallbacks)",
            "unisolate": f"re-enable traffic to {svc}",
            "clear_cache": f"clear in-memory cache of {svc}",
        }.get(kind, kind)
        return _res(True, desc, dry_run=True, action=kind, svc=svc, params=params,
                    rollback_plan=ROLLBACK_PLANS.get(kind, "n/a").format(prev=prev, version=version, svc=svc))


class LocalExecutor(Executor):
    name = "local"

    def __init__(self, supervisor_url: str | None = None, client: httpx.Client | None = None, audit: bool = True):
        self.sup = supervisor_url or os.environ.get("SENTINEL_SUPERVISOR_URL", "http://127.0.0.1:8090")
        self.client = client or httpx.Client(timeout=30.0)
        self.audit = audit

    def _check(self, svc: str) -> dict[str, Any] | None:
        if svc not in SERVICES:
            return _res(False, f"unknown service {svc}")
        return None

    def _done(self, svc: str, r: dict[str, Any]) -> dict[str, Any]:
        if self.audit:
            _audit(svc, f"{r['detail']} ok={r['ok']}")
        return r

    def restart(self, svc: str) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        try:
            r = self.client.post(f"{self.sup}/procs/{svc}/restart").json()
        except Exception as ex:
            return self._done(svc, _res(False, f"supervisor unreachable: {type(ex).__name__}"))
        return self._done(svc, _res(r.get("ok", False), r.get("detail", f"restart {svc}"),
                                    pid=(r.get("status") or {}).get("pid")))

    def scale(self, svc: str, replicas: int) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        n = max(1, min(MAX_REPLICAS, int(replicas)))
        cfg = read_deploy(svc)
        prev = int(cfg.get("replicas", 1))
        if prev == n:
            return self._done(svc, _res(True, f"{svc} already at {n} replicas", replicas=n, previous_replicas=prev))
        cfg["replicas"] = n
        write_deploy(svc, cfg)
        self._reload(svc)
        return self._done(svc, _res(True, f"scaled {svc} {prev}->{n} replicas", replicas=n, previous_replicas=prev))

    def _reload(self, svc: str) -> None:
        try:
            self.client.post(url_of(svc) + "/_admin/reload", timeout=3)
        except Exception:
            pass  # service picks the change up from the file within ~0.5 s anyway

    def rollback(self, svc: str) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        cfg = read_deploy(svc)
        flags = dict(cfg.get("flags") or {})
        cur, prev = cfg.get("version"), cfg.get("previous")
        if not flags.get("bug") and cfg.get("rolled_back_from"):
            return self._done(svc, _res(True, f"{svc} already rolled back to {cur}", version=cur))
        if not prev or prev == cur:
            return self._done(svc, _res(False, f"{svc} has no previous release to roll back to", version=cur))
        flags.pop("bug", None)
        cfg.update({"version": prev, "previous": cur, "rolled_back_from": cur, "flags": flags,
                    "deployed_ts": time.time()})
        write_deploy(svc, cfg)
        r = self.restart(svc)
        return self._done(svc, _res(r["ok"], f"rolled back {svc} {cur}->{prev}" + ("" if r["ok"] else
                                    f" (restart: {r['detail']})"), version=prev, from_version=cur))

    def _flag(self, svc: str, isolated: bool) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        cfg = read_deploy(svc)
        flags = dict(cfg.get("flags") or {})
        if bool(flags.get("isolated")) == isolated:
            return self._done(svc, _res(True, f"{svc} already {'isolated' if isolated else 'serving'}"))
        flags["isolated"] = isolated
        if not isolated:
            flags.pop("isolated")
        cfg["flags"] = flags
        write_deploy(svc, cfg)
        return self._done(svc, _res(True, f"{'isolated' if isolated else 'unisolated'} {svc}"))

    def isolate(self, svc: str) -> dict[str, Any]:
        return self._flag(svc, True)

    def unisolate(self, svc: str) -> dict[str, Any]:
        return self._flag(svc, False)

    def clear_cache(self, svc: str) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        try:
            r = self.client.post(url_of(svc) + "/_admin/clear_cache", timeout=5).json()
            return self._done(svc, _res(True, f"{svc}: {r.get('detail', 'cache cleared')}"))
        except Exception as ex:
            return self._done(svc, _res(False, f"clear_cache {svc} failed: {type(ex).__name__}"))

    def status(self, svc: str) -> dict[str, Any]:
        if (e := self._check(svc)):
            return e
        cfg = read_deploy(svc)
        out: dict[str, Any] = {"svc": svc, "version": cfg.get("version"), "previous": cfg.get("previous"),
                               "replicas": cfg.get("replicas", 1),
                               "isolated": bool((cfg.get("flags") or {}).get("isolated"))}
        try:
            out["process"] = self.client.get(f"{self.sup}/procs/{svc}", timeout=3).json()
        except Exception:
            out["process"] = None
        try:
            h = self.client.get(url_of(svc) + "/health", timeout=2).json()
            out["health"] = h.get("status", "ok")
        except Exception:
            out["health"] = "down"
        return _res(out["health"] != "down", f"{svc} is {out['health']}", **out)


class CloudRunExecutor(Executor):
    """Cloud Run Admin API v2.

    restart  -> PATCH service with a bumped template annotation (forces a new revision)
    scale    -> template.scaling.minInstanceCount = n (maxInstanceCount raised if needed)
    rollback -> route 100% traffic to the previous ready revision
    isolate  -> ingress INGRESS_TRAFFIC_INTERNAL_ONLY; unisolate -> INGRESS_TRAFFIC_ALL
    Env: GOOGLE_CLOUD_PROJECT, SENTINEL_CLOUDRUN_REGION (asia-south1), SENTINEL_CLOUDRUN_PREFIX (sentinel-),
         SENTINEL_CLOUDRUN_SERVICE_MAP (JSON {svc: cloud_run_service_name}).
    """

    name = "cloudrun"
    API = "https://run.googleapis.com/v2"
    ANNOTATION = "sentinel.dev/restarted-at"

    def __init__(self, project: str | None = None, region: str | None = None, session: Any = None,
                 prefix: str | None = None, service_map: dict[str, str] | None = None, wait: bool = False):
        self.project = project or os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT", "")
        self.region = region or os.environ.get("SENTINEL_CLOUDRUN_REGION", "asia-south1")
        self.prefix = prefix if prefix is not None else os.environ.get("SENTINEL_CLOUDRUN_PREFIX", "sentinel-")
        self.service_map = service_map or json.loads(os.environ.get("SENTINEL_CLOUDRUN_SERVICE_MAP", "{}") or "{}")
        self.wait = wait
        self._session = session

    @property
    def session(self) -> Any:
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            creds, proj = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            self.project = self.project or proj or ""
            self._session = AuthorizedSession(creds)
        return self._session

    def _svc_name(self, svc: str) -> str:
        return self.service_map.get(svc, f"{self.prefix}{svc}")

    def _url(self, svc: str) -> str:
        return f"{self.API}/projects/{self.project}/locations/{self.region}/services/{self._svc_name(svc)}"

    def _get(self, url: str, **kw: Any) -> dict[str, Any]:
        r = self.session.get(url, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"GET {url} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    def _patch(self, svc: str, service: dict[str, Any], mask: str) -> dict[str, Any]:
        body = {k: v for k, v in service.items() if k not in ("etag",)}
        tmpl = body.get("template")
        if isinstance(tmpl, dict):
            tmpl.pop("revision", None)  # let Cloud Run name the new revision
        # Full-object PATCH of the service we just GET'ed (output-only fields are ignored by the API).
        # updateMask is opt-in via SENTINEL_CLOUDRUN_UPDATE_MASK=1.
        params = {"updateMask": mask} if os.environ.get("SENTINEL_CLOUDRUN_UPDATE_MASK") == "1" else {}
        r = self.session.patch(self._url(svc), params=params, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"PATCH {svc} -> {r.status_code}: {r.text[:300]}")
        op = r.json()
        if self.wait and op.get("name") and not op.get("done"):
            for _ in range(60):
                time.sleep(2)
                op = self._get(f"{self.API}/{op['name']}")
                if op.get("done"):
                    break
        return op

    def restart(self, svc: str) -> dict[str, Any]:
        try:
            s = self._get(self._url(svc))
            tmpl = s.setdefault("template", {})
            ann = dict(tmpl.get("annotations") or {})
            ann[self.ANNOTATION] = str(int(time.time()))
            tmpl["annotations"] = ann
            op = self._patch(svc, s, "template.annotations")
            return _res(True, f"new revision requested for {self._svc_name(svc)}", operation=op.get("name"))
        except Exception as e:
            return _res(False, f"restart {svc} failed: {e}")

    def scale(self, svc: str, replicas: int) -> dict[str, Any]:
        """Scale = template.scaling.maxInstanceCount (capacity ceiling); minInstanceCount kept <= max."""
        try:
            n = max(1, min(int(os.environ.get("SENTINEL_CLOUDRUN_MAX", "100")), int(replicas)))
            s = self._get(self._url(svc))
            tmpl = s.setdefault("template", {})
            sc = dict(tmpl.get("scaling") or {})
            prev = int(sc.get("maxInstanceCount", 0) or 0)
            if prev == n:
                return _res(True, f"{svc} already at max {n} instances", replicas=n)
            sc["maxInstanceCount"] = n
            if int(sc.get("minInstanceCount", 0) or 0) > n:
                sc["minInstanceCount"] = n
            tmpl["scaling"] = sc
            op = self._patch(svc, s, "template.scaling")
            return _res(True, f"scaled {self._svc_name(svc)} max instances {prev}->{n}",
                        replicas=n, previous_replicas=prev, operation=op.get("name"))
        except Exception as e:
            return _res(False, f"scale {svc} failed: {e}")

    def _revisions(self, svc: str) -> list[dict[str, Any]]:
        data = self._get(self._url(svc) + "/revisions")
        revs = data.get("revisions", [])
        return sorted(revs, key=lambda r: r.get("createTime", ""), reverse=True)

    def rollback(self, svc: str) -> dict[str, Any]:
        try:
            s = self._get(self._url(svc))
            latest = (s.get("latestReadyRevision") or "").split("/")[-1]
            revs = [r for r in self._revisions(svc) if self._ready(r)]
            names = [r["name"].split("/")[-1] for r in revs]
            traffic = s.get("traffic") or []
            pinned = [t for t in traffic if t.get("revision") and int(t.get("percent", 0)) == 100]
            if pinned and pinned[0]["revision"] != latest and pinned[0]["revision"] in names:
                return _res(True, f"{svc} already routed to {pinned[0]['revision']}", revision=pinned[0]["revision"])
            older = [n for n in names if n != latest]
            if not older:
                return _res(False, f"{svc} has no previous ready revision")
            target = older[0]
            s["traffic"] = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": target, "percent": 100}]
            op = self._patch(svc, s, "traffic")
            return _res(True, f"routed 100% of {svc} traffic {latest}->{target}", revision=target,
                        from_revision=latest, operation=op.get("name"))
        except Exception as e:
            return _res(False, f"rollback {svc} failed: {e}")

    @staticmethod
    def _ready(rev: dict[str, Any]) -> bool:
        for c in rev.get("conditions", []):
            if c.get("type") == "Ready":
                return c.get("state") == "CONDITION_SUCCEEDED"
        return True

    def _ingress(self, svc: str, ingress: str) -> dict[str, Any]:
        try:
            s = self._get(self._url(svc))
            if s.get("ingress") == ingress:
                return _res(True, f"{svc} ingress already {ingress}")
            s["ingress"] = ingress
            op = self._patch(svc, s, "ingress")
            return _res(True, f"{svc} ingress -> {ingress}", operation=op.get("name"))
        except Exception as e:
            return _res(False, f"ingress change on {svc} failed: {e}")

    def isolate(self, svc: str) -> dict[str, Any]:
        return self._ingress(svc, "INGRESS_TRAFFIC_INTERNAL_ONLY")

    def unisolate(self, svc: str) -> dict[str, Any]:
        return self._ingress(svc, "INGRESS_TRAFFIC_ALL")

    def clear_cache(self, svc: str) -> dict[str, Any]:
        return _res(False, "clear_cache is not supported on Cloud Run; use restart (new revision)")

    def status(self, svc: str) -> dict[str, Any]:
        try:
            s = self._get(self._url(svc))
            ready = any(c.get("type") == "Ready" and c.get("state") == "CONDITION_SUCCEEDED"
                        for c in s.get("conditions", []) + ([s["terminalCondition"]] if s.get("terminalCondition") else []))
            sc = (s.get("template") or {}).get("scaling") or {}
            return _res(ready, f"{svc} {'ready' if ready else 'not ready'}", svc=svc,
                        revision=(s.get("latestReadyRevision") or "").split("/")[-1],
                        replicas=sc.get("minInstanceCount", 0), traffic=s.get("traffic"),
                        ingress=s.get("ingress"), uri=s.get("uri"))
        except Exception as e:
            return _res(False, f"status {svc} failed: {e}")


CLOUD_DEMO_SVC = os.environ.get("SENTINEL_CLOUD_DEMO_SVC", "demo-app")


class HybridExecutor(Executor):
    """Local demo services are healed in-container (LocalExecutor); the logical service
    `demo-app` maps to a real Cloud Run service (env SENTINEL_CLOUDRUN_DEMO_SERVICE,
    default sentinel-demo-app) so restart/scale/rollback are real Cloud Run operations.
    With SENTINEL_CLOUDRUN_MIRROR=1, successful local restart/scale/rollback actions are also
    mirrored onto the Cloud Run demo service (in the background) to demonstrate the cloud path.
    """

    name = "hybrid"

    def __init__(self, local: Executor | None = None, cloud: CloudRunExecutor | None = None,
                 mirror: bool | None = None):
        self.local = local or LocalExecutor()
        target = os.environ.get("SENTINEL_CLOUDRUN_DEMO_SERVICE", "sentinel-demo-app")
        self.cloud = cloud or CloudRunExecutor(service_map={CLOUD_DEMO_SVC: target})
        self.mirror = (os.environ.get("SENTINEL_CLOUDRUN_MIRROR") == "1") if mirror is None else mirror
        self.mirrored: list[dict[str, Any]] = []

    def _route(self, svc: str) -> Executor:
        return self.cloud if svc == CLOUD_DEMO_SVC else self.local

    def _mirror(self, kind: str, *args: Any) -> None:
        if not self.mirror:
            return
        import threading

        def go() -> None:
            r = getattr(self.cloud, kind)(CLOUD_DEMO_SVC, *args)
            self.mirrored.append({"ts": time.time(), "kind": kind, **r})
            _audit(CLOUD_DEMO_SVC, f"[cloudrun mirror] {r.get('detail')} ok={r.get('ok')}")

        threading.Thread(target=go, daemon=True).start()

    def restart(self, svc: str) -> dict[str, Any]:
        r = self._route(svc).restart(svc)
        if svc != CLOUD_DEMO_SVC and r.get("ok"):
            self._mirror("restart")
        return r

    def scale(self, svc: str, replicas: int) -> dict[str, Any]:
        r = self._route(svc).scale(svc, replicas)
        if svc != CLOUD_DEMO_SVC and r.get("ok"):
            self._mirror("scale", replicas)
        return r

    def rollback(self, svc: str) -> dict[str, Any]:
        r = self._route(svc).rollback(svc)
        if svc != CLOUD_DEMO_SVC and r.get("ok"):
            self._mirror("rollback")
        return r

    def isolate(self, svc: str) -> dict[str, Any]:
        return self._route(svc).isolate(svc)

    def unisolate(self, svc: str) -> dict[str, Any]:
        return self._route(svc).unisolate(svc)

    def clear_cache(self, svc: str) -> dict[str, Any]:
        return self._route(svc).clear_cache(svc)

    def status(self, svc: str) -> dict[str, Any]:
        return self._route(svc).status(svc)


_EXEC: Executor | None = None


def get_executor(kind: str | None = None) -> Executor:
    """Executor factory: env SENTINEL_EXECUTOR=local|cloudrun|hybrid (default local)."""
    global _EXEC
    kind = (kind or os.environ.get("SENTINEL_EXECUTOR", "local")).lower()
    if _EXEC is None or _EXEC.name != kind:
        if kind == "cloudrun":
            _EXEC = CloudRunExecutor()
        elif kind == "hybrid":
            _EXEC = HybridExecutor()
        else:
            _EXEC = LocalExecutor()
    return _EXEC
