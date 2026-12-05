"""ArcMate chat replies: user's language, plain words, one reply; the history lookup gives chat-ready plain text."""
import re
from pathlib import Path

from sentinel import arcnave, history
from sentinel.brain_db import BrainDB

ROOT = Path(__file__).resolve().parent.parent


def test_every_arcmate_prompt_carries_the_chat_rules():
    prof = arcnave._profile({"id": "3", "name": "Database Guardian", "instructions": "",
                             "scope": {"services": ["dbproxy"], "signals": []}})
    skill = (ROOT / "arcmate/skills/sentinel-oncall/SKILL.md").read_text()
    yaml = (ROOT / "arcmate/sentinel.yaml").read_text()
    for text in (prof["instructions"], skill, yaml):
        low = text.lower()
        assert "same language" in low and "tanglish" in low
        assert "one reply" in low or "exactly one" in low
    for text in (prof["instructions"], skill):
        assert "`say`" in text and "INC-n" in text and "sev1" in text
        assert "let me check" in text.lower()


def test_history_say_is_plain(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    db = BrainDB(str(tmp_path / "t.db"))
    iid = db.create_incident("inventory: memory leak", "sev1", ["inventory"], 50)
    db.update_incident(iid, rca={"fault": "memory_leak", "root_cause_service": "inventory", "confidence": 0.9},
                       status="resolved", closed_ts=db.get_incident(iid)["opened_ts"] + 120)
    w = history.window(db, "-1h", "now", "Asia/Kolkata")
    say = w["say"]
    assert say.startswith("One thing broke between") and "memory kept growing" in say and "2 min" in say
    for bad in ("INC-", "sev", "sentinelctl", "confidence", "0.9", "_", "incident(s)"):
        assert bad not in say, bad
    assert w["incidents"][0]["say"] in say and w["answer"].startswith("1 incident(s)")  # technical field unchanged


def test_history_say_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("SENTINEL_VAR", str(tmp_path))
    db = BrainDB(str(tmp_path / "t.db"))
    assert re.match(r"Nothing broke between \S+ and \S+\.$", history.window(db, "-1h", "now", "UTC")["say"])
