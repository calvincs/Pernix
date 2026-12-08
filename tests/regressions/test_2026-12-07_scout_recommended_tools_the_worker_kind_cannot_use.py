"""Regression — 2026-12-07, the scout recommended tools the worker kind cannot use.

The session brief told the scout about the worker kind's tool allowlist,
but _validate_report never enforced it: recommended_tools was
valid_tools | CORE_MINIMUM, extra_tools was unfiltered, and the keyword
skill pointer ran for every session. The fallback report added the web
tools and recently used tools the same way. An explore worker's briefing
then recommended bash and the web tools, which its schema does not offer.

Both reports are now clamped to the live allowlist, and a worker (or any
session with an allowlist) never gets the keyword skill pointer.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.extensions.orchestration.kinds import _BUILTIN_KINDS
from core.scout import runner
from core.scout.report import ScoutReport, SessionBrief

EXPLORE = sorted(_BUILTIN_KINDS["explore"].tool_allowlist)
WEB = {"search_web", "http_get", "browse_web"}


@pytest.fixture
def live_session(monkeypatch):
    sessions: dict = {}

    class _Mgr:
        def get(self, sid):
            return sessions.get(sid)

    monkeypatch.setattr("sessions.manager.get_manager", lambda: _Mgr())
    monkeypatch.setattr(runner, "_keyword_skill_pointer", lambda reg, msg: ("some-skill", 3.0))
    return sessions


def _report():
    return ScoutReport(
        recommended_tools=["bash", "grep", "file_read", "search_web"],
        extra_tools=["bash", "http_get"],
        tool_rationale="picked for the task",
        approach_guidance="survey the code",
    )


def test_worker_report_is_clamped_to_the_kind(live_session):
    live_session["w1"] = SimpleNamespace(tool_allowlist=set(EXPLORE), session_type="worker")
    out = runner._validate_report(_report(), "w1", "map where the config loader lives")
    assert set(out.recommended_tools) <= set(EXPLORE)
    assert "grep" in out.recommended_tools and "file_read" in out.recommended_tools
    assert "bash" not in out.recommended_tools
    assert not (set(out.extra_tools) - set(EXPLORE))
    assert out.suggested_skill == "" and "[source=keyword]" not in (out.skill_rationale or "")
    assert "limited to this worker kind's tools" in out.tool_rationale


def test_worker_fallback_report_has_no_web_tools(live_session):
    brief = SessionBrief(
        session_id="w1",
        session_type="worker",
        tool_allowlist=list(EXPLORE),
        tools_used_recently=["bash"],
    )
    out = runner._build_fallback_report("map the loader", brief)
    assert not (set(out.recommended_tools) & WEB)
    assert set(out.recommended_tools) <= set(EXPLORE)


def test_normal_session_is_unchanged(live_session):
    live_session["n1"] = SimpleNamespace(tool_allowlist=set(), session_type="normal")
    out = runner._validate_report(_report(), "n1", "map where the config loader lives")
    assert "bash" in out.recommended_tools
    assert out.suggested_skill == "some-skill"
    assert "limited to" not in out.tool_rationale
