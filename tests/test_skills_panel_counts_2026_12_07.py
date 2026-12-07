"""The Skills panel no longer shows use and failure counts (2026-12-07).

The counts were scout_signals rows of type 'skill', fed from turn verdicts.
With the model grade removed nothing updates them, and no other ledger says
which skill a turn loaded, so the panel showed frozen numbers as live. The
list endpoint returns no `performance`, the client draws no line for it, and
migration v52 deletes the stored rows. Tool counters are measured per call
and are untouched.
"""

from __future__ import annotations

from pathlib import Path

from db import models as db
from db.database import connect_sessions

REPO = Path(__file__).resolve().parent.parent


def test_the_skill_list_carries_no_counts(tmp_path, monkeypatch):
    from api.routers.skills import _list_skills
    from core.skills.registry import SkillRegistry

    skills_dir = tmp_path / "skills"
    (skills_dir / "alpha").mkdir(parents=True)
    (skills_dir / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: alpha\n---\n# alpha\n")
    monkeypatch.setattr("config.settings.skills_dir", str(skills_dir))
    fresh = SkillRegistry()
    fresh.scan(skills_dir)
    monkeypatch.setattr("core.skills.registry._skill_registry", fresh)
    # A counter left behind by an older build must not surface either.
    db.upsert_signal("skill", "alpha", delta_successes=3, delta_failures=2)

    rows = _list_skills()["skills"]
    assert [r["name"] for r in rows] == ["alpha"]
    assert "performance" not in rows[0]


def test_the_client_draws_no_skill_counts():
    src = (REPO / "static" / "js" / "components" / "file-panel.js").read_text()
    assert "skill.performance" not in src
    assert "tool.performance" in src, "tool counts are still real and still shown"


def test_v52_deletes_skill_counters_and_keeps_tool_counters(tmp_path, monkeypatch):
    from db import database

    full = list(database.MIGRATIONS)
    assert any(m[0] == 52 for m in full)
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v51.db"))
    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 51])
    database.init_sessions_db()
    db.upsert_signal("skill", "report-writer", delta_successes=4, delta_failures=1)
    db.upsert_signal("tool", "file_read", delta_successes=9)

    monkeypatch.setattr(database, "MIGRATIONS", [m for m in full if m[0] <= 52])
    database.init_sessions_db()
    with connect_sessions() as conn:
        left = [tuple(r) for r in conn.execute("SELECT signal_type, subject FROM scout_signals")]
        assert left == [("tool", "file_read")]
        assert int(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]) == 52
