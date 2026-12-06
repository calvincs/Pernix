"""A job started with job_start that ends gets one notice at the next round.

Agents blocked in bash for multi-minute media jobs because nothing told them
when a background job ended. The jobs tool's take_finished_unnotified
refreshes the session's running jobs and returns the finished ones not yet
reported (marking them); the agent loop turns those into ONE kept system row
per round.
"""

from core import agent as agent_mod
from core.agent import _finished_job_notice, _format_job_notice, run_agent
from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall
from core.tools.builtin import jobs_tool
from sessions.state import AgentSession


def _job(tmp_path, jid="j1", name="render", state="done", code=0, lines=8):
    log = tmp_path / f"{jid}.log"
    log.write_text("".join(f"line {i}\n" for i in range(1, lines + 1)))
    return {
        "id": jid,
        "name": name,
        "command": "make render",
        "state": state,
        "exit_code": code,
        "created_at": "2026-12-05T10:00:00+00:00",
        "finished_at": "2026-12-05T10:03:05+00:00",
        "log_path": str(log),
    }


def test_notice_names_the_job_its_exit_time_and_last_lines(tmp_path):
    text = _format_job_notice(_job(tmp_path))
    assert text.startswith("[job j1 render finished: exit 0 after 3m05s; last lines: ")
    assert "line 4 | line 5 | line 6 | line 7 | line 8" in text
    assert "line 3" not in text
    assert text.endswith("; job_tail for more]")


def test_notice_for_a_killed_or_lost_job(tmp_path):
    assert "finished: killed, exit 137 after" in _format_job_notice(_job(tmp_path, state="killed", code=137))
    lost = _job(tmp_path, state="lost", code=None)
    lost["finished_at"] = None
    assert "finished: lost after ?" in _format_job_notice(lost)


def test_notice_survives_a_missing_log(tmp_path):
    job = _job(tmp_path)
    job["log_path"] = str(tmp_path / "gone.log")
    assert "last lines: (no output)" in _format_job_notice(job)


def test_no_helper_means_no_notice(monkeypatch):
    monkeypatch.delattr(jobs_tool, "take_finished_unnotified", raising=False)
    assert _finished_job_notice("s1") is None


def test_helper_error_means_no_notice(monkeypatch):
    def _boom(_sid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(jobs_tool, "take_finished_unnotified", _boom, raising=False)
    assert _finished_job_notice("s1") is None


def test_jobs_disabled_means_no_check(monkeypatch):
    from config import settings

    called = []
    monkeypatch.setattr(settings, "jobs_enabled", False, raising=False)
    monkeypatch.setattr(jobs_tool, "take_finished_unnotified", lambda sid: called.append(sid) or [], raising=False)
    assert _finished_job_notice("s1") is None
    assert called == []


def test_several_jobs_share_one_notice(tmp_path, monkeypatch):
    jobs = [_job(tmp_path, "j1", "render"), _job(tmp_path, "j2", "encode", state="failed", code=2)]
    monkeypatch.setattr(jobs_tool, "take_finished_unnotified", lambda sid: jobs, raising=False)
    text = _finished_job_notice("s1")
    assert text.count("job_tail for more]") == 2
    assert "[job j2 encode finished: exit 2 after" in text


# ---------------------------------------------------------------------------
# In the loop: one kept system row, at the round after the job ended
# ---------------------------------------------------------------------------


def _scripts():
    usage = StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5))
    tool = [
        StreamEvent(
            type=StreamEventType.TOOL_CALL,
            tool_calls=[ToolCall(id="t1", name="noop", arguments="{}")],
        ),
        usage,
        StreamEvent(type=StreamEventType.DONE, finish_reason="tool_calls"),
    ]
    answer = [
        StreamEvent(type=StreamEventType.TOKEN, content="Render checked."),
        usage,
        StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
    ]
    return [tool, answer]


async def test_the_loop_adds_one_kept_row_when_a_job_ends(tmp_path, monkeypatch):
    from core.tools.registry import ToolRegistry
    from db import models as db
    from tests.conftest import FakeLLMClient

    reg = ToolRegistry()
    reg.register(
        name="noop",
        func=lambda _context=None: "ok",
        description="Does nothing.",
        parameters={"type": "object", "properties": {}},
    )
    fake = FakeLLMClient(stream_events=_scripts())
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)

    job = _job(tmp_path)
    checks = []

    def _take(sid):
        checks.append(sid)
        # The job ends between round 1 and round 2; reported once.
        return [job] if len(checks) == 2 else []

    monkeypatch.setattr(jobs_tool, "take_finished_unnotified", _take, raising=False)

    sid = db.create_session(title="jobs")
    root = db.add_message(sid, "user", "Render it.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    await run_agent(sid, "Render it.", session, pre_saved=True)

    assert checks == [sid, sid], "one check per round"
    rows = [m for m in db.get_messages(sid) if "job_tail for more]" in (m.get("content") or "")]
    assert len(rows) == 1
    assert rows[0]["role"] == "system"
    assert not rows[0].get("metadata"), "the notice is a kept row, not an ephemeral hint"
    assert rows[0]["content"].startswith("[job j1 render finished: exit 0 after 3m05s")
    # The second round's request carried it; the first did not.
    assert not any("job_tail for more]" in str(m.get("content")) for m in fake.calls[0]["messages"])
    assert any("job_tail for more]" in str(m.get("content")) for m in fake.calls[1]["messages"])


def test_agent_module_does_not_import_the_helper_at_load():
    """The jobs tool ships in another unit; the agent must load without it."""
    assert not hasattr(agent_mod, "take_finished_unnotified")
