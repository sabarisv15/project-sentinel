"""ArcMate integration: agent gateway allowlist, sentinelctl parity, brief building (no LLM, no ArcMate binary)."""
import filecmp
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from sentinel.agents import arcmate_backend as ab

REPO = Path(__file__).resolve().parents[1]


def test_skill_ships_identical_sentinelctl():
    assert filecmp.cmp(REPO / "sentinel" / "cli.py", REPO / "arcmate" / "skills" / "sentinel-oncall" / "sentinelctl", shallow=False)


@pytest.mark.parametrize("method,path,ok", [
    ("GET", "/api/overview", True), ("GET", "/api/incidents/INC-3/context", True), ("GET", "/api/logs", True),
    ("POST", "/api/incidents/INC-3/rca", True), ("POST", "/api/actions/propose", True), ("GET", "/api/actions/7", True),
    ("POST", "/api/incidents/INC-3/verify", True), ("POST", "/api/incidents/INC-3/timeline", True),
    ("POST", "/api/actions/7/approve", False), ("POST", "/api/actions/7/reject", False), ("POST", "/api/chaos", False),
    ("POST", "/api/mode", False), ("POST", "/api/killswitch", False), ("GET", "/api/incidents/../mode", False),
    ("DELETE", "/api/incidents/INC-3", False),
])
def test_gateway_allowlist(method, path, ok):
    hit = any(m == method and rx.match(path) for m, rx, _ in ab.GATEWAY_RULES)
    assert hit is ok


def test_gateway_forces_identity():
    rules = {rx.pattern: f for _, rx, f in ab.GATEWAY_RULES if f}
    propose = next(f for p, f in rules.items() if "propose" in p)
    assert propose({"proposed_by": "human:alice"})["proposed_by"].startswith("arcmate")
    rca = next(f for p, f in rules.items() if "rca" in p)
    assert rca({"source": "builtin"})["source"] == "arcmate"


def test_gateway_end_to_end(monkeypatch):
    seen = []

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            seen.append((self.path, json.loads(self.rfile.read(n))))
            b = b'{"action_id": 1, "status": "pending_approval"}'
            self.send_response(200); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)

    api = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    monkeypatch.setattr(ab, "API", f"http://127.0.0.1:{api.server_port}")
    gw = ThreadingHTTPServer(("127.0.0.1", 0), ab._Gateway)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{gw.server_port}"
    code, r = ab._http("POST", base + "/api/actions/propose", {"incident_id": "INC-1", "kind": "restart", "svc": "payments"})
    assert code == 200 and r["status"] == "pending_approval"
    assert seen[-1][1]["proposed_by"] == "arcmate"
    code, r = ab._http("POST", base + "/api/actions/1/approve", {"by": "arcmate"})
    assert code == 403 and len(seen) == 1
    api.shutdown(); gw.shutdown()


def test_brief_marks_novel_incidents():
    b = ab._brief("INC-9", {"incident": {"title": "payments latency", "severity": "high", "services": ["payments"]},
                            "anomalies": [{"svc": "payments", "metric": "latency_p95_ms", "value": 900}], "similar_incidents": []})
    assert "INC-9" in b and "novel" in b and "sentinel-oncall" in b


def test_fallback_when_arcmate_missing(monkeypatch):
    monkeypatch.setattr(ab, "ARCMATE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(ab, "arc_bin", lambda: None)
    monkeypatch.setattr(ab, "timeline", lambda *a, **k: None)
    monkeypatch.setattr(ab, "start_gateway", lambda: True)
    monkeypatch.setenv("SENTINEL_ARCMATE_WAIT_S", "0")
    # loud: the engine catches this, posts a "fallback" timeline entry and runs the builtin agents
    with pytest.raises(RuntimeError, match="ArcMate not running"):
        ab.investigate_incident("INC-1", {})
    assert ab.LAST_ERROR.get("error")
    assert ab.ask("what is broken?") is None


def test_diagnostics_redacts_secrets(monkeypatch):
    monkeypatch.setenv("SENTINEL_ADMIN_TOKEN", "supersecret-admin-token")
    monkeypatch.setattr(ab, "ARCMATE_URL", "http://127.0.0.1:9")
    ab.log("calling with token supersecret-admin-token and Bearer abcdefghijklmnopqrstuvwxyz", error=True)
    d = ab.diagnostics()
    blob = json.dumps(d)
    assert "supersecret-admin-token" not in blob and "abcdefghijklmnopqrstuvwxyz" not in blob
    for k in ("healthy", "pid", "sandbox", "last_error", "backend_log", "arcmate_log", "api_url", "binary"):
        assert k in d


def test_api_url_follows_port(monkeypatch):
    import importlib
    monkeypatch.delenv("SENTINEL_API_URL", raising=False)
    monkeypatch.delenv("SENTINEL_API_PORT", raising=False)  # the Makefile exports it
    monkeypatch.setenv("PORT", "8080")
    m = importlib.reload(ab)
    try:
        assert m.API == "http://127.0.0.1:8080"
    finally:
        monkeypatch.undo()
        importlib.reload(ab)


def test_sandbox_stack_reads_verify_result(tmp_path, monkeypatch):
    monkeypatch.setattr(ab, "VAR", tmp_path)
    (tmp_path / "sandbox_stack.json").write_text(json.dumps({
        "ok": False, "mode": "bwrap", "bwrap_ok": True, "webgl": True, "failed": ["soffice"], "checked_at": 1.0,
        "checks": {"PY_STACK_OK": {"ok": True, "out": "PY_STACK_OK"}, "soffice": {"ok": False, "out": "not found"}}}))
    s = ab.sandbox_stack()
    assert s["mode"] == "bwrap" and s["webgl"] is True and s["failed"] == ["soffice"]
    assert s["checks"] == {"PY_STACK_OK": "PY_STACK_OK", "soffice": "FAIL: not found"}


def test_verify_sandbox_script_and_fixtures_ship():
    script = REPO / "deploy" / "verify_sandbox.sh"
    assert script.exists() and "BWRAP_OK" in script.read_text() and "PLAYWRIGHT_OK" in script.read_text()
    files = {p.name for p in (REPO / "tests" / "fixtures" / "files").iterdir()}
    assert {"app.log", "incident.pdf", "scanned.pdf", "metrics.xlsx", "postmortem.docx", "bundle.zip"} <= files
    assert b"/Font" not in (REPO / "tests" / "fixtures" / "files" / "scanned.pdf").read_bytes()  # image only: OCR needed
