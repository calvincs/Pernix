"""Dream's long-session check (core/dream/long_sessions.py).

A session busy for more than a day is reported once as working or stale, an
interrupt after several days, never twice at the same level in one busy
stretch, and the notice closes when the session comes to rest. The check
reads the database, calls no model and changes no session.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import pytest

from core.dream import long_sessions as ls
from db import models as db
from db.database import connect_sessions

HOUR = 3600
DAY = 86400


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _busy(now: float, *, since_h: float, state: str = "processing", title: str = "Long task", **kw) -> str:
    """A session that left rest `since_h` hours ago and is still in `state`."""
    sid = db.create_session(title=title, **kw)
    start_ms = int((now - since_h * HOUR) * 1000)
    db.add_state_log(
        sid, turn_id=1, from_state=None, to_state="idle_ready", reason="created", timestamp_ms=start_ms - 5
    )
    db.add_state_log(
        sid, turn_id=1, from_state="idle_ready", to_state="scouting", reason="prompt", timestamp_ms=start_ms
    )
    db.add_state_log(
        sid, turn_id=1, from_state="scouting", to_state=state, reason="scout-done", timestamp_ms=start_ms + 1000
    )
    db.update_session(sid, state_v2=state)
    return sid


def _message_at(sid: str, epoch: float) -> None:
    mid = db.add_message(sid, "tool", "ok")
    with connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (_iso(epoch), mid))


def _notices(category: str | None = None) -> list[dict]:
    rows = db.list_notifications(view="log", limit=100)
    return [r for r in rows if category is None or r["category"] == category]


@pytest.fixture
def now():
    return time.time()


def test_a_short_turn_and_a_resting_session_are_not_listed(now):
    _busy(now, since_h=3)
    resting = _busy(now, since_h=80, state="idle_ready")
    waiting = _busy(now, since_h=80, state="awaiting_user")
    paused = _busy(now, since_h=80, state="paused")
    assert ls.find_long_sessions(now) == []
    out = ls.check_long_sessions(force=True, now=now)
    assert out["ran"] and out["found"] == [] and out["alerted"] == 0
    assert _notices() == []
    assert {resting, waiting, paused}  # created, never reported


def test_recent_work_is_working_and_silence_is_stale(now):
    working = _busy(now, since_h=30)
    _message_at(working, now - 600)
    stale = _busy(now, since_h=30)

    found = {f["id"]: f for f in ls.find_long_sessions(now)}
    assert found[working]["status"] == "working" and not found[working]["severe"]
    assert found[working]["last_sign"] == "a message or tool result"
    assert found[stale]["status"] == "stale"
    assert found[stale]["quiet_seconds"] >= 29 * HOUR

    out = ls.check_long_sessions(force=True, now=now)
    assert out["alerted"] == 2
    (w,) = _notices(ls.CATEGORY_WORKING)
    (s,) = _notices(ls.CATEGORY_STALE)
    assert w["subject"] == working and w["tier"] == "bell" and w["link"] == {"kind": "session", "id": working}
    assert s["subject"] == stale and s["title"].startswith("Stale session")
    assert "Nothing was stopped" in s["body"]


@pytest.mark.parametrize("sign", ["model_call", "worker", "job", "live"])
def test_each_sign_of_work_counts(now, sign, tmp_path):
    sid = _busy(now, since_h=30, state="awaiting_workers" if sign == "worker" else "processing")
    live = {}
    if sign == "model_call":
        db.add_token_usage(sid, model="m", prompt_tokens=1, completion_tokens=1, total_tokens=2)
    elif sign == "worker":
        worker = db.create_session(title="Worker", session_type="worker", parent_session_id=sid)
        _message_at(worker, now - 300)
    elif sign == "job":
        log = tmp_path / "job.log"
        log.write_text("progress\n")
        os.utime(log, (now - 120, now - 120))
        db.create_job("job-1", sid, "build", "make", 1, str(log), 0)
    else:
        live = {sid: now - 60}
    (found,) = ls.find_long_sessions(now, live)
    assert found["status"] == "working", found


def test_several_days_is_an_interrupt(now):
    sid = _busy(now, since_h=24 * ls.SEVERE_DAYS + 2)
    (found,) = ls.find_long_sessions(now)
    assert found["severe"] and found["status"] == "stale"
    ls.check_long_sessions(force=True, now=now)
    (row,) = _notices(ls.CATEGORY_DAYS)
    assert row["tier"] == "interrupt" and row["subject"] == sid
    assert _notices(ls.CATEGORY_STALE) == []


def test_the_same_level_is_announced_once_and_a_worse_one_again(now):
    sid = _busy(now, since_h=30)
    _message_at(sid, now - 600)
    assert ls.check_long_sessions(force=True, now=now)["alerted"] == 1
    assert ls.check_long_sessions(force=True, now=now + HOUR)["alerted"] == 0

    # Three hours on with nothing new: working became stale.
    later = now + 3 * HOUR
    assert ls.check_long_sessions(force=True, now=later)["alerted"] == 1
    assert ls.check_long_sessions(force=True, now=later + HOUR)["alerted"] == 0
    open_rows = [r for r in db.list_notifications(view="bell", limit=50) if r["subject"] == sid]
    assert [r["category"] for r in open_rows] == [ls.CATEGORY_STALE]

    # Past the several-days mark: one interrupt, the bell row closes.
    much_later = now + ls.SEVERE_DAYS * DAY
    assert ls.check_long_sessions(force=True, now=much_later)["alerted"] == 1
    assert ls.check_long_sessions(force=True, now=much_later + HOUR)["alerted"] == 0
    open_rows = [r for r in db.list_notifications(view="bell", limit=50) if r["subject"] == sid]
    assert [r["category"] for r in open_rows] == [ls.CATEGORY_DAYS]


def test_the_notice_closes_when_the_session_comes_to_rest(now):
    sid = _busy(now, since_h=30)
    ls.check_long_sessions(force=True, now=now)
    db.add_state_log(
        sid, turn_id=1, from_state="processing", to_state="idle_ready", reason="done", timestamp_ms=int(now * 1000)
    )
    db.update_session(sid, state_v2="idle_ready")
    out = ls.check_long_sessions(force=True, now=now + 60)
    assert out["found"] == [] and out["resolved"] == 1
    assert [r for r in db.list_notifications(view="bell", limit=50) if r["subject"] == sid] == []
    assert json.loads(db.get_snooze_state("dream_long_sessions")) == {}

    # A later busy stretch is a new episode and is announced again.
    again = now + 40 * HOUR
    db.add_state_log(
        sid,
        turn_id=2,
        from_state="idle_ready",
        to_state="processing",
        reason="prompt",
        timestamp_ms=int((now + 120) * 1000),
    )
    db.update_session(sid, state_v2="processing")
    assert ls.check_long_sessions(force=True, now=again)["alerted"] == 1


def test_the_check_is_hourly_unless_forced(now):
    _busy(now, since_h=30)
    assert ls.check_long_sessions(now=now)["ran"] is True
    assert ls.check_long_sessions(now=now + 600)["ran"] is False
    assert ls.check_long_sessions(now=now + ls.CHECK_INTERVAL_S + 1)["ran"] is True


def test_a_worker_under_a_listed_session_is_not_a_second_alert(now):
    parent = _busy(now, since_h=30, state="awaiting_workers")
    _busy(now, since_h=30, session_type="worker", parent_session_id=parent)
    assert [f["id"] for f in ls.find_long_sessions(now)] == [parent]


def test_a_goal_driven_for_days_is_listed_between_turns(now):
    sid = db.create_session(title="Batch")
    db.update_session(sid, state_v2="processing")
    db.add_state_log(
        sid,
        turn_id=9,
        from_state="idle_ready",
        to_state="processing",
        reason="prompt",
        timestamp_ms=int((now - 600) * 1000),
    )
    gid = db.create_goal(sid, "work through the batch", continuation_budget=50)
    with connect_sessions() as conn:
        conn.execute("UPDATE session_goals SET started_at = ? WHERE id = ?", (_iso(now - 2 * DAY), gid))
    # An old goal the user has only come back to is not a long run.
    assert ls.find_long_sessions(now) == []

    assert db.enqueue_goal_continuation(sid, gid, 50, lambda ordinal, budget: "continue") is not None
    _message_at(sid, now - 300)
    (found,) = ls.find_long_sessions(now)
    assert found["goal_driven"] and found["status"] == "working"
    assert found["active_seconds"] >= 2 * DAY - 5


def test_nothing_is_changed_or_cancelled(now):
    sid = _busy(now, since_h=100)
    before = db.get_session(sid)
    ls.check_long_sessions(force=True, now=now)
    after = db.get_session(sid)
    assert after["state_v2"] == before["state_v2"] == "processing"
    assert after["updated_at"] == before["updated_at"]


def test_an_incognito_session_is_never_listed(now):
    sid = _busy(now, since_h=30)
    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET incognito_root = id WHERE id = ?", (sid,))
    assert ls.find_long_sessions(now) == []


def test_the_notice_categories_are_registered():
    from core.notices import CATEGORIES

    assert CATEGORIES[ls.CATEGORY_WORKING].tier == "bell"
    assert CATEGORIES[ls.CATEGORY_STALE].tier == "bell"
    assert CATEGORIES[ls.CATEGORY_DAYS].tier == "interrupt"
    assert all(CATEGORIES[c].coalesce for c in (ls.CATEGORY_WORKING, ls.CATEGORY_STALE, ls.CATEGORY_DAYS))
