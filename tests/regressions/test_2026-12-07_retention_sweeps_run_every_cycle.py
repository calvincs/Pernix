"""Regression — 2026-12-07, retention sweeps that now run on every snooze cycle.

The worker-session, worker-manifest and dream-hypothesis sweeps used to sit
in a snooze rung that ran only while another feature was switched on. With
that feature removed they run on every cycle, so what they select matters
more than it did. Two gaps in the selection:

1. Worker transcripts were selected on the worker alone: at rest, result
   read, idle past the window. A parent that was mid-turn, paused, or in
   daily use lost the transcripts of its older workers, and with them the
   chance to resume one.

2. Refuted and promoted dream hypotheses were deleted at the retention age.
   Those rows are the settled-evidence ledger: the generator checks them so
   it does not raise an evidence set that was already judged. Past the
   window the same finding could come back and be judged again.

Pinned here: a live or recently active parent holds its workers, a quiet
parent does not, and ledger rows outlive the hypothesis window while the
rest of the terminal rows still go.

3. The parent hold had no upper bound. A parent row left in a busy state, or
   a chat opened once a month, kept every one of its workers for as long as
   it looked that way. The hold now ends a fixed number of days past the
   transcript window (WORKER_PARENT_HOLD_CAP_DAYS); after that the worker is
   judged on its own.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from db import models as db
from db.database import connect_sessions


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _backdate(sid: str, days: float) -> None:
    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (_ago(days), sid))


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr("config.settings.worker_session_retention_days", 30)
    monkeypatch.setattr("config.settings.worker_abandoned_after_days", 180)
    monkeypatch.setattr("config.settings.dream_hypothesis_retention_days", 90)


def _parent(state: str, idle_days: float) -> str:
    pid = db.create_session(title="Parent task")
    db.update_session(pid, state_v2=state)
    _backdate(pid, idle_days)
    return pid


def _read_worker(parent_id: str, idle_days: float, state: str = "idle_ready") -> str:
    wid = db.create_session(title="Finished worker", session_type="worker", parent_session_id=parent_id)
    db.update_session(wid, state_v2=state)
    db.add_message(wid, "assistant", "FINAL REPORT: done.")
    db.mark_worker_result_consumed(wid)
    _backdate(wid, idle_days)
    return wid


@pytest.mark.parametrize("state", ["processing", "awaiting_workers", "awaiting_user", "paused"])
async def test_a_live_parent_holds_its_workers(windows, state):
    from core.retention import prune_worker_sessions

    parent = _parent(state, idle_days=90)
    worker = _read_worker(parent, idle_days=33)
    assert db.list_prunable_worker_ids(_ago(30), _ago(180), _ago(37)) == []
    assert await prune_worker_sessions() == 0
    assert db.get_session(worker) is not None


async def test_a_recently_active_parent_holds_its_workers(windows):
    from core.retention import prune_worker_sessions

    parent = _parent("idle_ready", idle_days=2)
    read_a_while_ago = _read_worker(parent, idle_days=33)
    assert await prune_worker_sessions() == 0
    assert db.get_session(read_a_while_ago) is not None


@pytest.mark.parametrize("state", ["processing", "awaiting_workers", "awaiting_user", "paused", "idle_ready"])
async def test_the_parent_hold_ends_at_its_cap(windows, state):
    """A parent that looks in use, in any state or simply recent, stops
    holding a worker once the worker is past the window plus the cap."""
    from core.retention import WORKER_PARENT_HOLD_CAP_DAYS, prune_worker_sessions

    assert 1 <= WORKER_PARENT_HOLD_CAP_DAYS <= 14
    parent = _parent(state, idle_days=0)
    inside_the_cap = _read_worker(parent, idle_days=30 + WORKER_PARENT_HOLD_CAP_DAYS - 1)
    past_the_cap = _read_worker(parent, idle_days=30 + WORKER_PARENT_HOLD_CAP_DAYS + 1)
    past_the_horizon = _read_worker(parent, idle_days=400, state="paused")
    unread_past_the_cap = db.create_session(title="Unread worker", session_type="worker", parent_session_id=parent)
    db.update_session(unread_past_the_cap, state_v2="idle_ready")
    _backdate(unread_past_the_cap, 90)

    assert await prune_worker_sessions() == 2
    assert db.get_session(inside_the_cap) is not None
    assert db.get_session(past_the_cap) is None
    assert db.get_worker_manifest(past_the_cap) is not None
    assert db.get_session(past_the_horizon) is None
    # The cap ends the parent hold only. Work nobody read is still kept
    # until the abandonment horizon.
    assert db.get_session(unread_past_the_cap) is not None


async def test_a_referenced_worker_outlives_the_cap(windows):
    from core.retention import prune_worker_sessions

    parent = _parent("awaiting_workers", idle_days=0)
    worker = _read_worker(parent, idle_days=90)
    db.update_session(parent, watched_worker_ids=f'["{worker}"]')
    assert await prune_worker_sessions() == 0
    assert db.get_session(worker) is not None


async def test_a_quiet_parent_releases_its_workers(windows):
    """The hold is not a leak: once the parent has been idle for the window,
    the same worker is residue again and leaves its result manifest behind."""
    from core.retention import prune_worker_sessions

    parent = _parent("idle_ready", idle_days=45)
    worker = _read_worker(parent, idle_days=90)
    assert await prune_worker_sessions() == 1
    assert db.get_session(worker) is None
    assert db.get_worker_manifest(worker) is not None


async def test_a_worker_with_no_parent_row_is_judged_on_its_own(windows):
    from core.retention import prune_worker_sessions

    orphan = db.create_session(title="Orphan worker", session_type="worker")
    db.update_session(orphan, state_v2="idle_ready")
    db.mark_worker_result_consumed(orphan)
    _backdate(orphan, 90)
    assert await prune_worker_sessions() == 1
    assert db.get_session(orphan) is None


def _old_hypothesis(status: str, evidence_key: str | None) -> str:
    hid = db.add_dream_hypothesis("contradiction", f"{status} hypothesis", "[]", evidence_key=evidence_key)
    db.update_dream_hypothesis(hid, status=status)
    with connect_sessions() as conn:
        conn.execute("UPDATE dream_hypotheses SET created_at = ? WHERE id = ?", (_ago(120), hid))
    return hid


def test_settled_evidence_rows_outlive_the_hypothesis_window(windows):
    from core.retention import prune_dream_hypotheses

    refuted = _old_hypothesis("refuted", "notes.a@100#aa|notes.b@200#bb")
    promoted = _old_hypothesis("promoted", "notes.c@300#cc")
    keyless_refuted = _old_hypothesis("refuted", "")
    expired = _old_hypothesis("expired", "notes.d@400#dd")
    archived = _old_hypothesis("archived", None)
    pending = _old_hypothesis("pending", "notes.e@500#ee")

    assert prune_dream_hypotheses() == 3
    left = {r["id"] for r in db.list_dream_hypotheses(limit=50)}
    assert {refuted, promoted, pending} <= left
    assert not {keyless_refuted, expired, archived} & left

    # The ledger still answers for the judged evidence sets.
    assert db.dream_evidence_key_exists("notes.a@100#aa|notes.b@200#bb")
    assert set(db.dream_settled_evidence_keys()) == {"notes.a@100#aa|notes.b@200#bb", "notes.c@300#cc"}
