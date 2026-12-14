"""Tests for the forced follow-up nudge (spec Feature 9).

The trigger heuristic is the risk surface: a false positive loops a finished
answer, a false negative just falls back to today's behavior. So the tests
concentrate on _announces_future_work's edges, plus the nudge composer.
"""

from __future__ import annotations

from core.agent import _announces_future_work, _build_followup_nudge
from db import models as db

# ---------------------------------------------------------------------------
# Trigger heuristic
# ---------------------------------------------------------------------------


def test_future_intent_tail_fires():
    assert _announces_future_work("The config looks wrong. Next, I'll update the settings file.")
    assert _announces_future_work("Found the bug. Let me fix the parser now.")
    assert _announces_future_work("I am going to run the tests.")
    assert _announces_future_work("Proceeding to implement the fix.")


def test_completed_answer_does_not_fire():
    assert not _announces_future_work("Done. The fix is in place and all 12 tests pass.")
    assert not _announces_future_work("The answer is 42.")


def test_early_intent_with_completed_tail_does_not_fire():
    text = (
        "I'll start by checking the config.\n\n"
        "...\n\n"
        "All checks completed. The value was 5 and the file is saved."
    )
    assert not _announces_future_work(text)


def test_trailing_question_suppresses():
    assert not _announces_future_work("I'll need the API key. Which environment should I use?")


def test_courtesy_closer_suppresses():
    assert not _announces_future_work("The report is ready. Let me know if you need anything else.")
    assert not _announces_future_work("Setup complete. Feel free to ask if you want changes — I'll be here.")


def test_empty_and_whitespace_do_not_fire():
    assert not _announces_future_work("")
    assert not _announces_future_work("   \n  ")


# ---------------------------------------------------------------------------
# Nudge composer
# ---------------------------------------------------------------------------


def test_nudge_quotes_the_announced_intent():
    sid = db.create_session(title="T")
    nudge = _build_followup_nudge(sid, "Checks done. Next, I'll write the migration.", 1, 1)
    assert nudge.startswith("[forced follow-up 1/1]")
    assert "write the migration" in nudge


def test_nudge_prefers_active_goal(monkeypatch):
    sid = db.create_session(title="T")
    monkeypatch.setattr(
        "db.models.get_active_goal",
        lambda _sid: {"status": "active", "objective": "ship the release notes"},
    )
    nudge = _build_followup_nudge(sid, "Now I'll get started.", 1, 2)
    assert "ship the release notes" in nudge
    assert "[forced follow-up 1/2]" in nudge


# ---------------------------------------------------------------------------
# Outcome ledger
# ---------------------------------------------------------------------------


def test_outcome_ledger_accumulates():
    from core.agent import _record_followup_outcome
    from sessions.state import AgentSession

    sid = db.create_session(title="T")
    session = AgentSession(session_id=sid)

    _record_followup_outcome(session, sid, acted=True)
    _record_followup_outcome(session, sid, acted=True)
    _record_followup_outcome(session, sid, acted=False)

    row = db.get_signal("forced_followup", "global")
    assert row is not None
    assert row["successes"] == 2
    assert row["failures"] == 1
    # The outcome event reached the session stream.
    outcomes = [e for e in session.events if e.get("type") == "turn.forced_followup_outcome"]
    assert [e["outcome"] for e in outcomes] == ["acted", "acted", "re_idled"]


# ---------------------------------------------------------------------------
# A closer that hands the next pick to the user (3.5.2, P7)
# ---------------------------------------------------------------------------


def test_closers_that_hand_the_pick_back_suppress():
    # The field closer: an offer to change any part, then "I'll" — read as a
    # promise of more work before the regex knew these forms.
    assert not _announces_future_work("The video is rendered. Just tell me which part to change and I'll redo it.")
    assert not _announces_future_work("Draft is saved. Tell me what to adjust and I'll update it.")
    assert not _announces_future_work("All files are in place. If anything needs a tweak, I'll fix it.")
    assert not _announces_future_work("Report written. If something should change, I will rework it.")
    # Unchanged: a bare promise still fires.
    assert _announces_future_work("The draft is half done. Next, I'll write the second section.")


# ---------------------------------------------------------------------------
# No forced follow-up once goal_complete has closed the goal (3.5.2, P7)
# ---------------------------------------------------------------------------


def _turn_scripts(goal_call_name: str, goal_args: str):
    from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall

    usage = StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5))
    return [
        [
            StreamEvent(
                type=StreamEventType.TOOL_CALL,
                tool_calls=[ToolCall(id="g1", name=goal_call_name, arguments=goal_args)],
            ),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="tool_calls"),
        ],
        [
            StreamEvent(type=StreamEventType.TOKEN, content="Goal closed. Next, I'll tidy the notes."),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
        ],
        [
            StreamEvent(type=StreamEventType.TOKEN, content="Nothing more to do."),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
        ],
    ]


def _install(monkeypatch, scripts, goal_reply: str):
    from config import settings
    from core.tools.registry import ToolRegistry
    from tests.conftest import FakeLLMClient

    monkeypatch.setattr(settings, "forced_followup_enabled", True, raising=False)
    monkeypatch.setattr(settings, "forced_followup_max_per_turn", 1, raising=False)
    reg = ToolRegistry()
    reg.register(
        name="goal_complete",
        func=lambda summary="", _context=None: goal_reply,
        description="Close the goal.",
        parameters={"type": "object", "properties": {"summary": {"type": "string"}}},
    )
    fake = FakeLLMClient(stream_events=scripts)
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)
    return fake


async def _run(monkeypatch, name, args, goal_reply):
    from core.agent import run_agent
    from sessions.state import AgentSession

    fake = _install(monkeypatch, _turn_scripts(name, args), goal_reply)
    sid = db.create_session(title="goal")
    root = db.add_message(sid, "user", "Finish the goal.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    await run_agent(sid, "Finish the goal.", session, pre_saved=True)
    nudges = [m for m in db.get_messages(sid) if "[forced follow-up" in (m.get("content") or "")]
    return fake, session, nudges


async def test_no_forced_followup_after_goal_complete(monkeypatch):
    fake, session, nudges = await _run(monkeypatch, "goal_complete", '{"summary": "done"}', "Goal #3 completed.")
    assert nudges == []
    assert len(fake.calls) == 2
    assert not any(e.get("type") == "turn.forced_followup" for e in session.events)


async def test_no_forced_followup_after_goal_complete_through_use_tool(monkeypatch):
    args = '{"name": "goal_complete", "arguments": {"summary": "done"}}'
    fake, _session, nudges = await _run(monkeypatch, "use_tool", args, "Goal #4 completed.")
    assert nudges == []
    assert len(fake.calls) == 2


async def test_a_refused_goal_complete_keeps_the_follow_up(monkeypatch):
    reply = "Error: goal_complete refused — 1 gate(s) failing: tests (exit 1)."
    fake, _session, nudges = await _run(monkeypatch, "goal_complete", '{"summary": "done"}', reply)
    assert len(nudges) == 1
    assert len(fake.calls) == 3


# ---------------------------------------------------------------------------
# No forced follow-up after a turn whose only action was set_reminder
# (PernixTab 2026-12-13: the nudge after a voice timer was spoken aloud)
# ---------------------------------------------------------------------------


def test_only_set_reminders_is_narrow():
    from core.agent import _only_set_reminders

    assert _only_set_reminders([("set_reminder", True)])
    assert _only_set_reminders([("list_reminders", True), ("set_reminder", True)])
    # Nothing ran, the reminder failed, or other work happened: no exemption.
    assert not _only_set_reminders([])
    assert not _only_set_reminders([("set_reminder", False)])
    assert not _only_set_reminders([("list_reminders", True)])
    assert not _only_set_reminders([("set_reminder", True), ("bash", True)])
    assert not _only_set_reminders([("set_reminder", True), ("cancel_reminder", True)])


def test_only_the_alert_promise_is_exempt():
    from core.agent import _promises_only_the_alert as alert_only

    assert alert_only("Your 8 minute timer is set. I'll let you know when it's done.")
    assert alert_only("Done. It will ring at 7:30, and I'll remind you then.")
    assert alert_only("Reminder set for 9.")
    # Any other promise keeps the follow-up.
    assert not alert_only("Timer set. Next, I'll look up the recipe for you.")
    assert not alert_only("Reminder set. I'll check the deploy when it fires.")
    assert not alert_only("Timer set. I'll let you know when it's done, and I'll find a recipe meanwhile.")


def _reminder_scripts(calls, reply="Your 8 minute timer is set. I'll let you know when it's done."):
    from core.llm.types import StreamEvent, StreamEventType, TokenUsage, ToolCall

    usage = StreamEvent(type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5))
    return [
        [
            StreamEvent(
                type=StreamEventType.TOOL_CALL,
                tool_calls=[ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(calls)],
            ),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="tool_calls"),
        ],
        [
            StreamEvent(type=StreamEventType.TOKEN, content=reply),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
        ],
        [
            StreamEvent(type=StreamEventType.TOKEN, content="The task is complete."),
            usage,
            StreamEvent(type=StreamEventType.DONE, finish_reason="stop"),
        ],
    ]


async def _run_reminder_turn(
    monkeypatch, calls, reminder_reply="Timer set (id r123456).", file_reply="ok", reply=None, goal=None
):
    from config import settings
    from core.agent import run_agent
    from core.tools.registry import ToolRegistry
    from sessions.state import AgentSession
    from tests.conftest import FakeLLMClient

    monkeypatch.setattr(settings, "forced_followup_enabled", True, raising=False)
    monkeypatch.setattr(settings, "forced_followup_max_per_turn", 1, raising=False)
    reg = ToolRegistry()
    reg.register(
        name="set_reminder",
        func=lambda text="", in_seconds=None, at="", kind="", _context=None: reminder_reply,
        description="Set a timer.",
        parameters={"type": "object", "properties": {"text": {"type": "string"}, "in_seconds": {"type": "number"}}},
    )
    reg.register(
        name="list_reminders",
        func=lambda _context=None: "No reminders are waiting.",
        description="List timers.",
        parameters={"type": "object", "properties": {}},
    )
    reg.register(
        name="file_write",
        func=lambda path="", content="", _context=None: file_reply,
        description="Write a file.",
        parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
    )
    scripts = _reminder_scripts(calls) if reply is None else _reminder_scripts(calls, reply)
    fake = FakeLLMClient(stream_events=scripts)
    if goal is not None:
        monkeypatch.setattr("db.models.get_active_goal", lambda _sid: goal)
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)

    sid = db.create_session(title="timer")
    root = db.add_message(sid, "user", "Set a timer for 8 minutes.")
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = root
    await run_agent(sid, "Set a timer for 8 minutes.", session, pre_saved=True)
    nudges = [m for m in db.get_messages(sid) if "[forced follow-up" in (m.get("content") or "")]
    return fake, nudges


_SET = ("set_reminder", '{"text": "Your 8 minute timer is done", "in_seconds": 480}')


async def test_no_forced_followup_after_a_set_reminder_only_turn(monkeypatch):
    fake, nudges = await _run_reminder_turn(monkeypatch, [_SET])
    assert nudges == []
    assert len(fake.calls) == 2


async def test_no_forced_followup_when_set_reminder_comes_with_list_reminders(monkeypatch):
    fake, nudges = await _run_reminder_turn(monkeypatch, [("list_reminders", "{}"), _SET])
    assert nudges == []
    assert len(fake.calls) == 2


async def test_a_failed_set_reminder_keeps_the_follow_up(monkeypatch):
    fake, nudges = await _run_reminder_turn(monkeypatch, [_SET], reminder_reply="Error: in_seconds must be a number")
    assert len(nudges) == 1
    assert len(fake.calls) == 3


async def test_other_work_beside_set_reminder_keeps_the_follow_up(monkeypatch):
    calls = [_SET, ("file_write", '{"path": "notes.txt", "content": "x"}')]
    fake, nudges = await _run_reminder_turn(monkeypatch, calls)
    assert len(nudges) == 1
    assert len(fake.calls) == 3


async def test_a_promise_of_other_work_after_set_reminder_keeps_the_follow_up(monkeypatch):
    reply = "Timer set for 8 minutes. Next, I'll look up the recipe for you."
    fake, nudges = await _run_reminder_turn(monkeypatch, [_SET], reply=reply)
    assert len(nudges) == 1
    assert len(fake.calls) == 3


async def test_a_promise_to_act_when_the_reminder_fires_keeps_the_follow_up(monkeypatch):
    # A reminder only notifies; no model runs when it fires.
    reply = "Reminder set. I'll check the deploy when it fires."
    fake, nudges = await _run_reminder_turn(monkeypatch, [_SET], reply=reply)
    assert len(nudges) == 1
    assert len(fake.calls) == 3


async def test_an_active_goal_keeps_the_follow_up_after_set_reminder(monkeypatch):
    goal = {"status": "active", "objective": "cook dinner end to end"}
    fake, nudges = await _run_reminder_turn(monkeypatch, [_SET], goal=goal)
    assert len(nudges) == 1
    assert len(fake.calls) == 3


async def test_a_refused_call_beside_set_reminder_keeps_the_follow_up(monkeypatch):
    # The gate refuses an unknown tool before it runs; the model still meant
    # other work, so the turn is not reminder-only.
    calls = [_SET, ("no_such_tool_xyz", '{"q": "recipe"}')]
    fake, nudges = await _run_reminder_turn(monkeypatch, calls)
    assert len(nudges) == 1
    assert len(fake.calls) == 3
