"""Pernix — Cron claim-before-deliver (adaptation plan 1c).

The run row (status='claimed', fire_time) and the advanced last_fired_at hit
disk BEFORE the prompt is dispatched; a crash anywhere after surfaces as an
'uncertain' run at next startup — reported, never replayed. Missed ticks
across downtime coalesce into at most one catch-up run per job.
"""

import asyncio
from datetime import datetime, timezone

import core.extensions.scheduling as sched
from db import models as db
from sessions import state_v2 as sv2

# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------


def test_add_cron_run_claim_roundtrip():
    run_id = db.add_cron_run("job-a", "sess-1", status="claimed", fire_time="2026-08-05T03:00:00+00:00")
    row = [r for r in db.list_cron_runs("job-a") if r["id"] == run_id][0]
    assert row["status"] == "claimed"
    assert row["fire_time"] == "2026-08-05T03:00:00+00:00"
    assert not row["completed_at"]


def test_update_cron_run_nonterminal_keeps_completed_at_empty():
    run_id = db.add_cron_run("job-b", None, status="claimed")
    db.update_cron_run(run_id, "running")
    row = [r for r in db.list_cron_runs("job-b") if r["id"] == run_id][0]
    assert row["status"] == "running"
    assert not row["completed_at"]

    db.update_cron_run(run_id, "completed")
    row = [r for r in db.list_cron_runs("job-b") if r["id"] == run_id][0]
    assert row["status"] == "completed"
    assert row["completed_at"]


def test_reconcile_marks_claimed_and_running_uncertain():
    claimed = db.add_cron_run("job-c", None, status="claimed", fire_time="x")
    running = db.add_cron_run("job-c", None, status="running")
    done = db.add_cron_run("job-c", None)
    db.update_cron_run(done, "completed")

    affected = db.reconcile_uncertain_cron_runs()
    assert {r["id"] for r in affected} == {claimed, running}

    rows = {r["id"]: r for r in db.list_cron_runs("job-c")}
    assert rows[claimed]["status"] == "uncertain"
    assert rows[running]["status"] == "uncertain"
    assert "not replayed" in rows[claimed]["error"]
    assert rows[done]["status"] == "completed"

    # Idempotent: second sweep finds nothing.
    assert db.reconcile_uncertain_cron_runs() == []


def test_reconcile_cron_runs_notifies():
    db.add_cron_run("job-d", None, status="running")
    count = sched.reconcile_cron_runs()
    assert count == 1
    notes = db.get_notifications()
    assert any("uncertain" in n["title"] for n in notes)


# ---------------------------------------------------------------------------
# Missed-fire computation
# ---------------------------------------------------------------------------


def _utc_trigger(expr: str):
    from apscheduler.triggers.cron import CronTrigger

    return CronTrigger.from_crontab(expr, timezone="UTC")


def test_count_missed_fires():
    now = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    # Daily at 03:00, last fired 3 days ago at noon -> 3 missed (8/3, 8/4, 8/5).
    assert sched._count_missed_fires(_utc_trigger("0 3 * * *"), "2026-08-02T12:00:00+00:00", now) == 3
    # Last fired after the most recent tick -> nothing missed.
    assert sched._count_missed_fires(_utc_trigger("0 3 * * *"), "2026-08-05T04:00:00+00:00", now) == 0
    # Garbage date -> 0, never raises.
    assert sched._count_missed_fires(_utc_trigger("0 3 * * *"), "not-a-date", now) == 0
    # Cap prevents unbounded spins on every-minute jobs with stale baselines.
    assert sched._count_missed_fires(_utc_trigger("* * * * *"), "2020-01-01T00:00:00+00:00", now, cap=50) == 50


def test_count_missed_fires_uses_live_trigger_grid():
    """Regression for the 2026-08-31 phantom catch-up: the counter must run
    on the SAME grid as the live trigger. A `0 */6 * * *` job on
    America/Chicago fired its 12:00-local slot (17:00 UTC); a restart at
    18:30 UTC must count ZERO missed fires — the old UTC-rebuilt grid saw a
    nonexistent 18:00 UTC slot and dispatched a spurious coalesced run."""
    from apscheduler.triggers.cron import CronTrigger

    live = CronTrigger.from_crontab("0 */6 * * *", timezone="America/Chicago")
    now = datetime(2026, 8, 31, 18, 30, tzinfo=timezone.utc)
    assert sched._count_missed_fires(live, "2026-08-31T17:00:00.001746+00:00", now) == 0
    # And a restart that genuinely spans a local slot still counts it:
    # 18:00 local = 23:00 UTC.
    late = datetime(2026, 8, 31, 23, 30, tzinfo=timezone.utc)
    assert sched._count_missed_fires(live, "2026-08-31T17:00:00.001746+00:00", late) == 1


def test_count_missed_fires_broken_trigger_returns_zero():
    class BoomTrigger:
        def get_next_fire_time(self, prev, now):
            raise RuntimeError("boom")

    now = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
    assert sched._count_missed_fires(BoomTrigger(), "2026-08-02T12:00:00+00:00", now) == 0


# ---------------------------------------------------------------------------
# Fakes for scheduler-shaped tests (no real APScheduler loop)
# ---------------------------------------------------------------------------


class _FakeJob:
    def __init__(self, job_id, meta, func=None, trigger=None, next_run_time="soon"):
        self.id = job_id
        self.kwargs = {"meta": meta}
        self.func = func if func is not None else sched._execute_cron_job
        if trigger is None and meta.get("cron_expr"):
            # A real trigger, like a live APScheduler job carries — the
            # coalescer counts missed fires on job.trigger's own grid.
            from apscheduler.triggers.cron import CronTrigger

            trigger = CronTrigger.from_crontab(meta["cron_expr"], timezone="UTC")
        self.trigger = trigger
        self.next_run_time = next_run_time


class _FakeScheduler:
    def __init__(self, jobs=None):
        self._jobs = {j.id: j for j in (jobs or [])}
        self.added = []

    def get_jobs(self):
        return list(self._jobs.values())

    def get_job(self, name):
        return self._jobs.get(name)

    def add_job(
        self, func, trigger=None, id=None, replace_existing=False, misfire_grace_time=None, kwargs=None, **_opts
    ):
        job = _FakeJob(id, (kwargs or {}).get("meta", {}), func=func, trigger=trigger)
        self._jobs[id] = job
        self.added.append(job)
        return job

    def pause_job(self, name):
        pass


# ---------------------------------------------------------------------------
# Persistence round-trip
# ---------------------------------------------------------------------------


def test_save_jobs_roundtrips_extra_meta_and_skips_transient(tmp_path, monkeypatch):
    monkeypatch.setattr(sched, "CRON_PATH", tmp_path / "cron_jobs.json")
    meta = {
        "name": "j1",
        "cron_expr": "0 9 * * *",
        "prompt": "do things",
        "model": "",
        "session_id": None,
        "session_mode": "fresh",
        "created_at": "2026-08-01T00:00:00+00:00",
        "kind": "future-variant",
        "last_fired_at": "2026-08-04T09:00:00+00:00",
        "pipeline_name": "pl",
    }
    transient = {"name": "j1__coalesced", "transient": True, "prompt": "x", "cron_expr": "0 9 * * *"}
    fake = _FakeScheduler([_FakeJob("j1", meta), _FakeJob("j1__coalesced", transient)])
    monkeypatch.setattr(sched, "_scheduler", fake)

    sched._save_jobs()
    entries = sched._read_jobs_json()
    assert len(entries) == 1  # transient skipped
    e = entries[0]
    assert e["name"] == "j1"
    assert e["kind"] == "future-variant"
    assert e["last_fired_at"] == "2026-08-04T09:00:00+00:00"
    assert e["pipeline_name"] == "pl"

    # Load side: every non-structural key round-trips into extra_meta.
    captured = []
    monkeypatch.setattr(
        sched,
        "_add_job_internal",
        lambda name, expr, prompt, session_id=None, model="", extra_meta=None: captured.append(
            (name, extra_meta or {})
        ),
    )
    monkeypatch.setattr(sched, "_schedule_coalesced_catchup", lambda entries: None)
    sched._load_jobs()
    assert len(captured) == 1
    name, extra = captured[0]
    assert name == "j1"
    assert extra["kind"] == "future-variant"
    assert extra["last_fired_at"] == "2026-08-04T09:00:00+00:00"
    assert extra["created_at"] == "2026-08-01T00:00:00+00:00"
    assert "cron_expr" not in extra  # structural keys stay positional


# ---------------------------------------------------------------------------
# Coalesced catch-up
# ---------------------------------------------------------------------------


def test_coalesced_catchup_dispatches_one_transient_run(monkeypatch, tmp_path):
    monkeypatch.setattr(sched, "CRON_PATH", tmp_path / "cron_jobs.json")
    meta = {
        "name": "daily",
        "cron_expr": "0 3 * * *",
        "prompt": "morning digest",
        "last_fired_at": "2026-08-01T03:00:00+00:00",
    }
    fake = _FakeScheduler([_FakeJob("daily", meta)])
    monkeypatch.setattr(sched, "_scheduler", fake)
    saved = []
    monkeypatch.setattr(sched, "_save_jobs", lambda: saved.append(True))

    entries = [{"name": "daily", "cron_expr": "0 3 * * *", "paused": False}]
    sched._schedule_coalesced_catchup(entries)

    assert len(fake.added) == 1
    co = fake.added[0]
    assert co.id == "daily__coalesced"
    assert co.kwargs["meta"]["transient"] is True
    assert co.kwargs["meta"]["prompt"].startswith("[coalesced")
    assert "morning digest" in co.kwargs["meta"]["prompt"]
    # Parent advanced before dispatch so a crash can't re-coalesce the span.
    assert meta["last_fired_at"] > "2026-08-01T03:00:00+00:00"
    assert saved


def test_coalesced_catchup_skips_fresh_paused_and_legacy(monkeypatch, tmp_path):
    monkeypatch.setattr(sched, "CRON_PATH", tmp_path / "cron_jobs.json")
    now_iso = datetime.now(timezone.utc).isoformat()
    fresh = {"name": "fresh", "cron_expr": "0 3 * * *", "prompt": "p", "last_fired_at": now_iso}
    legacy = {"name": "legacy", "cron_expr": "0 3 * * *", "prompt": "p"}
    paused = {"name": "paused", "cron_expr": "0 3 * * *", "prompt": "p", "last_fired_at": "2026-08-01T03:00:00+00:00"}
    fake = _FakeScheduler([_FakeJob("fresh", fresh), _FakeJob("legacy", legacy), _FakeJob("paused", paused)])
    monkeypatch.setattr(sched, "_scheduler", fake)
    monkeypatch.setattr(sched, "_save_jobs", lambda: None)

    entries = [
        {"name": "fresh", "cron_expr": "0 3 * * *", "paused": False},
        {"name": "legacy", "cron_expr": "0 3 * * *", "paused": False},
        {"name": "paused", "cron_expr": "0 3 * * *", "paused": True},
    ]
    sched._schedule_coalesced_catchup(entries)

    assert fake.added == []  # nothing dispatched
    assert legacy["last_fired_at"]  # legacy job got a baseline, no catch-up


# ---------------------------------------------------------------------------
# Claim-before-deliver ordering in _execute_cron_job
# ---------------------------------------------------------------------------


class _StubSnooze:
    def request_cancel(self):
        pass

    def notify_activity(self):
        pass


class _StubBus:
    def emit(self, *_a, **_k):
        pass


def _cron_env(monkeypatch, runner=None):
    """A real SessionManager plus the stubs _execute_cron_job needs.

    Real, because a fake prompt() that returns or raises can only ever
    produce the two outcomes the executor already handled. Everything
    interesting — a queue-full refusal, a job queued behind a live turn, a
    turn that fails without raising, a wait that expires — only exists on the
    real admission path.
    """
    from sessions.manager import SessionManager

    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    monkeypatch.setattr("core.snooze.get_snooze", lambda: _StubSnooze())
    monkeypatch.setattr("core.events.get_event_bus", lambda: _StubBus())
    monkeypatch.setattr(sched, "_save_jobs", lambda: None)
    if runner is not None:
        mgr.set_agent_runner(runner)
    return mgr


async def test_execute_cron_job_claims_before_prompt(monkeypatch):
    observed = {}

    async def runner(session_id, message, session, **kw):
        # By the time the turn runs, the claim must be durable.
        runs = db.list_cron_runs("claim-job")
        observed["status_at_prompt"] = runs[0]["status"]
        observed["fire_time_at_prompt"] = runs[0]["fire_time"]
        observed["last_fired_meta"] = meta.get("last_fired_at")

    mgr = _cron_env(monkeypatch, runner)

    meta = {"name": "claim-job", "prompt": "run it", "session_id": None, "model": ""}
    await sched._execute_cron_job(meta)

    assert observed["status_at_prompt"] == "running"
    assert observed["fire_time_at_prompt"]
    assert observed["last_fired_meta"] == observed["fire_time_at_prompt"]
    final = db.list_cron_runs("claim-job")[0]
    assert final["status"] == "completed"
    # Fresh-session jobs claim the run before the session exists — the
    # resolved id must be back-filled or the History link stays NULL forever.
    assert final["session_id"]
    assert mgr.get(final["session_id"]) is not None


async def test_execute_cron_job_error_path(monkeypatch):
    """A turn that raises is recorded, not raised: _run_agent_safe swallows it."""

    async def runner(session_id, message, session, **kw):
        raise RuntimeError("boom")

    _cron_env(monkeypatch, runner)

    meta = {"name": "err-job", "prompt": "run it", "session_id": None, "model": ""}
    await sched._execute_cron_job(meta)

    final = db.list_cron_runs("err-job")[0]
    assert final["status"] == "error"
    assert "boom" in final["error"]


async def test_execute_cron_job_records_a_refusal_as_a_failure(monkeypatch):
    """A full queue is a job that did not run. It used to read 'completed'."""
    monkeypatch.setattr("sessions.manager.MAX_PENDING_MESSAGES", 1)
    mgr = _cron_env(monkeypatch)
    sid = mgr.create_session(title="busy")
    session = mgr.get(sid)
    from sessions.state import PendingMessage

    session._state_v2 = sv2.SessionStateV2.PROCESSING
    session.pending_messages.append(PendingMessage("already queued", ""))

    meta = {"name": "full-job", "prompt": "run it", "session_id": sid, "model": ""}
    await sched._execute_cron_job(meta)

    final = db.list_cron_runs("full-job")[0]
    assert final["status"] == "error"
    assert "queue_full" in final["error"]


async def test_execute_cron_job_waits_for_the_turn_it_queued(monkeypatch):
    """Queued behind a live turn: completion is the QUEUED turn's, not the wait's."""
    mgr = _cron_env(monkeypatch)
    sid = mgr.create_session(title="busy")
    session = mgr.get(sid)
    first_running = asyncio.Event()
    release_first = asyncio.Event()
    ran = []

    async def runner(session_id, message, session, **kw):
        ran.append(message)
        # A real turn leaves an assistant row behind; without one the
        # post-turn orphan sweep re-queues the message it just answered.
        db.add_message(session_id, "assistant", f"done: {message}")
        if len(ran) == 1:
            first_running.set()
            await release_first.wait()

    mgr.set_agent_runner(runner)
    await mgr.prompt(sid, "the user's own request")
    await first_running.wait()
    session.last_user_msg_at -= 60  # outside the rapid-fire window

    meta = {"name": "queued-job", "prompt": "the job's work", "session_id": sid, "model": ""}
    job = asyncio.create_task(sched._execute_cron_job(meta))
    while not session.pending_messages:
        await asyncio.sleep(0)
    # Still queued: nothing terminal may be written yet.
    assert db.list_cron_runs("queued-job")[0]["status"] == "running"

    release_first.set()
    await asyncio.wait_for(job, timeout=10)

    assert ran == ["the user's own request", "the job's work"]
    assert db.list_cron_runs("queued-job")[0]["status"] == "completed"


async def test_execute_cron_job_leaves_an_unfinished_run_running(monkeypatch):
    """A wait that expired is not an outcome. The row keeps the one true status."""
    monkeypatch.setattr("config.settings.cron_dispatch_timeout", 0.2)
    mgr = _cron_env(monkeypatch)
    running = asyncio.Event()
    release = asyncio.Event()

    async def runner(session_id, message, session, **kw):
        running.set()
        await release.wait()

    mgr.set_agent_runner(runner)

    meta = {"name": "slow-job", "prompt": "run it", "session_id": None, "model": ""}
    await sched._execute_cron_job(meta)
    await running.wait()

    row = db.list_cron_runs("slow-job")[0]
    assert row["status"] == "running", "a job still going must not report completion"
    assert not row["completed_at"]

    # And the deferred watcher settles it from the execution's real result.
    release.set()
    for _ in range(500):
        if db.list_cron_runs("slow-job")[0]["status"] != "running":
            break
        await asyncio.sleep(0.01)
    assert db.list_cron_runs("slow-job")[0]["status"] == "completed"


async def test_an_unfinished_run_that_never_settles_is_uncertain_after_a_restart(monkeypatch):
    """Crash uncertainty is preserved: 'running' at boot means unknown, never replayed."""
    monkeypatch.setattr("config.settings.cron_dispatch_timeout", 0.2)
    mgr = _cron_env(monkeypatch)
    running = asyncio.Event()
    release = asyncio.Event()

    async def runner(session_id, message, session, **kw):
        running.set()
        await release.wait()

    mgr.set_agent_runner(runner)

    meta = {"name": "crash-job", "prompt": "run it", "session_id": None, "model": ""}
    await sched._execute_cron_job(meta)
    await running.wait()
    assert db.list_cron_runs("crash-job")[0]["status"] == "running"

    # The process dies here. Next boot reconciles.
    affected = db.reconcile_uncertain_cron_runs()
    assert any(r["job_name"] == "crash-job" for r in affected)
    row = db.list_cron_runs("crash-job")[0]
    assert row["status"] == "uncertain"
    assert "not replayed" in row["error"]

    release.set()
    session = mgr.get(row["session_id"])
    if session is not None and session.task is not None:
        await asyncio.wait({session.task})


import pytest

# Test admission and settlement without contacting a scout provider.
pytestmark = pytest.mark.usefixtures("mock_scout")
