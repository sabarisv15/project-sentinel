"""GitHub connector: fine-grained PAT in GITHUB_TOKEN, repos restricted to GITHUB_REPOS ("owner/repo,owner/repo").

Reads: issues, pulls, file, ci. Writes (approval only): create_issue, comment.
"""
from __future__ import annotations

import base64
import os
import re
from typing import Any

from .base import ConnectorError, Connector, NotAllowed, check_http, client, clip, csv_env, env

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
_REPO = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
MAX_TITLE, MAX_BODY = 256, 60_000


class GitHub(Connector):
    name = "github"
    title = "GitHub"
    description = "Read issues, pull requests, files and CI status; create issues and comments after your OK."
    reads = {"issues": "list issues (state, limit)", "pulls": "list pull requests", "file": "read a file at a ref",
             "ci": "CI status (check runs + commit statuses) for a ref"}
    writes = {"create_issue": "create an issue", "comment": "comment on an issue or pull request"}

    def missing_env(self) -> list[str]:
        return [n for n in ("GITHUB_TOKEN", "GITHUB_REPOS") if not env(n)]

    def status(self, force: bool = False) -> dict[str, Any]:
        s = super().status(force)
        if s["state"] == "not_connected" and env("GITHUB_TOKEN") and not env("GITHUB_REPOS"):
            s |= {"state": "needs_repos", "status": "needs_repos", "label": "Signed in – pick repositories",
                  "detail": "Choose which repositories ArcMates may use."}
        return s

    def repos(self) -> list[str]:
        return [r for r in csv_env("GITHUB_REPOS") if _REPO.match(r)]

    def config_summary(self) -> dict[str, Any]:
        return {"repos": self.repos()}

    def _repo(self, repo: str | None) -> str:
        allowed = self.repos()
        repo = (repo or (allowed[0] if len(allowed) == 1 else "")).strip()
        if not repo:
            raise ConnectorError(f"repo is required (allowed: {allowed})", 422)
        if repo.lower() not in {r.lower() for r in allowed}:
            raise NotAllowed(f"repo {repo} is not in GITHUB_REPOS (allowed: {allowed})")
        return repo

    def _get(self, path: str, params: dict | None = None) -> Any:
        with client() as c:
            r = c.get(API + path, params=params, headers=self._h())
        return check_http(r, f"GitHub GET {path.split('?')[0]}")

    def _post(self, path: str, body: dict) -> Any:
        with client() as c:
            r = c.post(API + path, json=body, headers=self._h())
        return check_http(r, f"GitHub POST {path}")

    def _h(self) -> dict:
        return {"authorization": f"Bearer {env('GITHUB_TOKEN')}", "accept": "application/vnd.github+json",
                "x-github-api-version": "2022-11-28"}

    def check(self) -> str:
        repos = self.repos()
        if not repos:
            raise ConnectorError("GITHUB_REPOS has no valid owner/repo entries", 409)
        ok = []
        for r in repos[:5]:
            j = self._get(f"/repos/{r}")
            ok.append(j.get("full_name") or r)
        return f"token can read {', '.join(ok)}"

    # ---- reads
    @staticmethod
    def _issue(i: dict) -> dict:
        return {"number": i.get("number"), "title": i.get("title"), "state": i.get("state"),
                "user": (i.get("user") or {}).get("login"), "labels": [x.get("name") for x in i.get("labels") or []],
                "created_at": i.get("created_at"), "updated_at": i.get("updated_at"), "url": i.get("html_url"),
                "comments": i.get("comments")}

    def r_issues(self, repo: str | None = None, state: str = "open", limit: int = 20, labels: str | None = None):
        repo = self._repo(repo)
        state = state if state in ("open", "closed", "all") else "open"
        q = {"state": state, "per_page": max(1, min(int(limit), 100))}
        if labels:
            q["labels"] = labels
        items = self._get(f"/repos/{repo}/issues", q)
        return {"repo": repo, "issues": [self._issue(i) for i in items if "pull_request" not in i]}

    def r_pulls(self, repo: str | None = None, state: str = "open", limit: int = 20):
        repo = self._repo(repo)
        state = state if state in ("open", "closed", "all") else "open"
        items = self._get(f"/repos/{repo}/pulls", {"state": state, "per_page": max(1, min(int(limit), 100))})
        return {"repo": repo, "pulls": [{**self._issue(p), "draft": p.get("draft"),
                                         "head": (p.get("head") or {}).get("ref"),
                                         "base": (p.get("base") or {}).get("ref"),
                                         "sha": (p.get("head") or {}).get("sha")} for p in items]}

    def r_file(self, path: str, repo: str | None = None, ref: str | None = None):
        repo = self._repo(repo)
        path = str(path or "").lstrip("/")
        if not path or ".." in path.split("/"):
            raise ConnectorError("path is required and may not contain '..'", 422)
        j = self._get(f"/repos/{repo}/contents/{path}", {"ref": ref} if ref else None)
        if isinstance(j, list):
            return {"repo": repo, "path": path, "type": "dir",
                    "entries": [{"name": e.get("name"), "type": e.get("type"), "size": e.get("size")} for e in j]}
        if j.get("encoding") != "base64":
            raise ConnectorError(f"{path} is not a regular file (or is too large for the contents API)", 422)
        raw = base64.b64decode(j.get("content") or "")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"repo": repo, "path": path, "binary": True, "size": len(raw)}
        return {"repo": repo, "path": path, "ref": ref, "sha": j.get("sha"), "size": len(raw), "text": clip(text)}

    def r_ci(self, repo: str | None = None, ref: str | None = None):
        repo = self._repo(repo)
        if not ref:
            ref = self._get(f"/repos/{repo}").get("default_branch") or "main"
        runs = self._get(f"/repos/{repo}/commits/{ref}/check-runs", {"per_page": 50})
        st = self._get(f"/repos/{repo}/commits/{ref}/status")
        checks = [{"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"),
                   "url": r.get("html_url")} for r in runs.get("check_runs") or []]
        bad = [c for c in checks if c["conclusion"] in ("failure", "timed_out", "cancelled", "action_required")]
        pending = [c for c in checks if c["status"] != "completed"]
        overall = "failure" if bad or st.get("state") == "failure" else (
            "pending" if pending or st.get("state") == "pending" and st.get("statuses") else "success")
        return {"repo": repo, "ref": ref, "overall": overall, "combined_status": st.get("state"),
                "checks": checks, "statuses": [{"context": s.get("context"), "state": s.get("state"),
                                                "description": s.get("description")} for s in st.get("statuses") or []]}

    # ---- writes: prepare (validate + preview) / execute
    def p_create_issue(self, title: str, body: str = "", repo: str | None = None, labels: list | None = None):
        repo = self._repo(repo)
        title = str(title or "").strip()
        if not title:
            raise ConnectorError("title is required", 422)
        if len(title) > MAX_TITLE or len(body or "") > MAX_BODY:
            raise ConnectorError(f"title max {MAX_TITLE} chars, body max {MAX_BODY}", 422)
        labels = [str(x)[:50] for x in (labels or [])][:10]
        p = {"repo": repo, "title": title, "body": body or "", "labels": labels}
        return p, {"summary": f"Create issue in {repo}: {title}", "repo": repo, "title": title,
                   "body": clip(body or "", 1500), "labels": labels}

    def x_create_issue(self, repo: str, title: str, body: str = "", labels: list | None = None):
        repo = self._repo(repo)
        b = {"title": title, "body": body}
        if labels:
            b["labels"] = labels
        j = self._post(f"/repos/{repo}/issues", b)
        return {"ok": True, "detail": f"created {repo}#{j.get('number')}", "number": j.get("number"),
                "url": j.get("html_url")}

    def p_comment(self, number: int, body: str, repo: str | None = None):
        repo = self._repo(repo)
        try:
            number = int(number)
        except (TypeError, ValueError):
            raise ConnectorError("number must be an issue/PR number", 422)
        if not str(body or "").strip() or len(body) > MAX_BODY:
            raise ConnectorError(f"body is required (max {MAX_BODY} chars)", 422)
        p = {"repo": repo, "number": number, "body": body}
        return p, {"summary": f"Comment on {repo}#{number}", "repo": repo, "number": number,
                   "body": clip(body, 1500)}

    def x_comment(self, repo: str, number: int, body: str):
        repo = self._repo(repo)
        j = self._post(f"/repos/{repo}/issues/{int(number)}/comments", {"body": body})
        return {"ok": True, "detail": f"commented on {repo}#{number}", "url": j.get("html_url"), "id": j.get("id")}
