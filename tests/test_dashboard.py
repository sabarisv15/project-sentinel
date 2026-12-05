"""Dashboard build checks: dist exists, references real assets, and the TS unit tests pass."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DASH = Path(__file__).resolve().parent.parent / "dashboard"
DIST = DASH / "dist"


def test_dashboard_sources_present():
    for f in ["package.json", "package-lock.json", "index.html", "vite.config.ts", "src/main.tsx", "src/api/mock.ts"]:
        assert (DASH / f).exists(), f


@pytest.mark.skipif(not (DIST / "index.html").exists(), reason="dashboard not built (make dashboard)")
def test_dist_index_references_existing_assets():
    html = (DIST / "index.html").read_text()
    assets = re.findall(r'(?:src|href)="/(assets/[^"]+)"', html)
    assert assets, "no bundled assets referenced"
    for a in assets:
        assert (DIST / a).exists(), a


@pytest.mark.skipif(
    shutil.which("npx") is None or not (DASH / "node_modules").exists(), reason="node deps not installed"
)
def test_dashboard_unit_tests():
    r = subprocess.run(["npx", "vitest", "run"], cwd=DASH, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
