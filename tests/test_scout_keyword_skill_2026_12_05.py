"""Keyword skill pointer when the scout names no skill (P10, 2026-12-05).

A media-heavy brief classed as `coding` came back with no skill; the agent
found the right one itself a round later. When the validated report has no
skill, the brief is matched against the skill index and a clear winner is
NAMED in the briefing — never auto-loaded.
"""

from __future__ import annotations

import pytest

from core.scout.report import ScoutReport

MEDIA_BRIEF = (
    "Build a story web page with pictures, music and video for a short picture book " "about a ferry crossing at night."
)
CODING_BRIEF = "Refactor the connection pool in server.py so it retries on timeout, and add unit tests."


def _write_skill(root, name, description, tags):
    d = root / name
    d.mkdir()
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\ntags: [{', '.join(tags)}]\n---\n# {name}\n\nDo the steps.\n"
    )


@pytest.fixture
def skill_reg(tmp_path, monkeypatch):
    from core.skills.registry import SkillRegistry

    monkeypatch.setattr("config.settings.skills_dir", str(tmp_path))
    _write_skill(
        tmp_path,
        "media-studio",
        "Make pictures, video clips, music and narration for stories and picture books.",
        ["story", "image", "video", "music", "narration"],
    )
    _write_skill(
        tmp_path,
        "python-lint",
        "Lint and format Python source files.",
        ["python", "lint", "format"],
    )
    reg = SkillRegistry()
    reg.scan(tmp_path)
    monkeypatch.setattr("core.skills.registry._skill_registry", reg)
    return reg


def _report(**kw):
    kw.setdefault("approach_guidance", "1. do it\n2. check it\n3. report\n")
    return ScoutReport(**kw)


def test_media_brief_gets_pointer_not_autoload(skill_reg):
    from core.scout.runner import _validate_report

    out = _validate_report(_report(recommended_skills=[]), "s1", MEDIA_BRIEF)

    assert out.suggested_skill == "media-studio"
    assert out.suggested_skill_source == "keyword"
    # Pointer only: nothing auto-loaded, recommended list untouched.
    assert out.recommended_skills == []
    assert out.injected_skill_name == ""
    assert out.injected_skill == ""
    assert "[source=keyword]" in out.skill_rationale

    section = out.to_system_prompt_section()
    assert "Possibly relevant skill (keyword match): media-studio" in section
    assert 'load_skill("media-studio")' in section
    assert "[ACTIVE SKILL" not in section
    assert "[SKILL FOR THIS TASK" not in section


def test_pointer_covers_text_parse_path(skill_reg):
    from core.scout.runner import _parse_scout_response, _validate_report

    parsed = _parse_scout_response(
        '{"approach_guidance": "1. a\\n2. b\\n3. c", "recommended_tools": [], "recommended_skills": []}'
    )
    out = _validate_report(parsed, "s1", MEDIA_BRIEF)
    assert out.suggested_skill == "media-studio"
    assert out.injected_skill_name == ""


def test_generic_coding_brief_gets_nothing(skill_reg):
    from core.scout.runner import _validate_report

    out = _validate_report(_report(recommended_skills=[]), "s1", CODING_BRIEF)
    assert out.suggested_skill == ""
    assert out.suggested_skill_source == ""
    assert "Possibly relevant skill" not in out.to_system_prompt_section()


def test_disabled_skill_never_suggested(skill_reg):
    from core.scout.runner import _validate_report

    skill_reg.disable("media-studio")
    out = _validate_report(_report(recommended_skills=[]), "s1", MEDIA_BRIEF)
    assert out.suggested_skill == ""
    assert "media-studio" not in out.to_system_prompt_section()


def test_scout_pick_left_alone(skill_reg):
    from core.scout.runner import _validate_report

    out = _validate_report(_report(recommended_skills=["python-lint"], skill_rationale="lint first"), "s1", MEDIA_BRIEF)
    assert out.recommended_skills == ["python-lint"]
    assert out.injected_skill_name == "python-lint"
    assert out.suggested_skill == ""
    assert out.skill_rationale == "lint first"
    assert "Possibly relevant skill" not in out.to_system_prompt_section()


def test_close_call_stays_silent(tmp_path, monkeypatch):
    """Two skills that match the brief equally well: no clear winner, no pointer."""
    from core.scout.runner import _validate_report
    from core.skills.registry import SkillRegistry

    monkeypatch.setattr("config.settings.skills_dir", str(tmp_path))
    _write_skill(tmp_path, "clip-maker", "Make video clips with music.", ["story", "video", "music"])
    _write_skill(tmp_path, "clip-editor", "Edit video clips with music.", ["story", "video", "music"])
    reg = SkillRegistry()
    reg.scan(tmp_path)
    monkeypatch.setattr("core.skills.registry._skill_registry", reg)

    out = _validate_report(_report(recommended_skills=[]), "s1", MEDIA_BRIEF)
    assert out.suggested_skill == ""


def test_stale_pointer_cleared_when_scout_picks(skill_reg):
    from core.scout.runner import _validate_report

    out = _validate_report(
        _report(recommended_skills=["python-lint"], suggested_skill="media-studio", suggested_skill_source="keyword"),
        "s1",
        MEDIA_BRIEF,
    )
    assert out.suggested_skill == ""
