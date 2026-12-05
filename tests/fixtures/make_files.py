"""Regenerate tests/fixtures/files/ (deterministic): the attachments the ArcMate e2e check (tests/e2e_arcmate_files.py)
asks an ArcMate to analyse. The facts planted here are what tests/e2e_arcmate_files.py expects in the answers:
- app.log: 7 ERROR lines, 5 of them "db pool exhausted" on checkout, first at 10:02:11
- incident.pdf: incident INC-2041, root cause "connection pool size 20", owner team payments
- scanned.pdf: image-only page (no text layer, OCR needed) with "REFUND BATCH 7731 FAILED" and "TOTAL 48,250"
- metrics.xlsx: sheet "latency", p99_ms per service per minute; checkout peaks at 2450 ms
- postmortem.docx: action items table with 3 rows
- bundle.zip: events.csv (12 rows, 4 "deploy") + config.json ({"pool_size": 20}) + app.log.gz
Run: python tests/fixtures/make_files.py  (needs reportlab, openpyxl, python-docx, pillow)"""
import gzip
import io
import json
import zipfile
from pathlib import Path

OUT = Path(__file__).resolve().parent / "files"


def app_log() -> str:
    lines = []
    for i in range(40):
        m, s = 2 + i // 12, (i * 5 + 11) % 60
        ts = f"2026-12-05T10:{m:02d}:{s:02d}Z"
        if i in (0, 6, 12, 18, 30):
            lines.append(f"{ts} ERROR checkout db pool exhausted (active=20 max=20 waiters={10 + i})")
        elif i == 9:
            lines.append(f"{ts} ERROR payments upstream timeout calling checkout after 3000 ms")
        elif i == 25:
            lines.append(f"{ts} ERROR gateway 502 from checkout /api/cart")
        elif i % 7 == 3:
            lines.append(f"{ts} WARN checkout slow query 812 ms SELECT * FROM carts")
        else:
            lines.append(f"{ts} INFO {('checkout', 'payments', 'gateway')[i % 3]} request ok latency_ms={40 + i}")
    return "\n".join(lines) + "\n"


def incident_pdf(path: Path) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path), pagesize=A4, invariant=1)
    y = 800
    for line in ["Incident report INC-2041", "", "Date: 2026-12-05 10:02 UTC   Severity: SEV-2", "Service: checkout",
                 "Owner team: payments", "", "Summary: checkout requests failed for 14 minutes.",
                 "Root cause: connection pool size 20 was too small for the Black Friday load.",
                 "Mitigation: pool raised to 60, checkout restarted at 10:16 UTC.", "Customer impact: 3,112 failed orders."]:
        c.setFont("Helvetica-Bold" if y == 800 else "Helvetica", 16 if y == 800 else 12)
        c.drawString(60, y, line)
        y -= 22
    c.showPage()
    c.save()


def scanned_pdf(path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("L", (1240, 1754), 255)
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 56)
    except OSError:
        font = ImageFont.load_default(size=56)
    for i, t in enumerate(["FINANCE OPS NOTICE", "REFUND BATCH 7731 FAILED", "DATE 2026-12-05", "TOTAL 48,250",
                           "CAUSE CHECKOUT OUTAGE"]):
        d.text((120, 200 + i * 120), t, fill=0, font=font)
    img.save(path, "PDF", resolution=150.0)


def metrics_xlsx(path: Path) -> None:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "latency"
    ws.append(["minute", "checkout_p99_ms", "payments_p99_ms", "gateway_p99_ms", "checkout_errors"])
    for i in range(20):
        co = 180 + (2270 if i == 9 else max(0, 1500 - abs(i - 9) * 300))
        ws.append([f"10:{i:02d}", co, 120 + i * 3, 90 + (i % 4) * 5, 0 if co < 400 else co // 50])
    ws2 = wb.create_sheet("notes")
    ws2.append(["note"])
    ws2.append(["checkout p99 peaked during INC-2041"])
    wb.properties.created = wb.properties.modified = __import__("datetime").datetime(2026, 12, 5)
    wb.save(path)


def postmortem_docx(path: Path) -> None:
    import docx
    d = docx.Document()
    d.core_properties.created = d.core_properties.modified = __import__("datetime").datetime(2026, 12, 5)
    d.add_heading("Postmortem: INC-2041 checkout outage", 1)
    d.add_paragraph("The checkout service exhausted its database connection pool under peak load.")
    t = d.add_table(rows=1, cols=3)
    for c, h in zip(t.rows[0].cells, ["Action item", "Owner", "Due"]):
        c.text = h
    for row in [("Raise pool size to 60", "payments", "2026-12-08"), ("Add pool saturation alert", "sre", "2026-12-10"),
                ("Load test checkout at 3x", "qa", "2026-12-15")]:
        for c, v in zip(t.add_row().cells, row):
            c.text = v
    d.save(path)


def bundle_zip(path: Path, log: str) -> None:
    csv = io.StringIO()
    csv.write("ts,service,event\n")
    for i in range(12):
        csv.write(f"2026-12-05T09:{i * 4:02d}:00Z,{('checkout', 'payments', 'gateway')[i % 3]},"
                  f"{'deploy' if i % 3 == 0 else 'scale'}\n")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in [("events.csv", csv.getvalue().encode()),
                           ("config.json", json.dumps({"service": "checkout", "pool_size": 20}, indent=1).encode()),
                           ("app.log.gz", gzip.compress(log.encode(), mtime=0))]:
            z.writestr(zipfile.ZipInfo(name, (2026, 12, 5, 10, 0, 0)), data)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    log = app_log()
    (OUT / "app.log").write_text(log)
    incident_pdf(OUT / "incident.pdf")
    scanned_pdf(OUT / "scanned.pdf")
    metrics_xlsx(OUT / "metrics.xlsx")
    postmortem_docx(OUT / "postmortem.docx")
    bundle_zip(OUT / "bundle.zip", log)
    for p in sorted(OUT.iterdir()):
        print(f"{p.name:18s} {p.stat().st_size:8d} bytes")


if __name__ == "__main__":
    main()
