"""End-to-end check of ArcMate file handling against a live ArcMate (`arc-rc1 arcmate serve`, e.g. inside the Sentinel
container): attach every fixture in tests/fixtures/files/ (log, PDF, scanned PDF, xlsx, docx, zip), ask the ArcMate to
analyse them, then ask it to CREATE a PDF report and an xlsx summary, download both through the ArcMate API and check
they are real, non-empty files with the expected content.

    python3 tests/e2e_arcmate_files.py [--url http://127.0.0.1:47970] [--model qwen-anthropic] [--timeout 600]
                                       [--out var/e2e_files] [--json result.json]

Env: ARCMATE_URL, ARCMATE_TOKEN, SENTINEL_ARCMATE_MODEL (same as sentinel/agents/arcmate_backend.py). Not collected
by pytest (needs a running ArcMate and a model). Exit 0 when every check passes; prints a JSON summary.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "files"

# facts planted by tests/fixtures/make_files.py; each must appear in the analysis answer
FACTS = {
    "app.log: 7 ERROR lines": r"\b7\b",
    "incident.pdf: INC-2041": r"INC-?2041",
    "incident.pdf: pool size 20 root cause": r"pool",
    "scanned.pdf (OCR): refund batch 7731": r"7731",
    "scanned.pdf (OCR): total 48,250": r"48[,.\s]?250",
    "metrics.xlsx: checkout p99 peak 2450 ms": r"2[,.]?450",
    "postmortem.docx: action items": r"pool size to 60|saturation alert|load test",
    "bundle.zip: events.csv 4 deploys": r"\b4\b[^.\n]{0,40}deploy|deploy[^.\n]{0,40}\b4\b",
}

ANALYSE = (
    "I attached six files: app.log, incident.pdf, scanned.pdf (a scan with no text layer), metrics.xlsx, "
    "postmortem.docx and bundle.zip (it contains events.csv, config.json and a gzipped log). Open every one of them, "
    "including the files inside the zip, and answer briefly:\n"
    "1. How many ERROR lines are in app.log, and what is the most common error?\n"
    "2. Which incident id and root cause does incident.pdf give?\n"
    "3. What refund batch number and TOTAL does scanned.pdf show?\n"
    "4. What is the peak checkout_p99_ms in metrics.xlsx and at which minute?\n"
    "5. List the action items in postmortem.docx.\n"
    "6. How many 'deploy' events are in bundle.zip's events.csv, and what pool_size does config.json set?"
)

CREATE = (
    "Now create two files from that analysis and share both with me: incident_report.pdf (a short PDF report with a "
    "title, the findings for each file and a chart of checkout_p99_ms per minute) and summary.xlsx (one sheet "
    "'findings' with columns file, finding, value; one row per finding)."
)


class ArcMate:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token

    def req(self, method: str, path: str, body=None, timeout: float = 30.0, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.url + path, data=data, method=method)
        r.add_header("content-type", "application/json")
        if self.token:
            r.add_header("authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                b = resp.read()
                return resp.status, (b if raw else json.loads(b or b"null"))
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")[:500]

    def turn(self, sid: str, text: str, attachments=None, timeout_s: float = 600.0) -> dict:
        body = {"text": text, "wait": True, "timeout_s": timeout_s}
        if attachments:
            body["attachments"] = attachments
        code, r = self.req("POST", f"/v1/sessions/{sid}/messages", body, timeout=timeout_s + 30)
        if code != 200 or not isinstance(r, dict):
            raise RuntimeError(f"message failed: HTTP {code} {r}")
        end = time.time() + timeout_s
        while not r.get("done") and time.time() < end:  # the wait window closed while helpers were still running
            time.sleep(3)
            _, s = self.req("GET", f"/v1/sessions/{sid}")
            if isinstance(s, dict) and not any(str(a.get("status")) in ("running", "busy", "working", "starting", "thinking", "queued")
                                               for a in s.get("agents") or []):
                r["done"] = True
        _, msgs = self.req("GET", f"/v1/sessions/{sid}/messages?after={int(r.get('message_id') or 0)}")
        r["replies"] = [m for m in (msgs if isinstance(msgs, list) else r.get("replies") or []) if m.get("role") == "assistant"]
        return r


def final_text(r: dict) -> str:
    reps = [m for m in r.get("replies") or [] if m.get("text")]
    fin = [m["text"] for m in reps if m.get("kind") == "final"]
    return "\n".join(fin or [m["text"] for m in reps])


def check_pdf(b: bytes) -> tuple[bool, str]:
    if not b.startswith(b"%PDF"):
        return False, "not a PDF (magic bytes)"
    try:
        import pypdf
        rd = pypdf.PdfReader(io.BytesIO(b))
        text = " ".join((p.extract_text() or "") for p in rd.pages)
        imgs = sum(len(p.images) for p in rd.pages)
        ok = len(rd.pages) >= 1 and bool(re.search(r"INC-?2041|checkout|pool", text, re.I))
        return ok, f"{len(rd.pages)} page(s), {len(text)} chars, {imgs} image(s), mentions incident={ok}"
    except ImportError:
        return b"%%EOF" in b[-1024:], f"{len(b)} bytes (pypdf not installed: magic + EOF only)"
    except Exception as e:
        return False, f"pypdf could not parse it: {e}"


def check_xlsx(b: bytes) -> tuple[bool, str]:
    try:
        names = zipfile.ZipFile(io.BytesIO(b)).namelist()
    except zipfile.BadZipFile:
        return False, "not a zip/xlsx"
    if "xl/workbook.xml" not in names:
        return False, "zip without xl/workbook.xml"
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(b), data_only=True)
        rows = sum(ws.max_row for ws in wb.worksheets)
        return rows >= 3, f"sheets={wb.sheetnames} rows={rows}"
    except ImportError:
        return True, "xl/workbook.xml present (openpyxl not installed)"
    except Exception as e:
        return False, f"openpyxl could not open it: {e}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("ARCMATE_URL", "http://127.0.0.1:47970"))
    ap.add_argument("--model", default=os.environ.get("SENTINEL_ARCMATE_MODEL", "qwen-anthropic"))
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--out", default=str(Path(os.environ.get("SENTINEL_VAR", "var")) / "e2e_files"))
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    am = ArcMate(a.url, os.environ.get("ARCMATE_TOKEN", ""))
    res: dict = {"ok": False, "url": a.url, "model": a.model, "checks": {}}
    chk = res["checks"]
    t0 = time.time()
    try:
        code, h = am.req("GET", "/health", timeout=5)
        if code != 200:
            raise RuntimeError(f"ArcMate not reachable at {a.url}: {code} {h}")
        sid = f"e2e-files-{int(t0)}"
        am.req("POST", "/v1/sessions", {"id": sid, "model": a.model})
        res["session"] = sid
        files = sorted(p for p in FIXTURES.iterdir() if p.is_file())
        att = [{"name": p.name, "content_base64": base64.b64encode(p.read_bytes()).decode()} for p in files]
        r1 = am.turn(sid, ANALYSE, att, a.timeout)
        ans = final_text(r1)
        res["analysis"] = ans[:4000]
        res["analysis_s"] = round(time.time() - t0, 1)
        for name, rx in FACTS.items():
            chk[name] = bool(re.search(rx, ans, re.I))
        t1 = time.time()
        r2 = am.turn(sid, CREATE, None, a.timeout)
        res["create_answer"] = final_text(r2)[:2000]
        res["create_s"] = round(time.time() - t1, 1)
        _, arts = am.req("GET", f"/v1/sessions/{sid}/artifacts")
        arts = arts if isinstance(arts, list) else []
        res["artifacts"] = [{k: x.get(k) for k in ("id", "name", "version", "mime", "size")} for x in arts]
        out = Path(a.out) / sid
        out.mkdir(parents=True, exist_ok=True)
        for want, check in ((".pdf", check_pdf), (".xlsx", check_xlsx)):
            cands = [x for x in arts if str(x.get("name", "")).lower().endswith(want)]
            key = f"created {want} downloadable and valid"
            if not cands:
                chk[key] = False
                res[f"{want}_detail"] = "no shared file with this extension"
                continue
            art = max(cands, key=lambda x: (int(x.get("version") or 0), int(x.get("id") or 0)))
            code, blob = am.req("GET", f"/v1/files/{art['id']}", timeout=60, raw=True)
            if code != 200 or not isinstance(blob, bytes) or not blob:
                chk[key], res[f"{want}_detail"] = False, f"download HTTP {code}"
                continue
            (out / art["name"]).write_bytes(blob)
            chk[key], res[f"{want}_detail"] = check(blob)
            res[f"{want}_detail"] += f" ({len(blob)} bytes, saved {out / art['name']})"
        res["ok"] = bool(chk) and all(chk.values())
    except Exception as e:
        res["error"] = str(e)
    res["total_s"] = round(time.time() - t0, 1)
    s = json.dumps(res, indent=1)
    print(s)
    if a.json:
        Path(a.json).write_text(s)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
