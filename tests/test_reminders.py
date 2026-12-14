"""One-shot reminders: time parsing, the store, firing as a notice with no
model call, late catch-up after a restart, the tools and the REST endpoints."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from core.extensions.scheduling import reminders
from db import models as db

NOW = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(reminders, "REMINDERS_PATH", tmp_path / "reminders.json")
    monkeypatch.setattr(reminders, "_scheduler", None)
    return tmp_path / "reminders.json"


@pytest.fixture
def sse(monkeypatch):
    class _Rec:
        def __init__(self):
            self.events = []

        def broadcast(self, e):
            self.events.append(e)

    rec = _Rec()
    monkeypatch.setattr("sessions.manager.get_manager", lambda: rec)
    return rec


# --- time ---------------------------------------------------------------------


def test_a_delay_is_counted_from_now():
    assert reminders.parse_when(60, "", NOW) == NOW + timedelta(seconds=60)
    assert reminders.parse_when("90", "", NOW) == NOW + timedelta(seconds=90)


def test_a_clock_time_is_the_next_time_the_clock_shows_it():
    local_now = NOW.astimezone()
    for text, hour, minute in (("9am", 9, 0), ("9:30 PM", 21, 30), ("07:15", 7, 15), ("12am", 0, 0), ("12 pm", 12, 0)):
        due = reminders.parse_when(None, text, NOW).astimezone()
        assert (due.hour, due.minute) == (hour, minute), text
        assert timedelta(0) < due - local_now <= timedelta(days=1, hours=1), text


def test_a_date_and_time_is_server_local_unless_it_has_an_offset():
    due = reminders.parse_when(None, "2026-12-14 09:00", NOW)
    assert due == datetime(2026, 12, 14, 9, 0).astimezone(timezone.utc)
    assert reminders.parse_when(None, "2026-12-14T09:00:00+00:00", NOW) == datetime(
        2026, 12, 14, 9, tzinfo=timezone.utc
    )


@pytest.mark.parametrize(
    "delay, at, words",
    [
        (None, "", "in_seconds"),
        (0.2, "", "at least 1"),
        ("soon", "", "number"),
        (60, "9am", "not both"),
        (None, "2020-01-01 09:00", "past"),
        (None, "next tuesday", "cannot read"),
        (None, "25:00", "cannot read"),
        (86400 * 900, "", "two years"),
    ],
)
def test_a_time_that_cannot_be_used_says_why(delay, at, words):
    with pytest.raises(ValueError, match=words):
        reminders.parse_when(delay, at, NOW)


# --- set, list, cancel ----------------------------------------------------------


def test_set_reminder_saves_it_and_answers_at_once(store):
    out = reminders.set_reminder("Tea is ready", in_seconds=300, _context={"session_id": ""})
    saved = json.loads(store.read_text())
    assert len(saved) == 1 and saved[0]["text"] == "Tea is ready"
    assert saved[0]["id"] in out and "Tea is ready" in out and "5 minutes" in out
    assert "Do not wait" in out
    assert saved[0]["id"].startswith("r") and len(saved[0]["id"]) == 7


def test_set_reminder_reports_bad_input_as_an_error_and_saves_nothing(store):
    assert reminders.set_reminder("", in_seconds=60).startswith("Error: text is required")
    assert reminders.set_reminder("x").startswith("Error: give in_seconds")
    assert reminders.set_reminder("x" * 501, in_seconds=60).startswith("Error: text is too long")
    assert not store.exists()


def test_list_and_cancel_by_id_or_by_words():
    assert reminders.list_reminders() == "No reminders are waiting."
    a = reminders.create("Call the dentist", in_seconds=3600)
    b = reminders.create("Take the bread out", in_seconds=600)
    listed = reminders.list_reminders().splitlines()
    assert [line.split(":")[0] for line in listed] == [f"- {b['id']}", f"- {a['id']}"]  # soonest first

    assert "cancelled" in reminders.cancel_reminder("bread")
    assert [r["id"] for r in reminders.pending()] == [a["id"]]
    assert "No waiting reminder" in reminders.cancel_reminder("bread")
    assert "cancelled" in reminders.cancel_reminder(a["id"])
    assert reminders.pending() == []


def test_ambiguous_words_cancel_nothing():
    reminders.create("Call mum", in_seconds=600)
    reminders.create("Call dad", in_seconds=900)
    out = reminders.cancel_reminder("call")
    assert out.startswith("Several reminders match") and len(reminders.pending()) == 2


def test_the_store_has_a_cap(monkeypatch):
    monkeypatch.setattr(reminders, "MAX_PENDING", 2)
    reminders.create("a", in_seconds=60)
    reminders.create("b", in_seconds=60)
    with pytest.raises(ValueError, match="already 2"):
        reminders.create("c", in_seconds=60)


# --- firing ---------------------------------------------------------------------


def test_firing_sends_an_interrupt_notice_with_the_text_and_forgets_the_reminder(sse):
    sid = db.create_session(title="voice")
    rem = reminders.create("Tea is ready", in_seconds=60, session_id=sid)
    nid = reminders.fire(rem["id"], now=reminders._due(rem) + timedelta(seconds=1))
    assert nid
    row = db.get_notifications()[0]
    assert (row["category"], row["tier"], row["title"], row["body"]) == (
        "reminders.due",
        "interrupt",
        "Timer",
        "Tea is ready",
    )
    assert row["link"] == {"kind": "session", "id": sid}
    assert [(e["category"], e["tier"], e["body"], e["notification_id"]) for e in sse.events] == [
        ("reminders.due", "interrupt", "Tea is ready", nid)
    ]
    assert reminders.pending() == []
    assert reminders.fire(rem["id"]) == ""  # at most once
    assert len(db.get_notifications()) == 1


def test_a_cancelled_reminder_does_not_fire(sse):
    rem = reminders.create("Never", in_seconds=60)
    reminders.cancel(rem["id"])
    assert reminders.fire(rem["id"]) == ""
    assert sse.events == [] and db.get_notifications() == []


def test_a_reminder_that_fires_long_after_its_time_is_labelled_late(sse):
    rem = reminders.create("Stand-up", in_seconds=60)
    reminders.fire(rem["id"], now=reminders._due(rem) + timedelta(minutes=40))
    assert sse.events[0]["title"] == "Late timer" and sse.events[0]["body"] == "Stand-up"


def test_a_reminder_from_an_incognito_session_is_kept_without_the_session(monkeypatch, sse):
    monkeypatch.setattr("core.incognito.is_incognito", lambda sid: sid == "secret")
    rem = reminders.create("Pick up the cake", in_seconds=60, session_id="secret")
    assert rem["session_id"] == ""
    assert reminders.fire(rem["id"])
    assert db.get_notifications()[0]["body"] == "Pick up the cake"


async def test_after_a_restart_waiting_reminders_are_armed_and_overdue_ones_fire_late(store, sse, monkeypatch):
    now = datetime.now(timezone.utc)
    store.write_text(
        json.dumps(
            [
                {"id": "rold001", "text": "Missed while down", "due_at": (now - timedelta(hours=1)).isoformat()},
                {"id": "rnew001", "text": "Still ahead", "due_at": (now + timedelta(hours=1)).isoformat()},
            ]
        )
    )
    monkeypatch.setattr(reminders, "CATCHUP_DELAY_S", 0.05)
    try:
        assert reminders.init_reminders() == 2
        jobs = {j.id: j for j in reminders._scheduler.get_jobs()}
        assert set(jobs) == {"rold001", "rnew001"}
        assert abs((jobs["rnew001"].next_run_time - (now + timedelta(hours=1))).total_seconds()) < 1
        for _ in range(100):
            if sse.events:
                break
            await asyncio.sleep(0.02)
        assert [(e["title"], e["body"]) for e in sse.events] == [("Late reminder", "Missed while down")]
        assert [r["id"] for r in reminders.pending()] == ["rnew001"]
    finally:
        reminders._scheduler.shutdown(wait=False)


async def test_a_new_reminder_is_armed_on_the_running_scheduler_and_fires_on_time(sse):
    try:
        rem = reminders.create("One second", in_seconds=1)
        assert [j.id for j in reminders._scheduler.get_jobs()] == [rem["id"]]
        for _ in range(150):
            if sse.events:
                break
            await asyncio.sleep(0.02)
        assert [(e["title"], e["body"]) for e in sse.events] == [("Timer", "One second")]
    finally:
        reminders._scheduler.shutdown(wait=False)


def test_reminders_are_not_cron_jobs(tmp_path, monkeypatch):
    """Their own file and scheduler: the cron list never shows one."""
    import core.extensions.scheduling as sched

    monkeypatch.setattr(sched, "CRON_PATH", tmp_path / "cron_jobs.json")
    reminders.create("Tea", in_seconds=60)
    assert sched.list_scheduled_jobs() == "No scheduled jobs."
    assert not (tmp_path / "cron_jobs.json").exists()


# --- the tool surface and the rules ---------------------------------------------


def test_the_tools_are_registered_and_set_reminder_is_always_in_view():
    from core.extensions import load_extensions
    from core.notices import CATEGORIES
    from core.tools.native import NATIVE_TOOLS
    from core.tools.registry import ToolRegistry

    reg = ToolRegistry()
    load_extensions(reg)
    for name in ("set_reminder", "list_reminders", "cancel_reminder"):
        assert reg.exists(name)
    assert "set_reminder" in NATIVE_TOOLS
    assert CATEGORIES["reminders.due"].tier == "interrupt"


def test_the_default_rules_send_timers_to_set_reminder():
    from pathlib import Path

    rules = (Path(__file__).parent.parent / "data" / "agent" / "RULES.md").read_text()
    line = next(ln for ln in rules.splitlines() if "set_reminder" in ln)
    assert "sleep" in line and "No other confirmation" in line


# --- REST -----------------------------------------------------------------------


async def test_rest_set_list_cancel():
    from api.routers import reminders as router_mod

    app = FastAPI()
    app.include_router(router_mod.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bad = await client.post("/api/reminders", json={"text": "x"})
        assert bad.status_code == 400 and "in_seconds" in bad.json()["detail"]

        made = await client.post("/api/reminders", json={"text": "Snoozed: tea", "in_seconds": 600})
        assert made.status_code == 200
        body = made.json()
        assert body["status"] == "created" and body["text"] == "Snoozed: tea" and 590 <= body["in_seconds"] <= 600

        listed = (await client.get("/api/reminders")).json()
        assert listed["count"] == 1 and listed["items"][0]["id"] == body["id"]

        assert (await client.delete(f"/api/reminders/{body['id']}")).json() == {"status": "cancelled", "id": body["id"]}
        assert (await client.delete(f"/api/reminders/{body['id']}")).status_code == 404
        assert (await client.get("/api/reminders")).json()["count"] == 0


def test_kind_defaults_and_choice():
    from core.extensions.scheduling import reminders as r

    assert r._kind("", 300) == "timer"
    assert r._kind(None, None) == "reminder"
    assert r._kind("reminder", 300) == "reminder"
    assert r._kind("TIMER", None) == "timer"
    assert r._kind("bogus", None) == "reminder"


def test_title_says_timer_or_reminder():
    from core.extensions.scheduling import reminders as r

    assert r._title("timer", False) == "Timer"
    assert r._title("timer", True) == "Late timer"
    assert r._title("reminder", False) == "Reminder"
    assert r._title("", True) == "Late reminder"


# --- time-zone words (plan v3 1.11) ----------------------------------------------

CHICAGO = ZoneInfo("America/Chicago")


@pytest.mark.parametrize(
    "at, zone, hour, minute",
    [
        ("7:30 pm central", "America/Chicago", 19, 30),
        ("7:30 PM CST", "America/Chicago", 19, 30),
        ("7:30pm CDT", "America/Chicago", 19, 30),
        ("19:30 America/Chicago", "America/Chicago", 19, 30),
        ("7:30 pm central time", "America/Chicago", 19, 30),
        ("7:30 pm Central Standard Time", "America/Chicago", 19, 30),
        ("9am eastern", "America/New_York", 9, 0),
        ("9 am EST", "America/New_York", 9, 0),
        ("6:15 pm pacific", "America/Los_Angeles", 18, 15),
        ("8:00 MST", "America/Denver", 8, 0),
        ("14:00 UTC", "UTC", 14, 0),
        ("14:00 GMT", "UTC", 14, 0),
        ("10:00 Europe/London", "Europe/London", 10, 0),
    ],
)
def test_a_clock_time_may_name_its_time_zone(at, zone, hour, minute):
    tz = ZoneInfo(zone)
    due = reminders.parse_when(None, at, NOW)
    shown = due.astimezone(tz)
    assert (shown.hour, shown.minute) == (hour, minute), at
    assert timedelta(0) < due - NOW <= timedelta(days=1), at


def test_a_zone_word_picks_the_next_time_that_clock_shows_it():
    # NOW is 12:00 in Chicago and 13:00 in New York.
    assert reminders.parse_when(None, "11:30 central", NOW) == datetime(2026, 12, 13, 11, 30, tzinfo=CHICAGO)
    assert reminders.parse_when(None, "12:30 pm CST", NOW) == datetime(2026, 12, 12, 12, 30, tzinfo=CHICAGO)
    assert reminders.parse_when(None, "12:30 pm eastern", NOW) == datetime(
        2026, 12, 13, 12, 30, tzinfo=ZoneInfo("America/New_York")
    )


def test_a_date_and_time_may_name_its_time_zone():
    due = reminders.parse_when(None, "2026-12-14 09:00 America/Chicago", NOW)
    assert due == datetime(2026, 12, 14, 9, 0, tzinfo=CHICAGO)
    assert reminders.parse_when(None, "2026-12-14 09:00 pacific", NOW) == datetime(
        2026, 12, 14, 17, 0, tzinfo=timezone.utc
    )
    # An explicit offset still wins.
    assert reminders.parse_when(None, "2026-12-14T09:00:00+00:00 UTC", NOW) == datetime(
        2026, 12, 14, 9, tzinfo=timezone.utc
    )


def test_cst_in_summer_means_chicago_time():
    july = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)  # 07:00 CDT
    due = reminders.parse_when(None, "7:30 pm CST", july)
    assert due == datetime(2026, 7, 1, 19, 30, tzinfo=CHICAGO)
    assert due.astimezone(timezone.utc).hour == 0  # CDT is UTC-5


def test_without_a_zone_word_the_server_zone_is_used_as_before():
    for text in ("9am", "9:30 PM", "07:15", "12 pm", "5:30 p.m.", "2026-12-14 09:00"):
        assert reminders.parse_when(None, text, NOW) == reminders.parse_when(None, text + " local", NOW), text
    due = reminders.parse_when(None, "2026-12-14 09:00", NOW)
    assert due == datetime(2026, 12, 14, 9, 0).astimezone(timezone.utc)


@pytest.mark.parametrize(
    "at, words",
    [
        ("7:30 pm America/Nowhere", "unknown time zone"),
        ("7:30 pm tokyo", "cannot read"),
        ("2020-01-01 09:00 central", "past"),
    ],
)
def test_a_bad_zone_says_why(at, words):
    with pytest.raises(ValueError, match=words):
        reminders.parse_when(None, at, NOW)


def test_set_reminder_with_a_zone_names_the_time_in_that_zone(store, monkeypatch):
    monkeypatch.setattr(reminders, "_now", lambda: NOW)
    out = reminders.set_reminder("Call grandma", at="7:30 pm eastern", _context={"session_id": ""})
    assert "7:30 PM EST" in out, out
    saved = json.loads(store.read_text())
    assert datetime.fromisoformat(saved[0]["due_at"]) == datetime(
        2026, 12, 12, 19, 30, tzinfo=ZoneInfo("America/New_York")
    )


def test_the_past_message_names_the_zone_that_was_given():
    with pytest.raises(ValueError, match=r"2026-12-12 13:00 EST, America/New_York\)"):
        reminders.parse_when(None, "2026-12-01 09:00 eastern", NOW)
    with pytest.raises(ValueError, match="local time"):
        reminders.parse_when(None, "2020-01-01 09:00", NOW)
