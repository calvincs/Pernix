"""Pernix — one-shot reminders and timers.

A reminder is a line of text and a time. When the time comes the user gets an
interrupt notice (category `reminders.due`) whose body is the text. No session
is opened and no model is called, so a timer costs nothing while it waits and
never holds a turn open: the agent sets it and answers at once.

They are kept apart from cron jobs on purpose: their own file
(data/reminders.json), their own ids (`r` + 6 hex), their own APScheduler
instance. Nothing in the cron code lists, saves or pauses them.

After a restart, a reminder whose time passed while the server was down still
fires, a few seconds after boot, with the title "Late reminder".
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.tools.atomic import atomic_write

logger = logging.getLogger("pernix.ext.reminders")

REMINDERS_PATH = Path("data/reminders.json")
CATEGORY = "reminders.due"

MAX_TEXT = 500
MAX_PENDING = 200
MAX_AHEAD = timedelta(days=366 * 2)
# A reminder that fires this long after its time says so.
LATE_AFTER_S = 120
# Overdue reminders found at startup wait this long, so clients that listen on
# /api/notifications/events have reconnected before the notice is sent.
CATCHUP_DELAY_S = 20

_scheduler = None
_init_lock = threading.Lock()
_store_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _read() -> list[dict]:
    if not REMINDERS_PATH.exists():
        return []
    try:
        data = json.loads(REMINDERS_PATH.read_text())
        return [r for r in data if isinstance(r, dict) and r.get("id") and r.get("due_at")]
    except Exception as e:
        logger.warning("Could not read %s: %s", REMINDERS_PATH, e)
        return []


def _write(items: list[dict]) -> None:
    REMINDERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(REMINDERS_PATH, json.dumps(items, indent=2))


def _due(rem: dict) -> datetime:
    return datetime.fromisoformat(rem["due_at"])


def pending() -> list[dict]:
    """Reminders that have not fired yet, soonest first."""
    with _store_lock:
        return sorted(_read(), key=lambda r: r["due_at"])


def _take(rid: str) -> dict | None:
    """Remove and return one reminder. The caller that gets it owns the firing."""
    with _store_lock:
        items = _read()
        for i, rem in enumerate(items):
            if rem["id"] == rid:
                del items[i]
                _write(items)
                return rem
    return None


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([ap])\.?m?\.?$|^(\d{1,2}):(\d{2})(?::\d{2})?$", re.I)

# Time-zone words a person says after a clock time. A US zone name means the
# zone, standard or daylight: "7:30 pm CST" in July is read as Chicago time.
_ZONE_WORDS = {
    "eastern": "America/New_York",
    "et": "America/New_York",
    "est": "America/New_York",
    "edt": "America/New_York",
    "central": "America/Chicago",
    "ct": "America/Chicago",
    "cst": "America/Chicago",
    "cdt": "America/Chicago",
    "mountain": "America/Denver",
    "mt": "America/Denver",
    "mst": "America/Denver",
    "mdt": "America/Denver",
    "pacific": "America/Los_Angeles",
    "pt": "America/Los_Angeles",
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "alaska": "America/Anchorage",
    "akst": "America/Anchorage",
    "akdt": "America/Anchorage",
    "hawaii": "Pacific/Honolulu",
    "hst": "Pacific/Honolulu",
    "utc": "UTC",
    "gmt": "UTC",
}
# A trailing zone: a word ("central", "CST") or an IANA name
# ("America/Chicago"), optionally followed by "time" / "standard time".
_ZONE_TAIL_RE = re.compile(
    r"^(?P<head>.*?)[\s,]+(?:in\s+)?\(?(?P<zone>[A-Za-z][A-Za-z_]*(?:/[A-Za-z0-9_+\-]+)*)\)?"
    r"(?:\s+(?:standard\s+|daylight\s+)?time)?\.?$",
    re.I,
)


def _split_zone(at: str) -> tuple[str, tzinfo | None]:
    """Split a trailing time-zone word off `at`. Returns (rest, zone); zone is
    None when there is none (the server's local zone applies). A trailing word
    that is not a zone ("9 am") is left alone. Raises ValueError for an IANA
    name that does not exist."""
    m = _ZONE_TAIL_RE.match(at)
    if not m:
        return at, None
    word = m.group("zone")
    if word.lower() == "local":
        return m.group("head").strip(), None
    name = _ZONE_WORDS.get(word.lower())
    if name is None and "/" not in word:
        return at, None
    try:
        return m.group("head").strip(), ZoneInfo(name or word)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone {word!r}: use e.g. 'central', 'CST' or 'America/Chicago'") from None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_when(in_seconds=None, at: str = "", now: datetime | None = None) -> datetime:
    """The UTC time a reminder is due. Raises ValueError with a message the
    model can act on.

    `in_seconds`: a delay from now. `at`: a local clock time ("9:00", "9am",
    "5:30 pm": the next time the clock shows it) or a local date and time
    ("2026-12-14 09:00", ISO 8601; an offset is honoured when given). Either
    may end with a time-zone word ("7:30 pm central", "9am CST",
    "2026-12-14 09:00 America/Chicago"); without one, the server's local zone
    (the household's TZ) is used.
    """
    now = now or _now()
    has_delay = in_seconds not in (None, "", 0, "0")
    at = (at or "").strip()
    if has_delay and at:
        raise ValueError("give in_seconds or at, not both")
    if has_delay:
        try:
            delay = float(in_seconds)
        except (TypeError, ValueError):
            raise ValueError("in_seconds must be a number of seconds") from None
        if delay < 1:
            raise ValueError("in_seconds must be at least 1")
        due = now + timedelta(seconds=delay)
    elif at:
        # zone None = server local time: astimezone(None) is the system zone.
        at, zone = _split_zone(at)
        local_now = now.astimezone(zone)
        m = _CLOCK_RE.match(at)
        if m:
            if m.group(3):
                hour, minute = int(m.group(1)), int(m.group(2) or 0)
                if not 1 <= hour <= 12:
                    raise ValueError(f"cannot read the time {at!r}")
                hour = hour % 12 + (12 if m.group(3).lower() == "p" else 0)
            else:
                hour, minute = int(m.group(4)), int(m.group(5))
            if hour > 23 or minute > 59:
                raise ValueError(f"cannot read the time {at!r}")
            # Naive local wall time, then .astimezone(): the offset is the one
            # in force on that day, so a time across a DST change is right.
            wall = local_now.replace(tzinfo=None, hour=hour, minute=minute, second=0, microsecond=0)
            if _localize(wall, zone) <= local_now:
                wall += timedelta(days=1)
            due = _localize(wall, zone).astimezone(timezone.utc)
        else:
            try:
                parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(
                    f"cannot read the time {at!r}: use 'HH:MM', '9am', or 'YYYY-MM-DD HH:MM' (local time), "
                    "optionally followed by a time zone such as 'central', 'CST' or 'America/Chicago'"
                ) from None
            if parsed.tzinfo is None:
                parsed = _localize(parsed, zone)  # naive = the zone given, else server local time
            due = parsed.astimezone(timezone.utc)
            if due <= now:
                where = "local time" if zone is None else f"{local_now.tzname()}, {zone}"
                raise ValueError(f"{at} is in the past (now is {local_now.strftime('%Y-%m-%d %H:%M')} {where})")
    else:
        raise ValueError("give in_seconds (a delay) or at (a local time)")
    if due - now > MAX_AHEAD:
        raise ValueError("that is more than two years ahead")
    return due


def _localize(wall: datetime, zone: tzinfo | None) -> datetime:
    """A naive wall time in `zone`, or in the server's local zone when None."""
    return wall.astimezone() if zone is None else wall.replace(tzinfo=zone)


def _span(seconds: float) -> str:
    seconds = int(round(abs(seconds)))
    if seconds < 90:
        return f"{seconds} second{'s' if seconds != 1 else ''}"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} minutes"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} hours"
    days, hours = divmod(hours, 24)
    return f"{days} days {hours} h" if hours else f"{days} days"


def _local(due: datetime, now: datetime | None = None) -> str:
    """'3:05 PM' today, 'Mon Dec 14, 9:00 AM' any other day (server local time)."""
    local = due.astimezone()
    clock = local.strftime("%I:%M %p").lstrip("0")
    if local.date() == (now or _now()).astimezone().date():
        return f"{clock} today"
    return f"{local.strftime('%a %b')} {local.day}, {clock}"


def describe(rem: dict, now: datetime | None = None) -> dict:
    """A reminder as the API returns it."""
    now = now or _now()
    due = _due(rem)
    return {
        "id": rem["id"],
        "text": rem.get("text", ""),
        "kind": rem.get("kind", "reminder"),
        "due_at": rem["due_at"],
        "due_local": _local(due, now),
        "in_seconds": max(0, int((due - now).total_seconds())),
        "created_at": rem.get("created_at", ""),
        "session_id": rem.get("session_id", ""),
    }


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


def _get_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    with _init_lock:
        if _scheduler is not None:
            return _scheduler
        try:
            from apscheduler.schedulers.asyncio import AsyncIOScheduler

            sched = AsyncIOScheduler(timezone="UTC")
            sched.start()
            _scheduler = sched
        except ImportError:
            logger.warning("APScheduler not installed, reminders will not fire")
        except RuntimeError as e:
            logger.warning("Reminder scheduler init failed (no event loop): %s", e)
    return _scheduler


def _arm(rem: dict, run_at: datetime | None = None) -> bool:
    sched = _get_scheduler()
    if not sched:
        return False
    from apscheduler.triggers.date import DateTrigger

    sched.add_job(
        _fire,
        trigger=DateTrigger(run_date=run_at or _due(rem)),
        id=rem["id"],
        replace_existing=True,
        misfire_grace_time=None,  # however late the loop gets to it, it fires
        kwargs={"rid": rem["id"]},
    )
    return True


def init_reminders() -> int:
    """Start the scheduler on the main event loop and arm every saved reminder.
    Overdue ones fire CATCHUP_DELAY_S from now. Returns how many were armed."""
    if not _get_scheduler():
        return 0
    now = _now()
    armed = late = 0
    for rem in pending():
        try:
            overdue = _due(rem) <= now
            if _arm(rem, now + timedelta(seconds=CATCHUP_DELAY_S) if overdue else None):
                armed += 1
                late += overdue
        except Exception as e:
            logger.warning("Could not arm reminder %s: %s", rem.get("id"), e)
    if armed:
        logger.info("Reminders armed: %d (%d overdue, firing late)", armed, late)
    return armed


def _title(kind: str, late: bool) -> str:
    """The notice title. Devices read it: a title with 'timer' rings harder than a reminder."""
    word = "timer" if kind == "timer" else "reminder"
    return f"Late {word}" if late else word.capitalize()


async def _fire(rid: str) -> str:
    """APScheduler entry point (runs on the event loop)."""
    return fire(rid)


def fire(rid: str, now: datetime | None = None) -> str:
    """Send the notice for one reminder and forget it. Returns the notice id,
    or "" when the reminder was cancelled first. Never calls a model."""
    rem = _take(rid)
    if not rem:
        return ""
    now = now or _now()
    late_s = (now - _due(rem)).total_seconds()
    late = late_s > LATE_AFTER_S
    text = rem.get("text", "")
    from core import notices

    session_id = rem.get("session_id", "")
    nid = notices.notify(
        CATEGORY,
        _title(rem.get("kind", "reminder"), late),
        text,
        session_id=session_id,
        subject=rid,
        link={"kind": "session", "id": session_id} if session_id else None,
    )
    logger.info("Reminder %s fired%s -> notice %s", rid, f" {int(late_s)}s late" if late else "", nid or "(none)")
    return nid


# ---------------------------------------------------------------------------
# Operations (shared by the tools and the REST endpoints)
# ---------------------------------------------------------------------------


KINDS = ("timer", "reminder")


def _kind(kind, in_seconds) -> str:
    """'timer' (rings hard until stopped) or 'reminder' (a gentler alert). The model may choose;
    when it does not, a delay is a timer and a clock time is a reminder."""
    kind = str(kind or "").strip().lower()
    if kind in KINDS:
        return kind
    return "timer" if in_seconds not in (None, "", 0, "0") else "reminder"


def create(text: str, in_seconds=None, at: str = "", session_id: str = "", kind: str = "") -> dict:
    """Save and arm a reminder. Raises ValueError on bad input."""
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("text is required: what the reminder should say")
    if len(text) > MAX_TEXT:
        raise ValueError(f"text is too long (max {MAX_TEXT} characters)")
    now = _now()
    due = parse_when(in_seconds, at, now)
    if session_id:
        # An incognito session leaves no trace of itself; the reminder is the
        # one thing the user asked to keep, so it is kept without the session.
        from core import incognito

        if incognito.is_incognito(session_id):
            session_id = ""
    rem = {
        "id": "r" + secrets.token_hex(3),
        "text": text,
        "kind": _kind(kind, in_seconds),
        "due_at": due.isoformat(),
        "created_at": now.isoformat(),
        "session_id": session_id or "",
    }
    with _store_lock:
        items = _read()
        if len(items) >= MAX_PENDING:
            raise ValueError(f"there are already {MAX_PENDING} reminders waiting; cancel some first")
        items.append(rem)
        _write(items)
    if not _arm(rem):
        logger.warning("Reminder %s saved but not armed (no scheduler); it fires after the next start", rem["id"])
    return rem


def cancel(ref: str) -> list[dict]:
    """Cancel by id, or by words from the text when exactly one matches.
    Returns the cancelled reminder in a list, [] when none matches, or the
    several candidates (nothing cancelled) when the words are ambiguous."""
    ref = (ref or "").strip()
    if not ref:
        return []
    with _store_lock:
        items = _read()
        hits = [r for r in items if r["id"] == ref]
        if not hits:
            needle = ref.lower()
            hits = [r for r in items if needle in r.get("text", "").lower()]
            if len(hits) > 1:
                return hits
        if not hits:
            return []
        rem = _take(hits[0]["id"])
    if rem and _scheduler:
        try:
            _scheduler.remove_job(rem["id"])
        except Exception:
            pass
    return [rem] if rem else []


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def set_reminder(text: str = "", in_seconds=None, at: str = "", kind: str = "", _context: dict | None = None) -> str:
    """Set a one-shot reminder or timer."""
    try:
        rem = create(text, in_seconds, at, session_id=(_context or {}).get("session_id", ""), kind=kind)
    except ValueError as e:
        return f"Error: {e}"
    now = _now()
    due = _due(rem)
    when = _local(due, now)
    zone = _split_zone((at or "").strip())[1]
    if zone is not None:
        named = due.astimezone(zone)
        when += f" household time ({named.strftime('%I:%M %p').lstrip('0')} {named.tzname()})"
    return (
        f'{rem["kind"].capitalize()} set (id {rem["id"]}): "{rem["text"]}" at {when}, '
        f"in {_span((due - now).total_seconds())}. It alerts the user by itself at that time. "
        "Do not wait, sleep or check on it: tell the user what is set and for when, now."
    )


def list_reminders(_context: dict | None = None) -> str:
    """List reminders that have not fired yet."""
    items = pending()
    if not items:
        return "No reminders are waiting."
    now = _now()
    return "\n".join(
        f'- {r["id"]}: {r.get("kind", "reminder")} "{r.get("text", "")}" at {_local(_due(r), now)} '
        f"(in {_span((_due(r) - now).total_seconds())})"
        for r in items
    )


def cancel_reminder(id: str = "", _context: dict | None = None) -> str:  # noqa: A002 - the tool's parameter name
    """Cancel a reminder by id or by words from its text."""
    hits = cancel(id)
    if not hits:
        return f"No waiting reminder matches {id!r}. Use list_reminders to see them."
    if len(hits) > 1:
        return "Several reminders match; cancel one by id:\n" + "\n".join(
            f'- {r["id"]}: "{r.get("text", "")}"' for r in hits
        )
    return f'Reminder {hits[0]["id"]} cancelled: "{hits[0].get("text", "")}"'


def register(reg) -> None:
    common = {"category": "scheduling", "source": "extension", "timeout": 15, "safety_level": "safe"}
    tags = ["reminder", "remind", "timer", "alarm", "countdown", "wake", "alert", "later", "minutes"]

    reg.register(
        name="set_reminder",
        func=set_reminder,
        description=(
            "Set a timer, alarm or reminder: at the given time the user is alerted with `text` (on screen "
            "and spoken on voice devices). Returns at once, so use it for every 'set a timer', 'remind me', "
            "'wake me', 'tell me in N minutes' request. NEVER wait with sleep. No confirmation is needed. "
            "Give in_seconds for a delay, or at for a clock time. Set kind: 'timer' rings loudly and "
            "keeps ringing until stopped (cooking, countdowns, 'wake me'); 'reminder' is a gentler alert "
            "(appointments, things to do). Use your judgment; if it is truly unclear, ask the user."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "What to tell the user when it is due, e.g. 'Your 10 minute timer is done' "
                    "or 'Dentist appointment at 9'",
                },
                "kind": {
                    "type": "string",
                    "enum": ["timer", "reminder"],
                    "description": "timer = loud, repeats until stopped; reminder = gentle. Default: timer "
                    "for in_seconds, reminder for at",
                },
                "in_seconds": {"type": "number", "description": "Delay from now in seconds (5 minutes = 300)"},
                "at": {
                    "type": "string",
                    "description": "Local time instead of a delay: 'HH:MM' or '9am' (the next time the clock "
                    "shows it), or 'YYYY-MM-DD HH:MM' for a given day. Household time by default; add a "
                    "zone only when the user names one: '7:30 pm central', '9am PST', '10:00 America/New_York'",
                },
            },
            "required": ["text"],
        },
        tags=tags + ["set", "add", "create"],
        parallel_safe=False,
        **common,
    )
    reg.register(
        name="list_reminders",
        func=list_reminders,
        description="List the timers and reminders that have not gone off yet, with their ids and times.",
        parameters={"type": "object", "properties": {}},
        tags=tags + ["list", "show"],
        parallel_safe=True,
        **common,
    )
    reg.register(
        name="cancel_reminder",
        func=cancel_reminder,
        description="Cancel a waiting timer or reminder by its id (from list_reminders) or by words from its text.",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Reminder id, or words from its text"}},
            "required": ["id"],
        },
        tags=tags + ["cancel", "remove", "delete", "stop"],
        parallel_safe=False,
        **common,
    )
