"""Tests for inter-session queueing via LLM semaphore.

Validates that:
1. Semaphore default timeout is long enough for queued sessions
2. A second session waits (not fails) when the first holds the semaphore
3. session.waiting_llm event is emitted when blocked
4. LLMClient.has_capacity() correctly reflects semaphore state
5. Scout emits a waiting step when blocked on LLM capacity
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.llm.semaphore import LLMConcurrencyError, SessionAwareLLMScheduler
from core.llm.types import ChatResponse, StreamEvent, StreamEventType, TokenUsage
from sessions import state_v2 as sv2
from sessions.state import AgentSession, PendingMessage

# ---------------------------------------------------------------------------
# Semaphore timeout tests
# ---------------------------------------------------------------------------


class TestSemaphoreTimeout:
    """Verify the timeout is long enough for inter-session queuing."""

    @pytest.mark.asyncio
    async def test_queued_session_waits_and_succeeds(self):
        """A second acquire should wait until the first releases, not fail."""
        sem = SessionAwareLLMScheduler(max_concurrent=1)

        await sem.acquire()
        assert sem.available == 0

        # Second acquire waits, then succeeds after release
        async def delayed_release():
            await asyncio.sleep(0.05)
            sem.release()

        release_task = asyncio.create_task(delayed_release())
        await sem.acquire(timeout=5.0)  # should succeed after ~50ms
        assert sem.available == 0  # we hold it now

        sem.release()
        await release_task

    @pytest.mark.asyncio
    async def test_fifo_ordering(self):
        """Waiters should be served in FIFO order."""
        sem = SessionAwareLLMScheduler(max_concurrent=1)
        order = []

        await sem.acquire()

        async def waiter(name):
            await sem.acquire(timeout=5.0)
            order.append(name)
            sem.release()

        # Start two waiters — should be served in order
        t1 = asyncio.create_task(waiter("first"))
        await asyncio.sleep(0.01)  # ensure t1 queues before t2
        t2 = asyncio.create_task(waiter("second"))
        await asyncio.sleep(0.01)

        assert sem.waiting == 2

        sem.release()  # release initial hold
        await asyncio.gather(t1, t2)
        assert order == ["first", "second"]


# ---------------------------------------------------------------------------
# LLMClient.has_capacity() tests
# ---------------------------------------------------------------------------


class TestHasCapacity:
    """Test the capacity check helper used for waiting event emission."""

    @pytest.mark.asyncio
    async def test_has_capacity_true_when_available(self):
        from core.llm.client import LLMClient
        from core.llm.router import ProviderRouter

        with patch.object(ProviderRouter, "__init__", lambda self: None):
            client = LLMClient()

        client.router = MagicMock()
        sem = SessionAwareLLMScheduler(max_concurrent=2)
        client.router.get_provider.return_value = "ollama"
        client.router.get_semaphore.return_value = sem

        assert client.has_capacity("test-model") is True

    @pytest.mark.asyncio
    async def test_has_capacity_false_when_full(self):
        from core.llm.client import LLMClient
        from core.llm.router import ProviderRouter

        with patch.object(ProviderRouter, "__init__", lambda self: None):
            client = LLMClient()

        client.router = MagicMock()
        sem = SessionAwareLLMScheduler(max_concurrent=1)
        await sem.acquire()
        client.router.get_provider.return_value = "ollama"
        client.router.get_semaphore.return_value = sem

        assert client.has_capacity("test-model") is False
        sem.release()


# ---------------------------------------------------------------------------
# Agent waiting_llm event emission
# ---------------------------------------------------------------------------


class TestAgentWaitingEvent:
    """Test that session.waiting_llm is emitted when LLM capacity is full."""

    def _make_fake_client(self, has_capacity_val):
        from tests.conftest import FakeLLMClient

        fake = FakeLLMClient()
        fake.has_capacity = MagicMock(return_value=has_capacity_val)
        # Agent calls client.router.registry.resolve_model_id
        fake.router = MagicMock()
        fake.router.registry.resolve_model_id.side_effect = lambda m: m
        fake.resolve_provider = MagicMock(return_value="fake")
        return fake

    @pytest.mark.asyncio
    async def test_waiting_event_emitted_when_no_capacity(self, session_factory, mock_scout):
        """When has_capacity returns False, session.waiting_llm event is emitted."""
        from core.agent import run_agent

        sid = session_factory(title="waiting test")
        session = AgentSession(session_id=sid)
        sv2.transition(session, sv2.SessionStateV2.SCOUTING, "prompt-arrived")
        sv2.transition(session, sv2.SessionStateV2.PROCESSING, "scout-done")
        session.last_scout_report = mock_scout

        events = []
        original_emit = session.emit_event

        def capture_emit(event):
            events.append(event)
            original_emit(event)

        session.emit_event = capture_emit
        fake_client = self._make_fake_client(has_capacity_val=False)

        with patch("core.agent.get_llm_client", return_value=fake_client), patch("core.agent.get_registry") as mock_reg:
            mock_reg.return_value.enabled_tools.return_value = []
            mock_reg.return_value.get_schemas.return_value = []
            await run_agent(sid, "test message", session)

        waiting_events = [e for e in events if e.get("type") == "session.waiting_llm"]
        assert len(waiting_events) >= 1, "Expected session.waiting_llm event when no capacity"

    @pytest.mark.asyncio
    async def test_no_waiting_event_when_capacity_available(self, session_factory, mock_scout):
        """When has_capacity returns True, no waiting event is emitted."""
        from core.agent import run_agent

        sid = session_factory(title="no-wait test")
        session = AgentSession(session_id=sid)
        sv2.transition(session, sv2.SessionStateV2.SCOUTING, "prompt-arrived")
        sv2.transition(session, sv2.SessionStateV2.PROCESSING, "scout-done")
        session.last_scout_report = mock_scout

        events = []
        original_emit = session.emit_event

        def capture_emit(event):
            events.append(event)
            original_emit(event)

        session.emit_event = capture_emit
        fake_client = self._make_fake_client(has_capacity_val=True)

        with patch("core.agent.get_llm_client", return_value=fake_client), patch("core.agent.get_registry") as mock_reg:
            mock_reg.return_value.enabled_tools.return_value = []
            mock_reg.return_value.get_schemas.return_value = []
            await run_agent(sid, "test message", session)

        waiting_events = [e for e in events if e.get("type") == "session.waiting_llm"]
        assert len(waiting_events) == 0, "No waiting event expected when capacity is available"


# ---------------------------------------------------------------------------
# Scout waiting step
# ---------------------------------------------------------------------------


class TestScoutWaiting:
    """Test that scout emits a waiting step when LLM capacity is full."""

    @pytest.mark.asyncio
    async def test_scout_emits_waiting_step(self):
        """Scout should emit step='waiting' when no LLM capacity."""
        from core.scout.report import SessionBrief
        from core.scout.runner import _run_scout_llm

        steps = []

        def capture_emit(event):
            if event.get("type") == "scout.step":
                steps.append(event)

        brief = SessionBrief(session_id="test", is_fresh=True)

        from tests.conftest import FakeLLMClient

        fake = FakeLLMClient()
        fake.has_capacity = MagicMock(return_value=False)

        with (
            patch("core.llm.client.get_llm_client", return_value=fake),
            patch("core.scout.runner.settings") as mock_settings,
        ):
            mock_settings.background_model = ""
            mock_settings.background_model = ""
            mock_settings.llm_model = "test-model"
            mock_settings.workspace_dir = "/tmp/nonexistent"

            await _run_scout_llm("test query", brief, emit=capture_emit)

        waiting_steps = [s for s in steps if s.get("step") == "waiting"]
        assert len(waiting_steps) == 1, f"Expected 1 waiting step, got {len(waiting_steps)}"

    @pytest.mark.asyncio
    async def test_scout_no_waiting_step_when_capacity(self):
        """Scout should NOT emit waiting step when capacity is available."""
        from core.scout.report import SessionBrief
        from core.scout.runner import _run_scout_llm

        steps = []

        def capture_emit(event):
            if event.get("type") == "scout.step":
                steps.append(event)

        brief = SessionBrief(session_id="test", is_fresh=True)

        from tests.conftest import FakeLLMClient

        fake = FakeLLMClient()
        fake.has_capacity = MagicMock(return_value=True)

        with (
            patch("core.llm.client.get_llm_client", return_value=fake),
            patch("core.scout.runner.settings") as mock_settings,
        ):
            mock_settings.background_model = ""
            mock_settings.background_model = ""
            mock_settings.llm_model = "test-model"
            mock_settings.workspace_dir = "/tmp/nonexistent"

            await _run_scout_llm("test query", brief, emit=capture_emit)

        waiting_steps = [s for s in steps if s.get("step") == "waiting"]
        assert len(waiting_steps) == 0, f"No waiting step expected, got {waiting_steps}"


# ---------------------------------------------------------------------------
# End-to-end: two sessions competing for one LLM slot
# ---------------------------------------------------------------------------


class TestConcurrentSessions:
    """Integration test: two sessions sharing a single LLM slot."""

    @pytest.mark.asyncio
    async def test_second_session_completes_after_first(self):
        """Session B should wait for session A's LLM call, then succeed."""
        sem = SessionAwareLLMScheduler(max_concurrent=1)

        results = []
        gate = asyncio.Event()

        async def session_a():
            await sem.acquire()
            try:
                gate.set()  # signal that A holds the slot
                await asyncio.sleep(0.1)  # simulate LLM work
                results.append("A")
            finally:
                sem.release()

        async def session_b():
            await gate.wait()  # wait until A holds the slot
            await sem.acquire(timeout=5.0)  # should wait ~100ms, not fail
            try:
                results.append("B")
            finally:
                sem.release()

        await asyncio.gather(
            asyncio.create_task(session_a()),
            asyncio.create_task(session_b()),
        )

        assert results == ["A", "B"], f"Expected A then B, got {results}"
        assert sem.available == 1


# ---------------------------------------------------------------------------
# Rapid-fire combining — must never silently drop a follow-up
# ---------------------------------------------------------------------------


class TestRapidFireCombining:
    """A follow-up sent within RAPID_FIRE_WINDOW_SECONDS of the previous
    message is folded into that message's DB row instead of opening a new
    turn. That is only safe while something will still read the row."""

    @staticmethod
    def _busy_session(manager, sid: str) -> AgentSession:
        """A session parked mid-turn in PROCESSING, as prompt() would see it."""
        session = manager.get_or_create(sid)
        session._state_v2 = sv2.SessionStateV2.PROCESSING
        return session

    @pytest.mark.asyncio
    async def test_combines_into_a_queued_message(self):
        """A queued entry has not been consumed yet — combining stays safe."""
        from db import models as db
        from sessions.manager import SessionManager

        manager = SessionManager()
        sid = db.create_session(title="t")
        session = self._busy_session(manager, sid)

        queued_id = db.add_message(sid, "user", "first")
        session.last_user_msg_id = queued_id
        session.last_user_msg_at = asyncio.get_running_loop().time()
        session.pending_messages.append(PendingMessage("first", "", True, 0.0, queued_id))
        # Not the running turn's message.
        session.current_turn_user_msg_id = None

        with patch("time.monotonic", return_value=session.last_user_msg_at):
            await manager.prompt(sid, "second")

        assert len(session.pending_messages) == 1, "must not open a second turn"
        row = db.get_message(queued_id)
        assert "first" in row["content"] and "second" in row["content"]
        # The in-memory queue entry is updated to match the DB row.
        assert "second" in session.pending_messages[0].message

    @pytest.mark.asyncio
    async def test_combines_into_a_running_turn_still_in_its_tool_loop(self):
        """No final answer yet — compile_context will re-read the row."""
        import time as _time

        from db import models as db
        from sessions.manager import SessionManager

        manager = SessionManager()
        sid = db.create_session(title="t")
        session = self._busy_session(manager, sid)

        running_id = db.add_message(sid, "user", "first")
        # Mid-loop: an assistant row exists but it carries tool_calls, so the
        # loop has not produced its text answer yet.
        db.add_message(
            sid,
            "assistant",
            "thinking",
            tool_calls='[{"id": "1", "name": "bash", "arguments": "{}"}]',
            metadata=f'{{"parent_user_msg_id": {running_id}}}',
        )
        session.last_user_msg_id = running_id
        session.current_turn_user_msg_id = running_id
        session.last_user_msg_at = _time.monotonic()

        await manager.prompt(sid, "second")

        assert not session.pending_messages, "should combine, not queue"
        row = db.get_message(running_id)
        assert "first" in row["content"] and "second" in row["content"]

    @pytest.mark.asyncio
    async def test_requeues_when_the_running_turn_already_answered(self):
        """Regression: the follow-up used to be written into a row nothing
        would re-read, and vanished — get_orphaned_user_messages could not
        recover it because the row had an assistant message after it."""
        import time as _time

        from db import models as db
        from sessions.manager import SessionManager

        manager = SessionManager()
        sid = db.create_session(title="t")
        session = self._busy_session(manager, sid)

        running_id = db.add_message(sid, "user", "first")
        # Final text answer for this turn: content, no tool_calls.
        db.add_message(
            sid,
            "assistant",
            "here is your answer",
            metadata=f'{{"parent_user_msg_id": {running_id}}}',
        )
        session.last_user_msg_id = running_id
        session.current_turn_user_msg_id = running_id
        session.last_user_msg_at = _time.monotonic()

        events: list = []
        session.emit_event = events.append

        await manager.prompt(sid, "second")

        # The answered row is left alone...
        assert db.get_message(running_id)["content"] == "first"
        # ...and the follow-up became its own queued turn with its own row.
        assert len(session.pending_messages) == 1
        queued = session.pending_messages[0]
        assert queued.message == "second"
        assert db.get_message(queued.msg_id)["content"] == "second"
        # The skip is surfaced rather than being silent.
        assert any(e.get("type") == "session.message_combine_skipped" for e in events)

    @pytest.mark.asyncio
    async def test_requeues_when_the_absorb_check_errors(self):
        """Errors resolve toward an extra turn, never a dropped message."""
        import time as _time

        from db import models as db
        from sessions.manager import SessionManager

        manager = SessionManager()
        sid = db.create_session(title="t")
        session = self._busy_session(manager, sid)

        running_id = db.add_message(sid, "user", "first")
        session.last_user_msg_id = running_id
        session.current_turn_user_msg_id = running_id
        session.last_user_msg_at = _time.monotonic()

        with patch("db.models.turn_has_final_answer", side_effect=RuntimeError("db down")):
            await manager.prompt(sid, "second")

        assert db.get_message(running_id)["content"] == "first"
        assert len(session.pending_messages) == 1
        assert session.pending_messages[0].message == "second"

    @pytest.mark.asyncio
    async def test_combine_event_flags_a_stale_scout(self):
        """Folding into the running turn leaves scout's plan out of date;
        the UI needs to be able to say so."""
        import time as _time

        from db import models as db
        from sessions.manager import SessionManager

        manager = SessionManager()
        sid = db.create_session(title="t")
        session = self._busy_session(manager, sid)

        running_id = db.add_message(sid, "user", "first")
        session.last_user_msg_id = running_id
        session.current_turn_user_msg_id = running_id
        session.last_user_msg_at = _time.monotonic()

        events: list = []
        session.emit_event = events.append

        await manager.prompt(sid, "second")

        combined = [e for e in events if e.get("type") == "session.message_combined"]
        assert combined and combined[0]["scout_stale"] is True
