"""The New ArcMate interview (arc-harness) knows Sentinel's services from arcmate/sentinel.yaml.

Keeps `extensions.onboarding` in step with the live topology and signal vocabulary, so a goal like
"watch inventory for slow responses" is never met with "which inventory system or connector?".
"""
from pathlib import Path

import yaml

from sentinel.onboarding import SIGNAL_WORDS
from sentinel.topology import TOPOLOGY

CFG = Path(__file__).resolve().parents[1] / "arcmate" / "sentinel.yaml"


def _ob() -> dict:
    return yaml.safe_load(CFG.read_text())["extensions"]["onboarding"]


def test_every_topology_service_is_declared():
    names = [s["name"] for s in _ob()["systems"]]
    assert sorted(names) == sorted(n["id"] for n in TOPOLOGY.to_api()["nodes"])
    assert len(names) == len(set(names))


def test_signals_are_sentinel_signals():
    for s in _ob()["systems"]:
        assert s["signals"], s["name"]
        assert set(s["signals"]) <= set(SIGNAL_WORDS), s["name"]
        assert s.get("description"), s["name"]


def test_aliases_do_not_collide():
    seen: dict[str, str] = {}
    for s in _ob()["systems"]:
        for w in [s["name"], *s.get("aliases", [])]:
            assert w.lower() not in seen, f"{w} is used by {seen.get(w.lower())} and {s['name']}"
            seen[w.lower()] = s["name"]


def test_model_wait_is_bounded_and_no_connector_needed():
    ob = _ob()
    assert 0 < ob["timeout_s"] <= 15
    assert 0 < ob["max_questions"] <= 4
    assert "sentinelctl" in ob["notes"] and "no connector" in ob["notes"]
