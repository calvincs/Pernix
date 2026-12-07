"""Pernix — Dream: sessions that have been active for a very long time.

A turn that runs for more than a day is rare. When one does, it is either a
long task that is still making progress or a session that stopped moving and
was never settled. Nothing told the user which, or that it existed at all.

This step reads the database, calls no model and changes no session. For
each session that has been busy for longer than ``LONG_ACTIVE_HOURS`` it
looks for recent signs of work and raises one notice:

  working   something moved inside ``QUIET_HOURS``: a message or tool result,
            a model call, a state change, output from a background job, or
            any of those in a worker below the session.
  stale     nothing moved in that time.

A session busy for ``SEVERE_DAYS`` or more is raised as an interrupt in
either case. Each (session, level) pair is announced once per busy episode,
and the open notice closes by itself when the session comes to rest.

Nothing is cancelled or killed here. The notice links to the session and the
user decides.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone

from core import notices
from db import models as db
from db.database import connect_sessions

logger = logging.getLogger("pernix.dream.long_sessions")

LONG_ACTIVE_HOURS = 24
QUIET_HOURS = 2
SEVERE_DAYS = 3
CHECK_INTERVAL_S = 3600

# States in which a session is doing, or is supposed to be doing, work.
# awaiting_user and paused are waits the user already knows about, and
# idle_ready is rest.
_BUSY_STATES = (
    "scouting",
    "processing",
    "compacting",
    "pause_requested",
    "cancelling",
    "finalizing",
    "awaiting_workers",
)
_REST_STATES = ("idle_ready", "awaiting_user", "paused")

CATEGORY_WORKING = "sessions.long_active"
CATEGORY_STALE = "sessions.long_active_stale"
CATEGORY_DAYS = "sessions.long_active_days"
_CATEGORIES = (CATEGORY_WORKING, CATEGORY_STALE, CATEGORY_DAYS)

_STATE_KEY = "dream_long_sessions"
_LAST_RUN_KEY = "dream_long_sessions_last_run"


def _epoch(value) -> float:
    """Seconds since the epoch for a stored timestamp, 0.0 when unreadable.
    Rows carry ISO strings with an offset or SQLite's naive UTC form."""
    if not value:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 2 * 86400:
        return f"{seconds // 86400} days"
    if seconds >= 3600:
        hours = seconds // 3600
        return f"{hours} hour{'s' if hours != 1 else ''}"
    minutes = max(1, seconds // 60)
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _busy_since(conn, sid: str) -> float:
    """When the current busy stretch began: the first state change after the
    session last came to rest. 0.0 when the state log has no rows for it."""
    marks = ",".join("?" * len(_REST_STATES))
    row = conn.execute(
        f"""SELECT MIN(timestamp_ms) AS t FROM session_state_log
             WHERE session_id = ?
               AND id > COALESCE((SELECT MAX(id) FROM session_state_log
                                   WHERE session_id = ? AND to_state IN ({marks})), 0)""",
        (sid, sid, *_REST_STATES),
    ).fetchone()
    return (row["t"] or 0) / 1000.0 if row else 0.0


def _goal_since(conn, sid: str, state: str, now: float) -> float:
    """Start of an active goal that is still being driven: the session is
    busy or a continuation is open, and a continuation was queued in the
    last day. 0.0 otherwise."""
    goal = conn.execute(
        "SELECT id, started_at FROM session_goals WHERE session_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    if not goal:
        return 0.0
    rows = conn.execute(
        "SELECT status, created_at FROM goal_continuations WHERE goal_id = ? ORDER BY id DESC LIMIT 5",
        (goal["id"],),
    ).fetchall()
    recent = any(now - _epoch(r["created_at"]) < LONG_ACTIVE_HOURS * 3600 for r in rows)
    is_open = any(r["status"] in ("pending", "claimed") for r in rows)
    if recent and (state in _BUSY_STATES or is_open):
        return _epoch(goal["started_at"])
    return 0.0


def _last_activity(conn, sid: str, live_activity: dict[str, float]) -> tuple[float, str]:
    """(when, what) of the newest sign of work in the session or below it."""
    family = [sid, *db.descendant_ids(sid)]
    marks = ",".join("?" * len(family))
    signs: list[tuple[float, str]] = []

    row = conn.execute(f"SELECT MAX(created_at) AS t FROM messages WHERE session_id IN ({marks})", family).fetchone()
    signs.append((_epoch(row["t"]), "a message or tool result"))
    row = conn.execute(f"SELECT MAX(created_at) AS t FROM token_usage WHERE session_id IN ({marks})", family).fetchone()
    signs.append((_epoch(row["t"]), "a model call"))
    row = conn.execute(
        f"SELECT MAX(timestamp_ms) AS t FROM session_state_log WHERE session_id IN ({marks})", family
    ).fetchone()
    signs.append(((row["t"] or 0) / 1000.0, "a state change"))

    jobs = conn.execute(
        f"SELECT log_path FROM jobs WHERE state = 'running' AND session_id IN ({marks})", family
    ).fetchall()
    for job in jobs:
        try:
            signs.append((os.stat(job["log_path"]).st_mtime, "output from a background job"))
        except OSError:
            continue

    for member in family:
        seen = live_activity.get(member)
        if seen:
            signs.append((float(seen), "the running turn"))

    return max(signs, key=lambda s: s[0])


def find_long_sessions(now: float | None = None, live_activity: dict[str, float] | None = None) -> list[dict]:
    """Sessions busy for longer than LONG_ACTIVE_HOURS, each classified.

    Read-only. ``live_activity`` maps a session id to the last-activity time
    the running server holds in memory, when the caller has one.
    """
    now = now if now is not None else time.time()
    live_activity = live_activity or {}
    threshold = LONG_ACTIVE_HOURS * 3600
    found: list[dict] = []
    busy_marks = ",".join("?" * len(_BUSY_STATES))
    with connect_sessions() as conn:
        rows = conn.execute(
            f"""SELECT id, title, session_type, state_v2, parent_session_id, updated_at FROM sessions s
                 WHERE incognito_root IS NULL AND purging_at IS NULL
                   AND (state_v2 IN ({busy_marks})
                        OR EXISTS (SELECT 1 FROM session_goals g
                                    WHERE g.session_id = s.id AND g.status = 'active'))""",
            _BUSY_STATES,
        ).fetchall()
        for row in rows:
            sid, state = row["id"], row["state_v2"] or ""
            since = 0.0
            if state in _BUSY_STATES:
                # With no state log left, the row's own last write is the
                # only start there is: such a session shows up only once it
                # has also been silent for the whole threshold.
                since = _busy_since(conn, sid) or _epoch(row["updated_at"])
            goal_since = _goal_since(conn, sid, state, now)
            if goal_since and (not since or goal_since < since):
                since = goal_since
            if not since or now - since < threshold:
                continue
            last, what = _last_activity(conn, sid, live_activity)
            quiet = now - last if last else now - since
            working = bool(last) and quiet < QUIET_HOURS * 3600
            found.append(
                {
                    "id": sid,
                    "title": row["title"] or "",
                    "session_type": row["session_type"] or "normal",
                    "parent_session_id": row["parent_session_id"],
                    "state": state or "idle_ready",
                    "goal_driven": bool(goal_since),
                    "active_since": since,
                    "active_seconds": int(now - since),
                    "last_activity": last,
                    "quiet_seconds": int(quiet),
                    "last_sign": what if last else "",
                    "status": "working" if working else "stale",
                    "severe": now - since >= SEVERE_DAYS * 86400,
                }
            )
    # A worker under a session that is itself listed is part of that
    # session's story, not a second alert.
    listed = {f["id"] for f in found}
    return [f for f in found if f["parent_session_id"] not in listed]


def _level(found: dict) -> str:
    return ("days_" if found["severe"] else "") + found["status"]


def _announce(found: dict) -> str:
    """Raise the notice for one session at its current level. Returns the
    notice id, "" when the notice was dropped."""
    name = found["title"].strip() or found["id"][:8]
    active = _span(found["active_seconds"])
    if found["status"] == "stale":
        title = f"Stale session: no activity for {_span(found['quiet_seconds'])} ({name})"
        verdict = (
            f"It has been active for {active} (state: {found['state']}), and nothing has moved for "
            f"{_span(found['quiet_seconds'])}: no message, tool result, model call, state change, "
            "job output or worker activity. It looks stuck."
        )
    else:
        title = f"Session active for {active} ({name})"
        verdict = (
            f"It is still working: the newest sign of work is {found['last_sign']}, "
            f"{_span(found['quiet_seconds'])} ago."
        )
    if found["goal_driven"]:
        verdict += " A goal is driving it."
    body = f"{verdict} Nothing was stopped. Open the session to check on it, or cancel it there."
    category = (
        CATEGORY_DAYS if found["severe"] else (CATEGORY_STALE if found["status"] == "stale" else CATEGORY_WORKING)
    )
    for other in _CATEGORIES:
        if other != category:
            notices.resolve(other, found["id"])
    return notices.notify(
        category,
        title,
        body,
        session_id=found["id"],
        subject=found["id"],
        link={"kind": "session", "id": found["id"]},
    )


def live_activity_from_server() -> dict[str, float]:
    """Last-activity times of the sessions the running server holds in
    memory. Empty in a process that has no session manager."""
    try:
        from sessions import manager as _mgr

        held = getattr(_mgr, "_manager", None)
        if held is None:
            return {}
        return {sid: float(s.last_activity_time) for sid, s in list(held._sessions.items())}
    except Exception:
        return {}


def check_long_sessions(
    *, force: bool = False, now: float | None = None, live_activity: dict[str, float] | None = None
) -> dict:
    """Find long-active sessions and announce what changed since last time.

    Runs at most once per CHECK_INTERVAL_S unless ``force`` is set. Never
    raises; returns a summary with the sessions found.
    """
    now = now if now is not None else time.time()
    summary: dict = {"ran": False, "found": [], "alerted": 0, "resolved": 0}
    try:
        if not force:
            try:
                last_run = float(db.get_snooze_state(_LAST_RUN_KEY) or 0)
            except (TypeError, ValueError):
                last_run = 0.0
            if last_run and 0 <= now - last_run < CHECK_INTERVAL_S:
                return summary
        db.set_snooze_state(_LAST_RUN_KEY, str(now))

        if live_activity is None:
            live_activity = live_activity_from_server()
        found = find_long_sessions(now, live_activity)
        try:
            seen = json.loads(db.get_snooze_state(_STATE_KEY) or "{}")
        except (TypeError, ValueError):
            seen = {}
        if not isinstance(seen, dict):
            seen = {}

        current: dict = {}
        for f in found:
            prior = seen.get(f["id"]) or {}
            # A new busy stretch is a new episode: its levels are unannounced.
            same_episode = abs(float(prior.get("since") or 0) - f["active_since"]) < 1.0
            sent = list(prior.get("sent") or []) if same_episode else []
            level = _level(f)
            if level not in sent:
                if _announce(f):
                    summary["alerted"] += 1
                sent.append(level)
            current[f["id"]] = {"since": f["active_since"], "sent": sent}

        for sid in seen:
            if sid not in current:
                for category in _CATEGORIES:
                    summary["resolved"] += notices.resolve(category, sid)

        db.set_snooze_state(_STATE_KEY, json.dumps(current))
        summary["ran"] = True
        summary["found"] = found
        if found:
            logger.info(
                "dream: %d session(s) active for more than %dh: %s",
                len(found),
                LONG_ACTIVE_HOURS,
                ", ".join(f"{f['id'][:8]} {f['status']} {_span(f['active_seconds'])}" for f in found),
            )
        else:
            logger.info("dream: no session has been active for more than %dh", LONG_ACTIVE_HOURS)
    except Exception as e:
        logger.warning("dream: long-session check failed: %s", e)
        summary["error"] = str(e)
    return summary
