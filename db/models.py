import json

"""Pernix — Database query helpers organized by table."""

import logging
import re
import sqlite3
import uuid
from bisect import bisect_right
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from db.database import connect_sessions

logger = logging.getLogger("pernix.db")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(length: int = 12) -> str:
    return uuid.uuid4().hex[:length]


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


def create_session(
    title: str = "New session",
    system_prompt: str = "",
    session_type: str = "normal",
    parent_session_id: str | None = None,
    space_id: str | None = None,
    incognito: bool = False,
) -> str:
    """Create a new session. Returns session ID.

    `incognito` starts an incognito session. A session created under an
    incognito parent is incognito whatever the caller passed: the mark is
    read from the parent row here, in the one place every session is made,
    so no spawn path can forget it.
    """
    sid = _new_id()
    now = _now()
    with connect_sessions() as conn:
        incognito_root = None
        if parent_session_id:
            parent = conn.execute("SELECT incognito_root FROM sessions WHERE id = ?", (parent_session_id,)).fetchone()
            incognito_root = (parent["incognito_root"] if parent else None) or None
        if incognito and not incognito_root:
            incognito_root = sid
        conn.execute(
            """INSERT INTO sessions (id, title, system_prompt, session_type,
               parent_session_id, space_id, incognito_root, state, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)""",
            (sid, title, system_prompt, session_type, parent_session_id, space_id, incognito_root, now, now),
        )
    return sid


# A session that is not incognito, as a WHERE condition. Every query that
# picks sessions or messages for anything other than the session's own page
# carries it: background work, search and other sessions' tools must not see
# an incognito session. `{p}` is the sessions table alias with its dot.
def sql_not_incognito(prefix: str = "") -> str:
    return f"{prefix}incognito_root IS NULL"


def incognito_root_of(session_id: str) -> str | None:
    """The incognito root this session belongs to, or None."""
    if not session_id:
        return None
    with connect_sessions() as conn:
        row = conn.execute("SELECT incognito_root FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return (row["incognito_root"] if row else None) or None


def get_session(session_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None


def list_sessions(limit: int = 50, offset: int = 0) -> list[dict]:
    """Recent sessions, for tools and background work. Never an incognito
    session: only the sidebar lists those (list_sessions_enriched)."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE incognito_root IS NULL ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [dict(r) for r in rows]


# The session types the sidebar's legend names, and the only values
# `exclude_types` accepts. They are the `session_type` column's own words, not
# a title heuristic: the old `title LIKE 'Cron: %'` sweep deleted a chat
# somebody had renamed and never saw a cron session titled anything else
# (see list_cron_sessions_before), and a filter that hides the wrong rows is
# worse than one that hides none.
SESSION_TYPE_NAMES = ("normal", "worker", "cron", "rlm", "snooze")


def _exclude_types_sql(exclude_types: Iterable[str] | None, prefix: str = "") -> tuple[str, list[str]]:
    """A WHERE condition that leaves whole session types out, and its params.

    Unknown names are dropped rather than rejected, so a client that has
    learned a type this build never heard of degrades to showing it instead
    of erroring on every list request.

    COALESCE is what makes 'normal' mean what a reader expects. The column
    has defaulted to 'normal' for a long time, but rows written before that
    default hold NULL, and an untyped session IS an ordinary chat — without
    the COALESCE, excluding 'normal' would leave exactly the oldest chats on
    screen.
    """
    names = [t for t in dict.fromkeys(exclude_types or ()) if t in SESSION_TYPE_NAMES]
    if not names:
        return "", []
    holes = ",".join("?" * len(names))
    return f"COALESCE({prefix}session_type, 'normal') NOT IN ({holes})", names


def count_sessions(*, archived: bool | None = False, exclude_types: Iterable[str] | None = None) -> int:
    """How many sessions exist — what the sidebar's page is a slice of.
    Without it the list could only say "showing the most recent N" and leave
    the reader to guess whether anything was behind it.

    ``archived`` selects which population is being counted: False (default)
    the live ones, True the archived ones, None every row. The default is
    False rather than None because every caller counting "the sessions"
    means the ones the list is showing, and an archived session is exactly
    the one that has left it.

    ``exclude_types`` narrows it the same way the listing is narrowed, so
    ``total`` and ``has_more`` count the population the caller is actually
    being shown rather than one it has asked the server to leave out.
    """
    conds: list[str] = []
    if archived is True:
        conds.append("archived_at IS NOT NULL")
    elif archived is False:
        conds.append("archived_at IS NULL")
    ex_sql, params = _exclude_types_sql(exclude_types)
    if ex_sql:
        conds.append(ex_sql)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    with connect_sessions() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS c FROM sessions{where}", params).fetchone()
        return int(row["c"]) if row else 0


# One page of the sidebar, enriched for exactly the ids on it.
#
# This used to be a single statement that LEFT JOINed three derived tables:
# a GROUP BY over every user/assistant message, a GROUP BY over the whole of
# token_usage, and a ROW_NUMBER() window over EVERY user message in the
# database — all of it computed before the outer LIMIT could be applied.
# EXPLAIN QUERY PLAN showed three MATERIALIZE steps ahead of `SCAN s`, so
# `LIMIT 25` and `LIMIT 500` cost the same, and the cost tracked total
# history rather than page size: 17,402 messages -> 56 ms, 107,402 -> 245 ms
# with the page held at 50. On a 1,622-session / 116,410-message fixture the
# window alone measured 103.6 ms, and once any space existed the whole thing
# ran twice.
#
# Correlated subqueries against a fixed id list do the same work through
# `idx_messages_session_role` and `idx_token_usage_session`, per row, for the
# rows actually being returned. `first_message` reads one row rather than
# ranking every user message: messages.id is INTEGER PRIMARY KEY, so
# ORDER BY id inside a (session_id, role) index prefix is index order.
_ENRICH_SQL = """SELECT
    s.*,
    (SELECT COUNT(*) FROM messages m
      WHERE m.session_id = s.id AND m.role IN ('user', 'assistant')) AS message_count,
    (SELECT COALESCE(SUM(t.total_tokens), 0) FROM token_usage t
      WHERE t.session_id = s.id) AS total_tokens,
    (SELECT COALESCE(SUM(COALESCE(t.cost_estimate, 0)), 0) FROM token_usage t
      WHERE t.session_id = s.id) AS total_cost,
    (SELECT substr(m.content, 1, 200) FROM messages m
      WHERE m.session_id = s.id AND m.role = 'user'
      ORDER BY m.id LIMIT 1) AS first_message
FROM sessions s
WHERE s.id IN ({placeholders})"""

# SQLite takes 32,766 bound parameters, but a page that large is a sign of a
# caller asking for the whole table; chunking keeps the statement small and
# the plan stable whatever the page size.
_ENRICH_CHUNK = 400

# How many space sessions one response will carry back past the recency
# window. The union exists so a space group never loses members to the LIMIT,
# and it had no LIMIT of its own at all: 900 live space sessions made every
# ten-second poll 1,302 items and 1.1 MB per visible tab. It follows the
# caller's page instead — a client asking for more rows gets more space rows
# with them — with a floor at the web client's own page size so no install
# that fits in one page sees any change. `space_counts` on the API response
# carries the true membership either way, so a capped group still knows how
# big it is.
SPACE_UNION_FLOOR = 500


def _enrich_session_ids(conn, ids: list[str]) -> list[dict]:
    """Enrich exactly these session ids, returned in the order given."""
    if not ids:
        return []
    found: dict[str, dict] = {}
    for start in range(0, len(ids), _ENRICH_CHUNK):
        chunk = ids[start : start + _ENRICH_CHUNK]
        sql = _ENRICH_SQL.format(placeholders=",".join("?" * len(chunk)))
        for row in conn.execute(sql, chunk):
            found[row["id"]] = dict(row)
    return [found[i] for i in ids if i in found]


def list_sessions_enriched(
    limit: int = 50,
    offset: int = 0,
    *,
    archived: bool = False,
    exclude_types: Iterable[str] | None = None,
    include_incognito: bool = False,
) -> list[dict]:
    """List sessions with message_count, total_tokens, and first_message.

    ``include_incognito`` is False unless the caller is the user's own
    sidebar. Every other caller (an agent tool, background work) gets a list
    in which incognito sessions do not exist.

    Candidate ids first, enrichment second. The page is chosen by one
    indexed query over `sessions` alone — no aggregate touches a message
    until the rows are known — and the enrichment then runs against that
    fixed id list. Unrelated and archived history no longer costs anything:
    measured at 1,622 sessions / ~116,000 messages, a 25-row page went from
    150.9 ms to 0.44 ms with no space configured, and from 307.9 ms to
    9.3 ms with a 900-session space unioned back in.

    Space sessions are long-lived by contract: any that fall outside the
    recency window are unioned back in, so the sidebar's space groups never
    lose members to the LIMIT no matter how stale they get. That union is now
    an id query too, and its ids join the page's for a SINGLE enrichment pass
    — the aggregates used to be computed twice per refresh in full.
    `SPACE_UNION_FLOOR` bounds how far past the window it will reach; the
    route reports per-space counts alongside, so a group that is paged is
    still a group that knows its own size.

    ``archived`` picks the population: False (default) the live list, True
    the archived one. Archiving is precisely how a session leaves the
    sidebar and its space group, so the never-roll-off union is skipped for
    the archived page — an archived space session belongs in the Archived
    group, not back in the space it was pulled out of.

    ``exclude_types`` drops whole session types in SQL, BEFORE the LIMIT.
    That is the whole point of it: a box whose 500 newest rows were 277 synthetic
    self-checks was spending more than half of every page on sessions the
    user had already told the legend to hide, and the chats they were looking
    for sat behind a "load older" button. Filtering after the page has been
    cut only makes the page shorter. The space union takes the same clause,
    or an excluded type would walk straight back in through it.
    """
    conds = ["s.archived_at IS NOT NULL" if archived else "s.archived_at IS NULL"]
    if not include_incognito:
        conds.append(sql_not_incognito("s."))
    ex_sql, ex_params = _exclude_types_sql(exclude_types, "s.")
    if ex_sql:
        conds.append(ex_sql)
    where = "WHERE " + " AND ".join(conds) + " "
    with connect_sessions() as conn:
        ordered = [
            r["id"]
            for r in conn.execute(
                "SELECT s.id FROM sessions s " + where + "ORDER BY s.updated_at DESC LIMIT ? OFFSET ?",
                (*ex_params, limit, offset),
            )
        ]
        # With no spaces configured the union can only return ids the page
        # already has, so it is not asked for at all.
        if not archived and conn.execute("SELECT 1 FROM spaces LIMIT 1").fetchone():
            union_where = "WHERE s.space_id IS NOT NULL AND s.archived_at IS NULL "
            if ex_sql:
                union_where += "AND " + ex_sql + " "
            seen = set(ordered)
            for r in conn.execute(
                "SELECT s.id FROM sessions s " + union_where + "ORDER BY s.updated_at DESC LIMIT ?",
                (*ex_params, max(limit, SPACE_UNION_FLOOR)),
            ):
                if r["id"] not in seen:
                    seen.add(r["id"])
                    ordered.append(r["id"])
        return _enrich_session_ids(conn, ordered)


def count_live_sessions_by_space() -> dict[str, int]:
    """How many live sessions each space holds — the group's true size.

    The sidebar's space groups are rendered from whatever rows the response
    carries, and the space union is bounded now, so the count has to travel
    separately or a paged group would silently under-report itself. One
    GROUP BY over `sessions` through `idx_sessions_space`; no message is
    touched.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT space_id, COUNT(*) AS c FROM sessions "
            "WHERE space_id IS NOT NULL AND archived_at IS NULL GROUP BY space_id"
        ).fetchall()
        return {r["space_id"]: int(r["c"]) for r in rows}


def count_sessions_by_type() -> dict[str, int]:
    """How many live sessions there are of each type — the legend's numbers.

    Deliberately NOT narrowed by ``exclude_types``: the legend has to keep
    naming what it is hiding. A count that fell to zero the moment a type was
    filtered out would erase the only control that turns it back on, and the
    user would be left with a dot they could no longer read.

    Archived sessions are out for the same reason they are out of the list —
    the legend is a key to what is on screen, and the archive has its own
    entry with its own count. One GROUP BY over ``sessions``, which is the
    same shape and cost as the COUNT(*) beside it.

    The five known names are always present, at 0 if nothing wears them. A
    type this build does not know about is reported under its own name
    rather than folded into 'normal': it is a real population, and calling
    it an ordinary chat would be a lie the client cannot check.
    """
    out = dict.fromkeys(SESSION_TYPE_NAMES, 0)
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT COALESCE(session_type, 'normal') AS t, COUNT(*) AS c "
            "FROM sessions WHERE archived_at IS NULL GROUP BY t"
        ).fetchall()
    for r in rows:
        out[r["t"]] = out.get(r["t"], 0) + int(r["c"])
    return out


# Everything older than the cutoff, bucketed by the first rule that spares it.
# One statement over the whole table: the purge used to read the 1,000 most
# recently updated rows and filter those, which made the OLDEST sessions — the
# only ones a bulk purge is for — the ones it could not see, and widened the
# blind spot by one row per new session.
#
# The message count is computed inside the CASE so the correlated subquery
# runs only for rows that are actually candidates; SQLite evaluates CASE
# branches lazily, so a table full of pinned and typed sessions costs one
# scan, not one scan plus a COUNT per row.
_PURGE_CANDIDATES_SQL = """SELECT
    s.id,
    s.title,
    COALESCE(s.session_type, 'normal') AS session_type,
    s.updated_at,
    CASE
        WHEN COALESCE(s.session_type, 'normal') != 'normal' THEN 'other_types'
        WHEN COALESCE(s.pinned, 0) != 0 THEN 'pinned'
        WHEN s.space_id IS NOT NULL THEN 'in_space'
        ELSE ''
    END AS spared_by,
    CASE
        WHEN COALESCE(s.session_type, 'normal') = 'normal'
             AND COALESCE(s.pinned, 0) = 0
             AND s.space_id IS NULL
        THEN (SELECT COUNT(*) FROM messages m
              WHERE m.session_id = s.id AND m.role IN ('user', 'assistant'))
        ELSE 0
    END AS message_count
FROM sessions s
WHERE s.updated_at < ?
ORDER BY s.updated_at DESC
"""


def list_purge_candidates(cutoff_iso: str) -> dict:
    """What the bulk purge may delete, and what it deliberately spared.

    A candidate is an ordinary user chat gone stale: ``session_type =
    'normal'``, not pinned, not in a space, ``updated_at`` before the cutoff.
    Everything else older than the cutoff is counted under the FIRST rule
    that spares it — other_types, then pinned, then in_space — so the buckets
    partition the excluded rows and can be shown to a user as a sentence
    rather than three overlapping numbers.

    The three rules exist for three different reasons. Worker, cron,
    rlm and snooze sessions each have their own horizon in core/retention.py,
    tuned to what that machinery needs to keep; a blanket age sweep deleted
    them out from under it. Pinning is the user saying "keep this" and had no
    effect here at all. Space sessions are long-lived by contract (v33) and
    leave only by explicit delete or their space's cascade.

    Returns ``{"candidates": [{id, title, session_type, updated_at,
    message_count}, ...] newest first, "skipped": {"pinned": n, "in_space":
    n, "other_types": n}}``.
    """
    candidates: list[dict] = []
    skipped = {"pinned": 0, "in_space": 0, "other_types": 0}
    with connect_sessions() as conn:
        for r in conn.execute(_PURGE_CANDIDATES_SQL, (cutoff_iso,)):
            spared_by = r["spared_by"]
            if spared_by:
                skipped[spared_by] += 1
                continue
            candidates.append(
                {
                    "id": r["id"],
                    "title": r["title"],
                    "session_type": r["session_type"],
                    "updated_at": r["updated_at"],
                    "message_count": int(r["message_count"] or 0),
                }
            )
    return {"candidates": candidates, "skipped": skipped}


# ---------------------------------------------------------------------------
# Archive (migration v34)
#
# Both selectors are ONE statement over the whole table. The pruners that
# walked list_sessions(500) could not see the oldest rows — exactly the ones
# an age sweep is for — and an archive sweep has the same shape and would
# have inherited the same blind spot.
# ---------------------------------------------------------------------------


def list_idle_sessions_to_archive(cutoff_iso: str, space_id: str | None = None) -> list[dict]:
    """Ordinary chats idle since before the cutoff and not already archived.

    'normal' only: worker, cron, rlm and snooze sessions are
    machinery with their own horizon in core/retention.py, and archiving
    them would only hide residue that is due to be deleted anyway. Pinned is
    the user saying keep this in front of me, so it is exempt here for the
    same reason it is exempt from the purge.

    Space sessions ARE included. A space is a grouping, not a promise of
    permanent visibility: the v33 rule that keeps them out of every DELETE
    sweep is about never losing the transcript, and archiving loses nothing.

    ``space_id`` narrows the sweep to one space ("Archive idle sessions…"
    on a space header); None sweeps the whole table.
    """
    sql = """SELECT s.id, s.title, s.updated_at, s.space_id
             FROM sessions s
             WHERE COALESCE(s.session_type, 'normal') = 'normal'
               AND s.archived_at IS NULL
               AND s.incognito_root IS NULL
               AND COALESCE(s.pinned, 0) = 0
               AND s.updated_at < ?"""
    params: list = [cutoff_iso]
    if space_id:
        sql += " AND s.space_id = ?"
        params.append(space_id)
    sql += " ORDER BY s.updated_at ASC"
    with connect_sessions() as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def list_archived_sessions_before(cutoff_iso: str) -> list[dict]:
    """Sessions archived before the cutoff — the hard-delete sweep's input.

    Any session type: once a row carries an archived_at it is in the
    archive, and the archive has one horizon rather than six.
    """
    with connect_sessions() as conn:
        return [
            dict(r)
            for r in conn.execute(
                """SELECT s.id, s.title, s.updated_at, s.space_id, s.archived_at
                   FROM sessions s
                   WHERE s.archived_at IS NOT NULL AND s.archived_at < ?
                   ORDER BY s.archived_at ASC""",
                (cutoff_iso,),
            )
        ]


def update_session(session_id: str, **kwargs) -> None:
    """Update session fields. Only known columns are set."""
    allowed = {
        "title",
        "subtitle",
        "system_prompt",
        "session_type",
        "parent_session_id",
        "state",
        "state_v2",
        "watched_worker_ids",
        "model_override",
        "worker_kind",
        "worker_run",
    }
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [session_id]
    with connect_sessions() as conn:
        conn.execute(f"UPDATE sessions SET {cols} WHERE id = ?", vals)


def touch_session(session_id: str) -> None:
    """Bump only updated_at — for writers (e.g. journal notices) that add
    content outside add_message's chat path, so recency ordering and
    retention windows see the session as live."""
    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id))


_UNSET = object()


def set_session_meta(
    session_id: str,
    *,
    title: str | None = None,
    pinned: bool | None = None,
    space_id: object = _UNSET,
    archived: bool | None = None,
) -> None:
    """Set user-facing session metadata WITHOUT bumping updated_at —
    renaming, pinning, moving a session between spaces or archiving it must
    not change its recency ordering. space_id accepts None (remove from
    space); omit the argument to leave membership untouched.

    ``archived`` is the same contract one level up: True stamps
    ``archived_at`` with now, False clears it. Recency is what the idle
    horizon and the sidebar's time buckets are computed from, so a restore
    has to put the session back exactly where it was rather than at the top
    of Today."""
    updates: dict = {}
    if title is not None:
        updates["title"] = title
    if pinned is not None:
        updates["pinned"] = 1 if pinned else 0
    if space_id is not _UNSET:
        updates["space_id"] = space_id
    if archived is not None:
        updates["archived_at"] = _now() if archived else None
    if not updates:
        return
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [session_id]
    with connect_sessions() as conn:
        conn.execute(f"UPDATE sessions SET {cols} WHERE id = ?", vals)
        if "archived_at" in updates:
            _cascade_archive(conn, session_id, updates["archived_at"])


# Session types that live under a parent row instead of in the list on their
# own. Archiving the parent has to take them along: a worker whose parent has
# left the list has nowhere to nest, and the sidebar drew it loose at the end
# of the list, outside every collapsible group.
_CHILD_SESSION_TYPES = ("worker", "rlm")


def _cascade_archive(conn, session_id: str, archived_at: str | None) -> int:
    """Give every worker/RLM descendant of ``session_id`` the same
    ``archived_at`` as the parent (a stamp, or NULL on restore). Returns the
    number of rows changed."""
    marks = ",".join("?" for _ in _CHILD_SESSION_TYPES)
    # sqlite3 reports rowcount -1 for a statement that starts with WITH,
    # so count from total_changes.
    before = conn.total_changes
    conn.execute(
        f"""WITH RECURSIVE kids(id) AS (
                SELECT id FROM sessions
                 WHERE parent_session_id = ? AND session_type IN ({marks})
                UNION
                SELECT s.id FROM sessions s JOIN kids k ON s.parent_session_id = k.id
                 WHERE s.session_type IN ({marks})
            )
            UPDATE sessions SET archived_at = ?
             WHERE id IN (SELECT id FROM kids)
               AND archived_at IS NOT ?""",
        (session_id, *_CHILD_SESSION_TYPES, *_CHILD_SESSION_TYPES, archived_at, archived_at),
    )
    return conn.total_changes - before


def archive_stranded_children() -> int:
    """One-time repair: archive live worker/RLM sessions whose parent is
    archived (they were left behind before archiving cascaded). Workers whose
    parent row is gone entirely are left alone. Returns rows archived."""
    marks = ",".join("?" for _ in _CHILD_SESSION_TYPES)
    total = 0
    with connect_sessions() as conn:
        parents = conn.execute(
            f"""SELECT DISTINCT p.id, p.archived_at FROM sessions c
                  JOIN sessions p ON p.id = c.parent_session_id
                 WHERE c.archived_at IS NULL
                   AND c.session_type IN ({marks})
                   AND p.archived_at IS NOT NULL""",
            _CHILD_SESSION_TYPES,
        ).fetchall()
        for pid, stamp in parents:
            total += _cascade_archive(conn, pid, stamp)
    return total


def set_session_state_v2(session_id: str, state_v2: str) -> None:
    """Persist the v2 state name (one of the 10 SessionStateV2 values) so
    restarts can restore AWAITING_WORKERS, AWAITING_USER, FINALIZING and
    other states the legacy `state` column collapses to "idle"."""
    update_session(session_id, state_v2=state_v2)


def set_watched_workers(session_id: str, worker_ids: list[str]) -> None:
    """Persist the parent's watch-set as a JSON array. Called whenever
    `_watched_worker_ids` mutates so a restart in AWAITING_WORKERS
    doesn't lose the list of workers being awaited."""
    import json as _json

    update_session(session_id, watched_worker_ids=_json.dumps(list(worker_ids)))


# ---------------------------------------------------------------------------
# Spaces — named/colored long-lived session groups (migration v33)
# ---------------------------------------------------------------------------


def create_space(label: str, color: str, slug: str) -> dict:
    """Create a space. Slug uniqueness is enforced by the UNIQUE constraint;
    callers validate the slug format (core.spaces.SLUG_RE) before calling."""
    space_id = _new_id()
    now = _now()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO spaces (id, slug, label, color, sort_order, created_at, updated_at)
               VALUES (?, ?, ?, ?,
                       COALESCE((SELECT MAX(sort_order) + 1 FROM spaces), 0), ?, ?)""",
            (space_id, slug, label, color, now, now),
        )
        row = conn.execute("SELECT * FROM spaces WHERE id = ?", (space_id,)).fetchone()
        return dict(row)


def get_space(space_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM spaces WHERE id = ?", (space_id,)).fetchone()
        return dict(row) if row else None


def get_space_by_slug(slug: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM spaces WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None


def list_spaces() -> list[dict]:
    """All spaces with a live session count, in user sort order.

    Live means not archived: an archived session has left its space group
    for the Archived one, so counting it here would name a number the group
    below does not show."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT sp.*, COALESCE(sc.session_count, 0) AS session_count
               FROM spaces sp
               LEFT JOIN (
                   SELECT space_id, COUNT(*) AS session_count
                   FROM sessions
                   WHERE space_id IS NOT NULL AND archived_at IS NULL
                   GROUP BY space_id
               ) sc ON sc.space_id = sp.id
               ORDER BY sp.sort_order, sp.created_at""",
        ).fetchall()
        return [dict(r) for r in rows]


def update_space(space_id: str, **kwargs) -> None:
    """Update space fields. Slug is deliberately NOT updatable — memory
    prefixes, directive dirs and workspace homes key off it."""
    allowed = {"label", "color", "sort_order"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [space_id]
    with connect_sessions() as conn:
        conn.execute(f"UPDATE spaces SET {cols} WHERE id = ?", vals)


def delete_space(space_id: str) -> None:
    """Delete the space row only — session detach/cascade is orchestrated
    by the API layer, which owns kernel/memory/workspace cleanup too."""
    with connect_sessions() as conn:
        conn.execute("DELETE FROM spaces WHERE id = ?", (space_id,))


def list_space_session_ids(space_id: str) -> list[str]:
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id FROM sessions WHERE space_id = ? ORDER BY created_at",
            (space_id,),
        ).fetchall()
        return [r["id"] for r in rows]


def detach_space_sessions(space_id: str) -> int:
    """Return sessions of a deleted space to the ungrouped list."""
    with connect_sessions() as conn:
        cur = conn.execute("UPDATE sessions SET space_id = NULL WHERE space_id = ?", (space_id,))
        return cur.rowcount


def any_space_session_mid_turn(space_id: str, rest_states: tuple[str, ...] = ("idle_ready",)) -> bool:
    """True when ANY session of the space is in none of `rest_states` (by
    default: any state but idle_ready) — the shared space kernel must not be
    evicted or reaped while a member has a turn in progress. Mirrors the
    single-session check in KernelRegistry._session_mid_turn; a NULL state
    counts as idle_ready."""
    rest = tuple(rest_states) or ("idle_ready",)
    marks = ",".join("?" * len(rest))
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT 1 FROM sessions WHERE space_id = ? "
            f"AND COALESCE(state_v2, 'idle_ready') NOT IN ({marks}) LIMIT 1",
            (space_id, *rest),
        ).fetchone()
        return row is not None


# ---------------------------------------------------------------------------
# Space suggestions (migration v35) — proposals, never spaces on their own
# ---------------------------------------------------------------------------

# Statuses that end a suggestion's life, and so stamp resolved_at.
SPACE_SUGGESTION_TERMINAL = ("accepted", "rejected", "expired")


def _decode_space_suggestion(row) -> dict:
    """Row → dict with session_ids/directives decoded.

    The two JSON columns are written by this module and read by the API and
    the sidebar, but the table is hand-editable like every other Pernix
    store — a row whose JSON was mangled degrades to "no members / no
    drafts" instead of breaking the whole listing.
    """
    out = dict(row)
    try:
        ids = json.loads(out.get("session_ids_json") or "[]")
    except ValueError:
        ids = []
    out["session_ids"] = [str(i) for i in ids] if isinstance(ids, list) else []
    directives = None
    raw = out.get("directives_json")
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        directives = parsed if isinstance(parsed, dict) else None
    out["directives"] = directives
    return out


def add_space_suggestion(
    kind: str,
    topic_key: str,
    label: str,
    color: str,
    why: str,
    session_ids: list[str],
    *,
    existing_space_id: str | None = None,
    directives: dict | None = None,
) -> dict:
    """Store one pending suggestion. Callers normalize topic_key/label/color
    first — nothing model-supplied reaches a path or a slug from here."""
    suggestion_id = _new_id()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO space_suggestions (id, kind, topic_key, label, color, why,
               existing_space_id, session_ids_json, directives_json, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                suggestion_id,
                kind,
                topic_key,
                label,
                color,
                why,
                existing_space_id,
                json.dumps(list(session_ids)),
                json.dumps(directives) if directives else None,
                _now(),
            ),
        )
        row = conn.execute("SELECT * FROM space_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
    return _decode_space_suggestion(row)


def get_space_suggestion(suggestion_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM space_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
    return _decode_space_suggestion(row) if row else None


def list_space_suggestions(status: str | None = None) -> list[dict]:
    """Newest first. status=None returns every row whatever its state."""
    with connect_sessions() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM space_suggestions WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM space_suggestions ORDER BY created_at DESC").fetchall()
    return [_decode_space_suggestion(r) for r in rows]


def set_space_suggestion_status(suggestion_id: str, status: str, *, space_id: str | None = None) -> None:
    """Advance a suggestion. Terminal statuses stamp resolved_at so the
    declined list can say when the user turned it down."""
    resolved = _now() if status in SPACE_SUGGESTION_TERMINAL else None
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE space_suggestions SET status = ?, resolved_at = ?, space_id = COALESCE(?, space_id) WHERE id = ?",
            (status, resolved, space_id, suggestion_id),
        )


def delete_space_suggestion(suggestion_id: str) -> bool:
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM space_suggestions WHERE id = ?", (suggestion_id,))
        return cur.rowcount > 0


def delete_space_suggestions_by_status(status: str) -> int:
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM space_suggestions WHERE status = ?", (status,))
        return cur.rowcount


def expire_space_suggestions(cutoff_iso: str) -> int:
    """Pending rows older than the cutoff become 'expired'. They stay in the
    table: an expired suggestion is history the user can still clear, and
    the scan must not re-offer it as if it were new."""
    with connect_sessions() as conn:
        cur = conn.execute(
            "UPDATE space_suggestions SET status = 'expired', resolved_at = ? "
            "WHERE status = 'pending' AND created_at < ?",
            (_now(), cutoff_iso),
        )
        return cur.rowcount


def count_sessions_created_after(created_after_iso: str) -> int:
    """Ordinary sessions created since a watermark — the "is there anything
    new to look at" test the scheduled scan short-circuits on."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions "
            "WHERE session_type = 'normal' AND incognito_root IS NULL AND created_at > ?",
            (created_after_iso or "",),
        ).fetchone()
        return int(row["n"]) if row else 0


def list_space_suggest_candidates(cutoff_iso: str) -> list[dict]:
    """Sessions the space-suggestion scan may group, in two queries.

    Two, not one per session: the box carries hundreds of sessions in a
    30-day window and the scan runs on the idle loop, so the cost has to be
    O(rows) rather than O(sessions) round trips. The correlated subqueries
    all ride idx_messages_session.

    Archived sessions are INCLUDED on purpose — a habit that has already
    rolled off the sidebar is exactly the kind worth giving a home. Sessions
    still called 'New session' with no subtitle are skipped: nothing has
    named them yet, so the model would be clustering on nothing. One user
    message is enough otherwise: the quick one-shot asks ("summarize this
    video") are exactly the shape a recurring habit takes, and the box's
    loose YouTube sessions were mostly that shape when a two-message floor
    hid them from the scan.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT s.id,
                      s.title,
                      COALESCE(s.subtitle, '') AS subtitle,
                      s.space_id,
                      COALESCE(sp.label, '') AS space_label,
                      substr(s.created_at, 1, 10) AS day,
                      (SELECT COUNT(*) FROM messages m
                        WHERE m.session_id = s.id
                          AND m.role IN ('user', 'assistant')
                          AND m.content != '') AS messages,
                      COALESCE((SELECT substr(m.content, 1, 400) FROM messages m
                                 WHERE m.session_id = s.id
                                   AND m.role = 'user'
                                   AND m.content != ''
                                 ORDER BY m.id LIMIT 1), '') AS first_user
               FROM sessions s
               LEFT JOIN spaces sp ON sp.id = s.space_id
               WHERE s.session_type = 'normal'
                 AND s.incognito_root IS NULL
                 AND s.created_at >= ?
                 AND NOT (s.title = 'New session' AND COALESCE(s.subtitle, '') = '')
                 AND (SELECT COUNT(*) FROM messages m
                       WHERE m.session_id = s.id
                         AND m.role = 'user'
                         AND m.content != '') >= 1
               ORDER BY s.created_at""",
            (cutoff_iso,),
        ).fetchall()
        candidates = [dict(r) for r in rows]
        if not candidates:
            return []
        # Scout reports carry the task_type label; the majority over a
        # session's rounds is the session's kind of work. One query for the
        # whole window, tallied in Python.
        scout_rows = conn.execute(
            """SELECT m.session_id, m.content FROM messages m
               WHERE m.role = 'scout'
                 AND m.session_id IN (
                     SELECT id FROM sessions
                     WHERE session_type = 'normal' AND created_at >= ?
                 )""",
            (cutoff_iso,),
        ).fetchall()

    tallies: dict[str, dict[str, int]] = {}
    for row in scout_rows:
        try:
            body = json.loads(row["content"])
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        task_type = str(body.get("task_type") or "").strip()
        if not task_type:
            continue
        tallies.setdefault(row["session_id"], {})
        tallies[row["session_id"]][task_type] = tallies[row["session_id"]].get(task_type, 0) + 1
    for cand in candidates:
        counts = tallies.get(cand["id"])
        cand["task_type"] = max(counts, key=lambda k: (counts[k], k)) if counts else ""
    return candidates


# SQL predicate for "this session is not actively being worked on", for the
# background selectors (snooze distillation, refine, distill-coverage audit)
# that pick over old sessions. Requires the `sessions` table aliased as `s`.
#
# These selectors used to test the legacy `state = 'idle'` column. That column
# is no longer maintained by the state machine, so the test moved to state_v2.
# The membership list is the exact set the legacy column collapsed to "idle":
# CANCELLING/FINALIZING/AWAITING_* look busy but were indistinguishable from
# idle to the old column, and every one of these selectors additionally gates
# on `updated_at` being tens of minutes stale, so the transient members can
# never actually be live when a row is picked. NULL means the session predates
# migration v16 and has never transitioned since — idle by definition.
SQL_SESSION_IS_IDLE = (
    "(s.state_v2 IS NULL OR s.state_v2 IN "
    "('idle_ready', 'cancelling', 'finalizing', 'awaiting_user', 'awaiting_workers'))"
)


# The same rules again, for ONE id, at the moment of deletion.
#
# `list_purge_candidates` runs in a worker thread and hands back a snapshot;
# the deletions then happen one at a time on the loop, and the world moves
# while they do. A session that gets pinned, moved into a space, or starts a
# turn between selection and deletion used to be deleted anyway, because
# nothing looked again. `updated_at` is re-checked against the same cutoff
# for the same reason — a chat the user has just reopened is no longer idle
# — and `SQL_SESSION_IS_IDLE` is the codebase's existing definition of a
# session that is not mid-turn.
_PURGE_RECHECK_SQL = f"""SELECT
    CASE
        WHEN COALESCE(s.session_type, 'normal') != 'normal' THEN 'other_types'
        WHEN COALESCE(s.pinned, 0) != 0 THEN 'pinned'
        WHEN s.space_id IS NOT NULL THEN 'in_space'
        WHEN s.updated_at >= ? THEN 'touched'
        WHEN NOT {SQL_SESSION_IS_IDLE} THEN 'busy'
        ELSE ''
    END AS spared_by
FROM sessions s
WHERE s.id = ?"""


def purge_candidate_spared_by(session_id: str, cutoff_iso: str) -> str | None:
    """Why this session should NOT be deleted right now, or None to proceed.

    'gone' means it is already deleted — nothing to do and nothing to
    report as an error. The other buckets are the same names
    `list_purge_candidates` reports under, so a re-check and a selection can
    be added up without two vocabularies, plus 'touched' and 'busy', which
    can only become true after a selection was made.
    """
    with connect_sessions() as conn:
        row = conn.execute(_PURGE_RECHECK_SQL, (cutoff_iso, session_id)).fetchone()
    if row is None:
        return "gone"
    return row["spared_by"] or None


def get_sessions_in_state_v2(state_v2: str) -> list[dict]:
    """Return all sessions persisted with the given v2 state. Used by the
    boot-time reconcile sweep to find parents that were suspended on
    workers when the server stopped."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE state_v2 = ?",
            (state_v2,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_sessions_in_legacy_processing_only() -> list[dict]:
    """Return sessions where legacy state='processing' but state_v2 is NULL or empty.
    Used by the boot reconcile to catch sessions that crashed before state_v2 was written.

    Still live despite the state machine no longer writing the legacy column:
    migration v16 ADDs state_v2 without backfilling it, so any row that was
    stranded at state='processing' by a crash *before* v16 ran still has
    state_v2 NULL and is invisible to get_sessions_in_state_v2(). The boot
    reconcile stamps state_v2 on each row it finds, so the set drains to
    empty after one boot. Delete this (and its call site in
    SessionManager.reconcile_processing_sessions) once no deployed database
    — including restores from pre-v16 backups — can still contain a row with
    state='processing' AND state_v2 IS NULL."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE state = 'processing' AND (state_v2 IS NULL OR state_v2 = '')",
        ).fetchall()
        return [dict(r) for r in rows]


# Columns that hold a session id, in any table. purge_session_rows deletes by
# these in EVERY table it finds them in, so a table added later is covered
# without a change here. `sessions` itself is handled last, by id.
_SESSION_KEY_COLUMNS = (
    "session_id",
    "ui_session_id",
    "source_session_id",
    "parent_session_id",
    "worker_id",
    "sender_id",
    "recipient_id",
)


def descendant_ids(session_id: str) -> list[str]:
    """Every session below this one in the parent tree."""
    out: list[str] = []
    frontier = [session_id]
    with connect_sessions() as conn:
        while frontier:
            marks = ",".join("?" * len(frontier))
            rows = conn.execute(f"SELECT id FROM sessions WHERE parent_session_id IN ({marks})", frontier).fetchall()
            frontier = [r["id"] for r in rows if r["id"] not in out]
            out.extend(frontier)
    return out


def incognito_family(root_id: str) -> list[str]:
    """Every session under an incognito root, the root included."""
    with connect_sessions() as conn:
        return [r["id"] for r in conn.execute("SELECT id FROM sessions WHERE incognito_root = ?", (root_id,))]


def mark_purging(root_id: str) -> None:
    """Stamp an incognito root before its files and rows are removed. A
    delete a crash interrupts is finished at the next start from this."""
    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET purging_at = ? WHERE id = ?", (_now(), root_id))


def list_purging_roots() -> list[str]:
    with connect_sessions() as conn:
        return [
            r["id"]
            for r in conn.execute("SELECT id FROM sessions WHERE purging_at IS NOT NULL AND incognito_root = id")
        ]


def list_incognito_roots() -> list[str]:
    with connect_sessions() as conn:
        return [r["id"] for r in conn.execute("SELECT id FROM sessions WHERE incognito_root = id")]


def purge_session_rows(session_ids: list[str]) -> dict[str, int]:
    """Remove every row, in every table, that names one of these sessions.

    For incognito sessions: an ordinary delete leaves token counts, job rows,
    goals and more behind, on purpose or by oversight. Tables are found by
    inspection (any column in _SESSION_KEY_COLUMNS), not from a list, so the
    promise does not depend on someone remembering to extend one.

    One transaction, with deleted content overwritten in the file. Returns
    rows removed per table, for the caller to log as counts.
    """
    with connect_sessions() as conn:
        return purge_session_rows_on(conn, session_ids)


def purge_session_rows_on(conn: sqlite3.Connection, session_ids: list[str]) -> dict[str, int]:
    """purge_session_rows against a given connection (row_factory must be
    sqlite3.Row). The backup uses it on the snapshot file."""
    ids = [s for s in dict.fromkeys(session_ids) if s]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    removed: dict[str, int] = {}
    conn.execute("PRAGMA secure_delete=ON")
    try:
        tables = [
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
        ]
        virtual = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL TABLE%'")
        }
        # The search index first, while the messages that name its rows
        # still exist. (Incognito messages are never indexed; this covers
        # any row that got in another way.)
        try:
            conn.execute(
                f"DELETE FROM messages_fts WHERE rowid IN (SELECT id FROM messages WHERE session_id IN ({marks}))",
                ids,
            )
        except sqlite3.OperationalError:
            pass
        for table in tables:
            if table == "sessions" or table in virtual or any(table.startswith(v + "_") for v in virtual):
                continue
            cols = {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            keys = [c for c in _SESSION_KEY_COLUMNS if c in cols]
            if not keys:
                continue
            where = " OR ".join(f'"{c}" IN ({marks})' for c in keys)
            cur = conn.execute(f'DELETE FROM "{table}" WHERE {where}', ids * len(keys))
            if cur.rowcount:
                removed[table] = cur.rowcount
        # Keys of the form "<what>:<session id>".
        if "snooze_state" in tables:
            for sid in ids:
                cur = conn.execute("DELETE FROM snooze_state WHERE key LIKE ?", (f"%:{sid}",))
                if cur.rowcount:
                    removed["snooze_state"] = removed.get("snooze_state", 0) + cur.rowcount
        cur = conn.execute(f"DELETE FROM sessions WHERE id IN ({marks})", ids)
        removed["sessions"] = cur.rowcount
    finally:
        conn.execute("PRAGMA secure_delete=FAST")
        try:
            conn._secure_delete = "FAST"
        except AttributeError:
            pass  # a plain sqlite3 connection (the backup's)
    return removed


def checkpoint_sessions_db() -> None:
    """Fold the write-ahead log into the database file and empty it, so rows
    just deleted are not still readable in the log."""
    try:
        with connect_sessions() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as e:
        logger.debug("WAL checkpoint failed: %s", e)


def delete_session(session_id: str) -> None:
    """Delete session and cascade (messages, questions).

    An incognito session takes the complete path whichever caller asked:
    every row that names it or a session under it, in every table.
    """
    root = incognito_root_of(session_id)
    if root:
        family = incognito_family(root) if root == session_id else [session_id, *descendant_ids(session_id)]
        purge_session_rows(family)
        return
    # Delete workers first (recursive), then parent — all in one transaction
    with connect_sessions() as conn:
        worker_ids = [
            r["id"]
            for r in conn.execute("SELECT id FROM sessions WHERE parent_session_id = ?", (session_id,)).fetchall()
        ]
    for wid in worker_ids:
        delete_session(wid)
    with connect_sessions() as conn:
        # Single transaction: delete related rows then session.
        # messages_fts is a contentless-sync FTS table with no FK to messages —
        # without the explicit delete its rows leak forever (every weekly
        # cron-session prune grows the index and pollutes search results).
        conn.execute(
            "DELETE FROM messages_fts WHERE rowid IN (SELECT id FROM messages WHERE session_id = ?)",
            (session_id,),
        )
        conn.execute("DELETE FROM session_messages WHERE sender_id = ? OR recipient_id = ?", (session_id, session_id))
        # session_state_log has no FK to sessions, so its rows outlived every
        # deleted session. Cron/worker sessions are deleted after a
        # week and each leaves 10-50 transitions behind forever, which made
        # this the largest table by row count and slowed the prune sweep
        # (whose own DISTINCT scan grows with it).
        conn.execute("DELETE FROM session_state_log WHERE session_id = ?", (session_id,))
        try:
            conn.execute("DELETE FROM message_feedback WHERE session_id = ?", (session_id,))
        except sqlite3.OperationalError:
            pass  # pre-v36 database
        # Goal rows have no FK to sessions either; without these deletes a
        # deleted session's goal and its continuations stayed behind.
        for table in ("goal_continuations", "session_goals"):
            try:
                conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
            except sqlite3.OperationalError:
                pass  # database older than the goal tables
        # The scout delivery and gate logs (v55) quote memory text shown to
        # the session; they go with it.
        for table in ("scout_deliveries", "scout_gate_shadow", "scout_file_verdicts"):
            try:
                conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
            except sqlite3.OperationalError:
                pass  # database older than the table (v55, v57)
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def get_worker_sessions(parent_id: str) -> list[dict]:
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE parent_session_id = ? ORDER BY created_at",
            (parent_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def worker_child_ids(parent_id: str) -> list[str]:
    """The parent's worker children, oldest first — the durable form of
    `AgentSession.worker_ids`, which is memory-only and dies with the process.

    session_type is part of the filter on purpose: parent_session_id also
    carries non-worker children (a session forked from another), and attaching
    those to a parent's worker inventory would put them in its completion
    listing and its concurrency count.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id FROM sessions
               WHERE parent_session_id = ? AND session_type = 'worker'
               ORDER BY created_at, id""",
            (parent_id,),
        ).fetchall()
        return [r["id"] for r in rows]


def inherited_goal_id(session_id: str) -> int | None:
    """The goal this session's spend was last billed to.

    A worker inherits its parent's active_goal_id at spawn and stamps it on
    every token_usage row it writes, so those rows ARE the durable record of
    the attribution — the in-memory field is just a cache of them. Reading it
    back is what lets a rehydrated worker keep both its billing and the goal
    budget check.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT goal_id FROM token_usage
               WHERE session_id = ? AND goal_id IS NOT NULL
               ORDER BY id DESC LIMIT 1""",
            (session_id,),
        ).fetchone()
        return int(row["goal_id"]) if row else None


# ---------------------------------------------------------------------------
# Session state log (v13+)
# ---------------------------------------------------------------------------
# Append-only log of state-machine transitions. Written synchronously by
# sessions.state_v2.transition() under session.lock. See
# docs/internals/state-machine.md for the reason vocabulary.


def add_state_log(
    session_id: str,
    *,
    turn_id: int,
    from_state: str | None,
    to_state: str,
    reason: str,
    timestamp_ms: int,
    parent_turn_id: int | None = None,
    retry_index: int = 0,
    compaction_count: int = 0,
    termination_reason: str | None = None,
    retry_count: int = 0,
    elapsed_ms: int | None = None,
    persist_state: bool = False,
) -> int:
    with connect_sessions() as conn:
        cur = conn.execute(
            """INSERT INTO session_state_log
               (session_id, turn_id, parent_turn_id, retry_index, compaction_count,
                from_state, to_state, reason, termination_reason,
                reflect_count, timestamp_ms, elapsed_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                turn_id,
                parent_turn_id,
                retry_index,
                compaction_count,
                from_state,
                to_state,
                reason,
                termination_reason,
                retry_count,  # stored in the column reflect_count (name kept)
                timestamp_ms,
                elapsed_ms,
            ),
        )
        if persist_state:
            conn.execute(
                "UPDATE sessions SET state_v2 = ?, updated_at = ? WHERE id = ?", (to_state, _now(), session_id)
            )
        return int(cur.lastrowid or 0)


def get_state_log(
    session_id: str,
    *,
    since_id: int = 0,
    before_id: int = 0,
    limit: int = 500,
    tail: bool = False,
) -> list[dict]:
    """Return state transitions for a session, oldest-first.

    Three windowing modes (rows are always returned oldest-first):
      * default      — the oldest `limit` rows with id > since_id.
      * tail=True    — the NEWEST `limit` rows (live views want the recent
                       end of a long log, not the start).
      * before_id>0  — the `limit` rows immediately preceding `before_id`
                       (backward pagination: "load older" from a tail view).
    """
    with connect_sessions() as conn:
        if before_id > 0:
            rows = conn.execute(
                """SELECT *, reflect_count AS retry_count FROM session_state_log
                   WHERE session_id = ? AND id < ?
                   ORDER BY id DESC
                   LIMIT ?""",
                (session_id, before_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]
        if tail:
            rows = conn.execute(
                """SELECT *, reflect_count AS retry_count FROM session_state_log
                   WHERE session_id = ? AND id > ?
                   ORDER BY id DESC
                   LIMIT ?""",
                (session_id, since_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]
        rows = conn.execute(
            """SELECT *, reflect_count AS retry_count FROM session_state_log
               WHERE session_id = ? AND id > ?
               ORDER BY id ASC
               LIMIT ?""",
            (session_id, since_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def latest_turn_id(session_id: str) -> int:
    """Max turn_id seen for this session, or 0 if no transitions logged."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(turn_id), 0) AS t FROM session_state_log WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["t"]) if row else 0


def prune_state_log(
    max_age_days: int = 30,
    keep_per_session: int = 500,
) -> int:
    """Retention: drop rows older than max_age_days, but always keep the
    most recent `keep_per_session` rows per session regardless of age.
    Returns count deleted."""
    import time

    cutoff_ms = int((time.time() - max_age_days * 86400) * 1000)
    with connect_sessions() as conn:
        # For each session, find the id threshold that would leave
        # keep_per_session rows. Anything below AND older than cutoff goes.
        rows = conn.execute(
            """SELECT session_id,
                      COALESCE(
                          (SELECT id FROM session_state_log s2
                           WHERE s2.session_id = s1.session_id
                           ORDER BY id DESC
                           LIMIT 1 OFFSET ?),
                          0) AS keep_floor
               FROM (SELECT DISTINCT session_id FROM session_state_log) s1""",
            (keep_per_session,),
        ).fetchall()
        total = 0
        for r in rows:
            sid = r["session_id"]
            floor = int(r["keep_floor"])
            if floor == 0:
                # Fewer rows than keep_per_session: the count floor does not
                # apply, but age still does. Without this, any session under
                # the floor was exempt from pruning forever regardless of how
                # old its rows were — which is most cron and worker sessions.
                cur = conn.execute(
                    "DELETE FROM session_state_log WHERE session_id = ? AND timestamp_ms < ?",
                    (sid, cutoff_ms),
                )
                total += cur.rowcount
                continue
            cur = conn.execute(
                """DELETE FROM session_state_log
                   WHERE session_id = ? AND id < ? AND timestamp_ms < ?""",
                (sid, floor, cutoff_ms),
            )
            total += cur.rowcount
        # Rows whose session is already gone (deleted before the cascade
        # above existed, or removed by a path that bypasses delete_session).
        total += conn.execute(
            "DELETE FROM session_state_log WHERE session_id NOT IN (SELECT id FROM sessions)"
        ).rowcount
        return total


# ---------------------------------------------------------------------------
# Turn records (the State timeline's read model)
# ---------------------------------------------------------------------------
# One record per turn, holding everything the agent produced inside it. The
# evidence is already persisted across three tables — session_state_log has
# the phases, messages has the scout/tool/reflect/eval/compaction/notice
# rows, token_usage has the cost — and the timeline modal used to fetch two
# of them whole and join them in the browser. This is that join, done once,
# server-side, over a bounded window. Nothing new is captured.
#
# The join is four bounded queries per page and no per-turn round trips:
# the turn-id page (a GROUP BY over one session's log), the full log rows
# for that contiguous span of turn ids, the messages inside the span's time
# window, and the token_usage rows in the same window.

# States the machine parks in between turns. A turn whose last transition
# lands in one of these is finished; anything else means it has no closing
# row (still running, or abandoned by a crash).
_TURN_IDLE_STATES = frozenset({"idle_ready", "awaiting_user", "awaiting_workers"})

# Roles whose body is structured and must be read whole. Everything else
# (tool results, assistant answers) is read as a 200-char head — only the
# error heuristic looks at it, and a single tool result can be 100s of KB.
_TURN_JSON_ROLES = ("scout", "reflect", "compaction", "notice")
_TURN_JSON_ROLES_SQL = "(" + ", ".join(f"'{r}'" for r in _TURN_JSON_ROLES) + ")"

_ARGS_SUMMARY_CAP = 160
_RAW_HEAD_CAP = 400
# A compaction summary that is prose rather than the usual fenced JSON is the
# whole record of what the turn carried forward; 400 characters would cut it
# off mid-sentence.
_SUMMARY_RAW_CAP = 4000
_CONTENT_HEAD_CAP = 200
_TOOL_CALLS_CAP = 65536
# How far before the oldest turn on the page to look for its opening prompt
# when there is no older turn to bound the search with.
_ROOT_LOOKBACK_MS = 60_000
# A turn's tail (post-hook rows) is written just after its closing
# transition; give the window that much slack when the next turn's start is
# unknown.
_TURN_TAIL_MS = 5_000

_TOOL_CALL_HEAD_RE = re.compile(r'"id"\s*:\s*"([^"]+)"\s*,\s*"name"\s*:\s*"([^"]+)"')


def _turn_ms_to_iso(ms: int | None) -> str | None:
    """Wall-clock milliseconds → the ISO stamp the API speaks."""
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _turn_iso_bound(ms: int) -> str:
    """A messages.created_at comparison bound.

    Written with an explicit 6-digit microsecond field rather than
    isoformat(), which drops the fraction entirely at a whole second — and
    "…:12+00:00" sorts BEFORE "…:12.468215+00:00", so a whole-second upper
    bound would silently exclude every row inside that second."""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _turn_usage_bound(ms: int) -> str:
    """A token_usage.created_at bound — SQLite's CURRENT_TIMESTAMP shape
    (naive UTC, second resolution), not the ISO stamp messages carry."""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _turn_stamp_to_ms(stamp) -> int | None:
    """Parse either created_at shape into wall-clock milliseconds.

    messages.created_at is an offset-aware ISO string; token_usage.created_at
    is SQLite's naive-UTC CURRENT_TIMESTAMP. Anything unparseable returns
    None and the row is skipped rather than raising."""
    if not stamp:
        return None
    text = str(stamp).strip().replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _turn_json_body(raw: str | None) -> tuple[dict | None, str | None]:
    """Parse a structured message body. Returns (parsed, raw_head) with
    exactly one side filled in — a malformed body becomes a `raw` string on
    the record instead of a 500.

    Compaction summaries arrive as a ```json fence followed by a prose recap
    of the same thing, so the fenced region has to be cut out at its closing
    line: taking everything after the opening fence leaves the prose attached
    and json.loads reports "Extra data" on all but the rare summary that
    happens to end at the fence."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        close = text.find("\n```")
        if close != -1:
            text = text[:close]
        elif text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
        text = text.strip()
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None, (raw or "")[:_RAW_HEAD_CAP]
    if not isinstance(parsed, dict):
        return None, (raw or "")[:_RAW_HEAD_CAP]
    return parsed, None


def _turn_args_summary(arguments) -> str:
    """A one-line "key: value, key: value" digest of a tool call's arguments,
    capped. Falls back to the raw argument string when it is not JSON (or
    was truncated out of parseability by the column read)."""
    if arguments in (None, ""):
        return ""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, TypeError):
            return arguments[:_ARGS_SUMMARY_CAP]
    if not isinstance(arguments, dict):
        try:
            return json.dumps(arguments, default=str)[:_ARGS_SUMMARY_CAP]
        except (TypeError, ValueError):
            return str(arguments)[:_ARGS_SUMMARY_CAP]
    parts: list[str] = []
    used = 0
    for key, value in arguments.items():
        if isinstance(value, str):
            shown = value
        else:
            try:
                shown = json.dumps(value, default=str)
            except (TypeError, ValueError):
                shown = str(value)
        shown = shown[:_ARGS_SUMMARY_CAP].replace("\n", " ").replace("\r", " ")
        parts.append(f"{key}: {shown}")
        used += len(parts[-1]) + 2
        if used >= _ARGS_SUMMARY_CAP:
            break
    return ", ".join(parts)[:_ARGS_SUMMARY_CAP]


def _turn_looks_like_error(content: str | None) -> bool:
    """The pre-metadata error heuristic the timeline modal has always used.
    Only consulted for tool rows written before `metadata.was_error` existed
    — the stamp wins whenever it is there."""
    head = (content or "")[:120].lower()
    return head.startswith("error:") or "traceback" in head


def _turn_tool_call_index(rows: list[dict]) -> dict:
    """tool_call_id → {name, arguments, issued_at} from the assistant rows
    that issued them (core/agent.py stores [{id, name, arguments}]).

    The column read is capped, so a call carrying a large file body can come
    back as truncated JSON; the regex recovers at least the id and name from
    the head of each object rather than losing the row's identity."""
    index: dict = {}
    for row in rows:
        if row["role"] != "assistant" or not row["tool_calls"]:
            continue
        raw = row["tool_calls"]
        try:
            calls = json.loads(raw)
        except (ValueError, TypeError):
            calls = [{"id": cid, "name": name} for cid, name in _TOOL_CALL_HEAD_RE.findall(raw)]
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict) or not call.get("id"):
                continue
            index[call["id"]] = {
                "name": call.get("name") or "tool",
                "arguments": call.get("arguments"),
                "issued_at": row["_ms"],
            }
    return index


def _turn_pin_graded(msgs: list[dict], page: list[dict]) -> None:
    """Move each reflect row that names the turn it graded onto that turn.

    A deferred grade is written minutes after its turn, often while the next
    turn runs, so the time window puts it under the wrong turn. The row's
    `graded_turn_id` is the state-log turn id it was taken for; a graded turn
    that is not on this page gets None. Rows without the field keep the
    window's answer."""
    index = {t["turn_id"]: i for i, t in enumerate(page)}
    for msg in msgs:
        if msg.get("role") != "reflect":
            continue
        body, _ = _turn_json_body(msg.get("content"))
        graded = body.get("graded_turn_id") if isinstance(body, dict) else None
        if graded is None:
            continue
        try:
            msg["_turn"] = index.get(int(graded))
        except (TypeError, ValueError):
            continue


def _turn_assign(
    msgs: list[dict], starts: list[int], his: list[int], next_start_ms: int | None, win_lo_ms: int
) -> None:
    """Stamp each message with the index of the turn it belongs to (`_turn`),
    or None when it belongs to a turn outside this page.

    A message belongs to the turn whose [start, end] contains it (end = now
    for the running turn). Between two turns the discriminator is role — a
    `user` row in the gap is the prompt that opened the NEXT turn (it is
    written a millisecond or two before the transition it triggers), and
    everything else is the previous turn's post-hook tail: a deferred grade,
    a notice, a late tool row.

    The window is the whole rule, deliberately. `metadata.parent_user_msg_id`
    looks like a better key — it names the user message a row was produced
    under — but it is not one: `current_turn_user_msg_id` survives turns that
    never refresh it, so on a real session (e058985e52df) one user message id
    is stamped as the parent of four separate turns. Keying on it collapses
    those four turns' work into whichever one claims the id first. It stays
    useful for what it was added for — sorting an injected row inside its
    turn — but not for saying which turn a row belongs to.

    Also called for token_usage rows, which have no role at all; those can
    never be a turn's opening prompt, and `.get` is what says so."""
    last = len(starts) - 1
    for msg in msgs:
        ts = msg["_ms"]
        if ts is None:
            msg["_turn"] = None
            continue
        idx = bisect_right(starts, ts) - 1
        if idx < 0:
            # Ahead of the page's oldest turn: only its own prompt counts.
            msg["_turn"] = 0 if (msg.get("role") == "user" and ts >= win_lo_ms) else None
            continue
        if ts <= his[idx]:
            msg["_turn"] = idx
            continue
        if idx < last:
            msg["_turn"] = idx + 1 if msg.get("role") == "user" else idx
            continue
        if next_start_ms is None:
            msg["_turn"] = idx  # tail of the session's newest turn
        elif msg.get("role") == "user":
            msg["_turn"] = None  # the next turn's prompt, not ours
        else:
            msg["_turn"] = idx if ts < next_start_ms else None


def _turn_phases(rows: list[dict], closed: bool, end_ms: int) -> list[dict]:
    """The states the turn passed through, in order, with the wall-clock time
    spent in each.

    A log row records a transition, so state N's span runs from the row that
    entered it to the row that left it. Durations come from the timestamp
    delta rather than the row's own `elapsed_ms`, which is measured off a
    monotonic clock that resets when the process restarts; the delta keeps
    the phases summing exactly to the turn's elapsed. The turn's opening row
    is excluded — its `elapsed_ms` is time spent idle before the prompt."""
    phases: list[dict] = []
    for i in range(len(rows) - 1):
        head, nxt = rows[i], rows[i + 1]
        phases.append(
            {
                "state": head["to_state"],
                "started_at": _turn_ms_to_iso(head["timestamp_ms"]),
                "ended_at": _turn_ms_to_iso(nxt["timestamp_ms"]),
                "elapsed_ms": max(0, nxt["timestamp_ms"] - head["timestamp_ms"]),
                "reason_in": head["reason"],
                "reason_out": nxt["reason"],
            }
        )
    if not closed and rows:
        tail = rows[-1]
        phases.append(
            {
                "state": tail["to_state"],
                "started_at": _turn_ms_to_iso(tail["timestamp_ms"]),
                "ended_at": None,
                "elapsed_ms": max(0, end_ms - tail["timestamp_ms"]),
                "reason_in": tail["reason"],
                "reason_out": None,
            }
        )
    return phases


def _turn_tokens(usage: list[dict]) -> dict:
    """Token totals for one turn. `cost_estimate` stays null when no row
    priced itself — an unpriced local model must not report a cost of 0."""
    priced = [u["cost_estimate"] for u in usage if u["cost_estimate"] is not None]
    return {
        "prompt": sum(int(u["prompt_tokens"] or 0) for u in usage),
        "completion": sum(int(u["completion_tokens"] or 0) for u in usage),
        "total": sum(int(u["total_tokens"] or 0) for u in usage),
        "calls": len(usage),
        "cost_estimate": sum(priced) if priced else None,
        "models": sorted({u["model"] for u in usage if u["model"]}),
    }


# Caps for a worker-checks result carried on a reflect entry.
_CHECKS_LIST_CAP = 20
_CHECKS_STR_CAP = 300


def _turn_check_strs(value) -> list[str]:
    """A stored checks list (or dict: its keys) as at most 20 short strings."""
    if isinstance(value, dict):
        value = list(value)
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:_CHECKS_LIST_CAP]:
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            text = "; ".join(f"{k}: {v}" for k, v in item.items())
        else:
            text = str(item)
        out.append(text[:_CHECKS_STR_CAP])
    return out


def _turn_checks(body: dict) -> dict | None:
    """The worker-checks dict of a reflect row (core/worker_checks.py
    `run_checks`) in the fixed shape the Verify card reads; None when the row
    carries none."""
    checks = body.get("checks")
    if not isinstance(checks, dict):
        return None
    try:
        gates_passed = int(checks.get("gates_passed") or 0)
    except (TypeError, ValueError):
        gates_passed = 0
    return {
        "checked": bool(checks.get("checked")),
        "flags": _turn_check_strs(checks.get("flags")),
        "deliverables_found": _turn_check_strs(checks.get("deliverables_found")),
        "deliverables_missing": _turn_check_strs(checks.get("deliverables_missing")),
        "deliverables_stale": _turn_check_strs(checks.get("deliverables_stale")),
        "gates_passed": gates_passed,
        "over_budget": _turn_check_strs(checks.get("over_budget")),
    }


def _turn_record(
    page_turn: dict,
    rows: list[dict],
    msgs: list[dict],
    usage: list[dict],
    now_ms: int,
    checks_apply: bool = False,
) -> dict:
    """Fold one turn's state-log rows, messages and usage rows into a record.

    `checks_apply` says whether deterministic worker checks run on this
    session's turns (worker sessions only)."""
    first, last = rows[0], rows[-1]
    closed = last["to_state"] in _TURN_IDLE_STATES
    running = page_turn["_running"]
    end_ms = now_ms if running else last["timestamp_ms"]

    violations = [r["reason"] for r in rows if str(r["reason"] or "").startswith("invariant-violation")]
    if not closed and not running:
        # No closing transition and no longer the live turn: the process died
        # mid-turn. Record it rather than letting the turn read as finished.
        violations.append("turn-never-closed")

    termination = None
    for row in rows:
        if row["termination_reason"]:
            termination = row["termination_reason"]

    tool_index = _turn_tool_call_index(msgs)
    tool_calls: list[dict] = []
    scouts: list[dict] = []
    reflects: list[dict] = []
    compactions: list[dict] = []
    notices: list[dict] = []
    model_votes: dict[str, int] = {}

    for msg in msgs:
        role = msg["role"]
        if role == "assistant":
            model = (msg["_meta"] or {}).get("model")
            if isinstance(model, str) and model:
                model_votes[model] = model_votes.get(model, 0) + 1
        elif role == "tool":
            meta = msg["_meta"] or {}
            call = tool_index.get(msg["tool_call_id"]) or {}
            latency = msg["latency_ms"]
            if latency is None:
                latency = meta.get("latency_ms")
            if "was_error" in meta:
                was_error = bool(meta["was_error"])
            else:
                was_error = _turn_looks_like_error(msg["content"])
            started = call.get("issued_at")
            if started is None:
                started = msg["_ms"] - int(latency or 0) if msg["_ms"] is not None else None
            tool_calls.append(
                {
                    "message_id": msg["id"],
                    "call_id": msg["tool_call_id"],
                    "name": call.get("name") or "tool",
                    "args_summary": _turn_args_summary(call.get("arguments")),
                    "latency_ms": int(latency) if latency is not None else None,
                    "was_error": was_error,
                    "started_at": _turn_ms_to_iso(started),
                }
            )
        elif role == "scout":
            body, raw = _turn_json_body(msg["content"])
            scouts.append({"raw": raw} if body is None else body)
        elif role == "reflect":
            body, raw = _turn_json_body(msg["content"])
            entry = {"attempt": len(reflects) + 1}
            if body is None:
                entry["raw"] = raw
            else:
                for key in ("verdict", "reasoning", "diagnostic", "what_worked"):
                    entry[key] = body.get(key)
                mode = body.get("reflect_mode")
                entry["mode"] = mode if isinstance(mode, str) else None
                entry["checks"] = _turn_checks(body)
            reflects.append(entry)
        elif role == "compaction":
            body, raw = _turn_json_body(msg["content"])
            meta = msg["_meta"] or {}
            compactions.append(
                {
                    "summary": body if body is not None else (msg["content"] or "")[:_SUMMARY_RAW_CAP],
                    "compacted_up_to": meta.get("compacted_up_to"),
                    "original_count": meta.get("original_count"),
                    "at": _turn_ms_to_iso(msg["_ms"]),
                }
            )
        elif role == "notice":
            notices.append({"text": msg["content"] or "", "at": _turn_ms_to_iso(msg["_ms"])})

    return {
        "turn_id": first["turn_id"],
        "parent_turn_id": first["parent_turn_id"],
        "retry_index": max(int(r["retry_index"] or 0) for r in rows),
        "running": running,
        "started_at": _turn_ms_to_iso(first["timestamp_ms"]),
        "ended_at": None if running else _turn_ms_to_iso(last["timestamp_ms"]),
        "elapsed_ms": max(0, end_ms - first["timestamp_ms"]),
        "termination_reason": termination,
        "retry_count": max(int(r["retry_count"] or 0) for r in rows),
        # Old name of retry_count, kept for older clients until 3.5.3.
        "reflect_count": max(int(r["retry_count"] or 0) for r in rows),
        "compaction_count": max(int(r["compaction_count"] or 0) for r in rows),
        "phases": _turn_phases(rows, closed, end_ms),
        "tool_calls": tool_calls,
        # Retries re-scout; the report kept is the one the turn opened with,
        # which is the plan reflect[0] graded. The extra scouting phases stay
        # visible in `phases`.
        "scout": scouts[0] if scouts else None,
        "reflect": reflects,
        "checks_apply": checks_apply,
        "compactions": compactions,
        "notices": notices,
        "tokens": _turn_tokens(usage),
        "model": max(model_votes, key=lambda m: (model_votes[m], m)) if model_votes else None,
        "invariant_violations": violations,
    }


def get_turns(session_id: str, before_turn: int = 0, limit: int = 20) -> dict:
    """One record per turn for the State timeline, newest turn first.

    `before_turn` pages backward (turns older than that turn id); `limit` is
    clamped to 1..100. `has_more` says whether an older page exists. A
    session with no transitions logged returns an empty page rather than an
    error — the 404 for an unknown session belongs to the route."""
    limit = max(1, min(20 if limit is None else int(limit), 100))
    before_turn = max(0, 0 if before_turn is None else int(before_turn))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    with connect_sessions() as conn:
        newest_row = conn.execute(
            "SELECT COALESCE(MAX(turn_id), 0) AS t FROM session_state_log WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        newest_turn = int(newest_row["t"]) if newest_row else 0
        # Worker checks run on worker sessions only (sessions/hooks.py); read
        # the type once per page, not per turn.
        type_row = conn.execute("SELECT session_type FROM sessions WHERE id = ?", (session_id,)).fetchone()
        checks_apply = bool(type_row) and type_row["session_type"] == "worker"

        # One row per turn: the page itself, plus the turn the caller paged
        # back from (its start bounds our newest turn's tail) and one turn
        # behind the page (its end bounds our oldest turn's prompt search).
        bounds = [
            dict(r)
            for r in conn.execute(
                """SELECT turn_id,
                          MIN(timestamp_ms) AS start_ms,
                          MAX(timestamp_ms) AS end_ms
                   FROM session_state_log
                   WHERE session_id = ? AND (? = 0 OR turn_id <= ?)
                   GROUP BY turn_id
                   ORDER BY turn_id DESC
                   LIMIT ?""",
                (session_id, before_turn, before_turn, limit + 2),
            )
        ]
        above = bounds.pop(0) if (before_turn and bounds and bounds[0]["turn_id"] == before_turn) else None
        page_desc = bounds[:limit]
        has_more = len(bounds) > limit
        below = bounds[limit] if has_more else None
        if not page_desc:
            return {"session_id": session_id, "count": 0, "has_more": False, "turns": []}

        page = list(reversed(page_desc))
        log_rows = [
            dict(r)
            for r in conn.execute(
                """SELECT *, reflect_count AS retry_count FROM session_state_log
                   WHERE session_id = ? AND turn_id >= ? AND turn_id <= ?
                   ORDER BY id""",
                (session_id, page[0]["turn_id"], page[-1]["turn_id"]),
            )
        ]

        # Only the session's newest turn can still be running, and only when
        # the caller is not paging behind it.
        for entry in page:
            entry["_running"] = False
        newest_entry = page[-1]
        newest_is_live = above is None and newest_entry["turn_id"] >= newest_turn
        newest_rows = [r for r in log_rows if r["turn_id"] == newest_entry["turn_id"]]
        if newest_is_live and newest_rows and newest_rows[-1]["to_state"] not in _TURN_IDLE_STATES:
            newest_entry["_running"] = True

        starts = [t["start_ms"] for t in page]
        his = [now_ms if t["_running"] else t["end_ms"] for t in page]
        if above is not None:
            next_start_ms: int | None = above["start_ms"]
        elif newest_is_live:
            next_start_ms = None
        else:
            next_start_ms = newest_entry["end_ms"] + _TURN_TAIL_MS
        win_lo_ms = below["end_ms"] if below else starts[0] - _ROOT_LOOKBACK_MS
        win_hi_ms = next_start_ms if next_start_ms is not None else now_ms

        msgs = [
            dict(r)
            for r in conn.execute(
                f"""SELECT id, role, tool_call_id, latency_ms, metadata, created_at,
                           substr(tool_calls, 1, {_TOOL_CALLS_CAP}) AS tool_calls,
                           CASE WHEN role IN {_TURN_JSON_ROLES_SQL}
                                THEN content
                                ELSE substr(content, 1, {_CONTENT_HEAD_CAP}) END AS content
                    FROM messages
                    WHERE session_id = ? AND created_at >= ? AND created_at <= ?
                    ORDER BY id""",
                (session_id, _turn_iso_bound(win_lo_ms), _turn_iso_bound(win_hi_ms + 1000)),
            )
        ]
        usage_rows = [
            dict(r)
            for r in conn.execute(
                """SELECT model, prompt_tokens, completion_tokens, total_tokens,
                          cost_estimate, created_at
                   FROM token_usage
                   WHERE session_id = ? AND created_at >= ? AND created_at <= ?""",
                (session_id, _turn_usage_bound(win_lo_ms), _turn_usage_bound(win_hi_ms + 1000)),
            )
        ]

    for msg in msgs:
        msg["_ms"] = _turn_stamp_to_ms(msg["created_at"])
        msg["_meta"], _ = _turn_json_body(msg["metadata"])
    _turn_assign(msgs, starts, his, next_start_ms, win_lo_ms)
    _turn_pin_graded(msgs, page)

    for row in usage_rows:
        row["_ms"] = _turn_stamp_to_ms(row["created_at"])
    _turn_assign(usage_rows, starts, his, next_start_ms, win_lo_ms)

    by_turn: dict[int, list[dict]] = {t["turn_id"]: [] for t in page}
    for row in log_rows:
        if row["turn_id"] in by_turn:
            by_turn[row["turn_id"]].append(row)
    msgs_by_turn: dict[int, list[dict]] = {t["turn_id"]: [] for t in page}
    for msg in msgs:
        if msg["_turn"] is not None:
            msgs_by_turn[page[msg["_turn"]]["turn_id"]].append(msg)
    usage_by_turn: dict[int, list[dict]] = {t["turn_id"]: [] for t in page}
    for row in usage_rows:
        if row["_turn"] is not None:
            usage_by_turn[page[row["_turn"]]["turn_id"]].append(row)

    turns = [
        _turn_record(
            entry,
            by_turn[entry["turn_id"]],
            msgs_by_turn[entry["turn_id"]],
            usage_by_turn[entry["turn_id"]],
            now_ms,
            checks_apply,
        )
        for entry in reversed(page)
        if by_turn[entry["turn_id"]]
    ]
    return {"session_id": session_id, "count": len(turns), "has_more": has_more, "turns": turns}


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


def add_message(
    session_id: str,
    role: str,
    content: str = "",
    tool_call_id: str | None = None,
    tool_calls: str | None = None,
    partial: int = 0,
    token_count: int | None = None,
    idempotency_key: str | None = None,
    latency_ms: int | None = None,
    metadata: str | None = None,
    question_id: str | None = None,
    question_answer: str | None = None,
    reasoning: str | None = None,
) -> int:
    """Insert a message. Returns message ID.

    `reasoning` is the model's thinking for an assistant row (schema v46). It
    is stored apart from `content` and never indexed, so search, char_count
    and every reader of the answer stay answer-only.
    """
    with connect_sessions() as conn:
        if question_id is not None:
            answered = conn.execute(
                "UPDATE questions SET answer = ?, answered_at = ? "
                "WHERE id = ? AND session_id = ? AND answered_at IS NULL",
                (question_answer, _now(), question_id, session_id),
            )
            if answered.rowcount != 1:
                raise ValueError("Question already handled")
        cur = conn.execute(
            """INSERT INTO messages (session_id, role, content, tool_call_id,
               tool_calls, char_count, token_count, partial, idempotency_key,
               latency_ms, metadata, reasoning, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                role,
                content,
                tool_call_id,
                tool_calls,
                len(content),
                token_count,
                partial,
                idempotency_key,
                latency_ms,
                metadata,
                reasoning or None,
                _now(),
            ),
        )
        msg_id = cur.lastrowid
        # Keep messages_fts in sync
        if role in ("user", "assistant", "tool") and len(content) > 10:
            try:
                # Never for an incognito session: the index is shared, and a
                # word deleted from it can stay in its segments until a merge.
                # INSERT ... SELECT, so the check and the write are one statement.
                conn.execute(
                    "INSERT INTO messages_fts (rowid, session_id, role, content) "
                    "SELECT ?, ?, ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM sessions WHERE id = ? AND incognito_root IS NOT NULL)",
                    (msg_id, session_id, role, content, session_id),
                )
            except Exception as e:
                logger.debug("FTS insert skipped for message %d: %s", msg_id, e)
        return msg_id


def get_messages(session_id: str, last: int | None = None, before_id: int | None = None) -> list[dict]:
    """Return messages oldest-first. With `last`, only the newest N rows
    (still oldest-first) — tail consumers (reflect, post-hooks, approval
    checks) should pass it instead of loading the whole transcript: this
    runs synchronously on the event loop and tool results can be 100s of
    KB each. `before_id` (with `last`) pages further back: the newest N
    rows whose id is < before_id."""
    with connect_sessions() as conn:
        if last is not None:
            if before_id is not None:
                rows = conn.execute(
                    """SELECT * FROM (
                           SELECT * FROM messages WHERE session_id = ? AND id < ?
                           ORDER BY created_at DESC, id DESC LIMIT ?
                       ) ORDER BY created_at, id""",
                    (session_id, before_id, last),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM (
                           SELECT * FROM messages WHERE session_id = ?
                           ORDER BY created_at DESC, id DESC LIMIT ?
                       ) ORDER BY created_at, id""",
                    (session_id, last),
                ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, id",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def count_messages(session_id: str, before_id: int | None = None) -> int:
    """How many messages the session holds. With `before_id`, only those
    older than that row — which is exactly "is there another page behind
    this one" for the transcript's prepend-only paging."""
    with connect_sessions() as conn:
        if before_id is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE session_id = ? AND id < ?",
                (session_id, before_id),
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS c FROM messages WHERE session_id = ?", (session_id,)).fetchone()
        return int(row["c"]) if row else 0


def count_messages_and_compactions(session_id: str) -> tuple[int, int]:
    """(messages, compaction markers) for one session, as one aggregate.

    The context-status endpoint used to read the whole transcript a second
    time — after `compile_context` had already read it once — purely to
    produce these two integers. On a 1,201-message session that materialized
    2.4 MB of content to count rows. `idx_messages_session_role` covers both
    halves of this statement, so it never touches the content column at all:
    measured 7.00 ms -> 0.18 ms on that transcript.

    An unknown session id answers (0, 0), which is what "no rows" means;
    callers that need to distinguish it from a real empty session ask
    `get_session` first.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(role = 'compaction'), 0) AS compactions "
            "FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row:
            return (0, 0)
        return (int(row["total"]), int(row["compactions"]))


def get_last_message_at(session_id: str, role: str) -> str | None:
    """Return the created_at of the newest message with the given role
    (None if there are none). Cheap indexed lookup — avoids loading the
    whole transcript just to find one timestamp."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT MAX(created_at) AS ts FROM messages WHERE session_id = ? AND role = ?",
            (session_id, role),
        ).fetchone()
        return row["ts"] if row and row["ts"] else None


def get_message(message_id: int) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return dict(row) if row else None


def turn_has_final_answer(session_id: str, user_msg_id: int) -> bool:
    """True if the turn rooted at `user_msg_id` already wrote a text answer.

    A "final answer" is an assistant row carrying content but no tool_calls,
    tagged (via metadata.parent_user_msg_id, stamped by run_agent's
    _save_turn_msg) as belonging to this turn. Used by the rapid-fire
    combiner to decide whether folding a follow-up into this turn's user
    row can still be seen by the running agent loop.

    Deliberately conservative: the max_tokens length-continuation path also
    writes a no-tool_calls assistant row mid-turn, so this can read True
    slightly early. The caller treats True as "do not combine, queue a new
    turn instead", which is the safe direction — an extra turn rather than a
    silently dropped message.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT 1 FROM messages
               WHERE session_id = ?
                 AND role = 'assistant'
                 AND (tool_calls IS NULL OR tool_calls = '')
                 AND length(COALESCE(content, '')) > 0
                 AND json_extract(metadata, '$.parent_user_msg_id') = ?
               LIMIT 1""",
            (session_id, user_msg_id),
        ).fetchone()
        return row is not None


def turn_has_assistant_row(session_id: str, user_msg_id: int) -> bool:
    """True if any assistant row was written after `user_msg_id`.

    The exact condition get_orphaned_user_messages walks the sequence for, asked
    about one message: a user row with an assistant row behind it is answered
    work, one without is an orphan. Weaker than turn_has_final_answer, which
    wants a *text* answer tagged to this turn — a mid-round tool_calls row
    satisfies this and not that, which is the right split for cancellation:
    once the turn has said anything at all, recovery leaves it alone.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT 1 FROM messages
               WHERE session_id = ? AND role = 'assistant' AND id > ?
               LIMIT 1""",
            (session_id, int(user_msg_id)),
        ).fetchone()
        return row is not None


def set_message_delivery(session_id: str, message_ids: list[int], status: str) -> None:
    """Persist delivery independently of transcript adjacency. Only managed rows change."""
    if not message_ids:
        return
    with connect_sessions() as conn:
        conn.executemany(
            "UPDATE messages SET metadata = json_set(metadata, '$.delivery_status', ?) "
            "WHERE session_id = ? AND id = ? AND json_valid(metadata) "
            "AND json_extract(metadata, '$.delivery_status') IS NOT NULL "
            "AND (? != 'consumed' OR json_extract(metadata, '$.delivery_status') = 'pending')",
            [(status, session_id, mid, status) for mid in message_ids],
        )


def requeue_message_delivery(session_id: str, message_id: int) -> None:
    """An unread correction becomes its own queued request, with a new turn root."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE messages SET metadata = json_set(json_remove(metadata, '$.parent_user_msg_id'), "
            "'$.injected', json('false'), '$.delivery_status', 'pending') "
            "WHERE session_id = ? AND id = ? AND json_valid(metadata) "
            "AND json_extract(metadata, '$.delivery_status') = 'pending'",
            (session_id, message_id),
        )


def get_pending_user_message_ids(session_id: str) -> list[int]:
    """Ids of this session's user rows whose delivery is still pending.

    The narrow half of get_orphaned_user_messages, for the cancel path, which
    only ever wanted ids. The wide call materialised every row of the session
    — content included — and JSON-parsed each one in Python, on the event
    loop; a bulk purge of N sessions did N full transcript loads there.

    `id, metadata` is all this reads, and the metadata never leaves SQLite:
    the same two predicates the Python filter applied (delivery pending, not
    already stamped cancelled) are expressed as json_extract tests, so a row
    whose metadata is unparseable is skipped instead of raising out of a
    generator and costing the whole stamp.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id FROM messages
               WHERE session_id = ? AND role = 'user' AND json_valid(metadata)
                 AND json_extract(metadata, '$.delivery_status') = 'pending'
                 AND COALESCE(json_extract(metadata, '$.cancelled'), 0) = 0
               ORDER BY id""",
            (session_id,),
        ).fetchall()
    return [int(r["id"]) for r in rows]


def get_orphaned_user_messages(session_id: str) -> list[dict]:
    """Return user messages that have no subsequent assistant response.

    Scans the session's message sequence and returns any user message that is
    followed by another user message (or end-of-session) without an assistant
    message in between. These are turns the agent never handled — typically
    because the server restarted between the message being queued and
    _process_pending draining it.

    Injected user messages (metadata.injected=true) are skipped because they
    were inserted for mid-turn context, not as new conversation turns.

    Cancelled user messages (metadata.cancelled=true, stamped by
    mark_messages_cancelled) are skipped too: they were dropped on purpose,
    and recovery exists for work the harness lost, not work the user stopped.
    """
    import json as _json

    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
    orphans: list[dict] = []
    pending_user: dict | None = None
    for r in rows:
        m = dict(r)
        role = m.get("role", "")
        if role == "user":
            try:
                meta = _json.loads(m.get("metadata") or "{}")
                if meta.get("cancelled") or meta.get("delivery_status") in {"consumed", "settled", "cancelled"}:
                    continue
                if meta.get("delivery_status") == "pending":
                    # Explicit delivery survives even when an unrelated answer
                    # was appended later. Legacy rows retain adjacency recovery.
                    orphans.append(m)
                    continue
                if meta.get("injected"):
                    continue
            except Exception:
                pass
            if pending_user is not None:
                orphans.append(pending_user)
            pending_user = m
        elif role == "assistant":
            pending_user = None
    if pending_user is not None:
        orphans.append(pending_user)
    return orphans


def mark_messages_cancelled(message_ids: list[int]) -> int:
    """Stamp metadata.cancelled=true on each message. Returns rows changed.

    The stamp is the durable record that a message was dropped by a cancel
    rather than lost — orphan recovery reads it, and the transcript keeps the
    text either way. Merges into whatever metadata the row already carries
    (parent_user_msg_id, injected, model/cost stamps) instead of replacing it;
    a row whose metadata is NULL or unparseable starts from an empty object,
    which is the same thing every reader of this column already assumes.
    """
    if not message_ids:
        return 0
    import json as _json

    changed = 0
    with connect_sessions() as conn:
        for mid in message_ids:
            row = conn.execute("SELECT metadata FROM messages WHERE id = ?", (int(mid),)).fetchone()
            if row is None:
                continue
            try:
                meta = _json.loads(row["metadata"] or "{}")
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            if meta.get("cancelled"):
                continue
            meta["cancelled"] = True
            conn.execute("UPDATE messages SET metadata = ? WHERE id = ?", (_json.dumps(meta), int(mid)))
            changed += 1
    return changed


def delete_message(message_id: int) -> None:
    with connect_sessions() as conn:
        # Delete FTS entry first — if it fails, the message is still intact
        try:
            conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (message_id,))
        except Exception as e:
            logger.warning("FTS delete failed for message %d: %s", message_id, e)
        conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))


def delete_messages_from(session_id: str, from_id: int) -> None:
    """Delete all messages in session with id >= from_id."""
    with connect_sessions() as conn:
        try:
            conn.execute(
                "DELETE FROM messages_fts WHERE rowid IN (SELECT id FROM messages WHERE session_id = ? AND id >= ?)",
                (session_id, from_id),
            )
        except Exception as e:
            logger.warning("FTS batch delete failed for session %s from id %d: %s", session_id, from_id, e)
        conn.execute(
            "DELETE FROM messages WHERE session_id = ? AND id >= ?",
            (session_id, from_id),
        )


def update_message_content(message_id: int, content: str) -> None:
    """Replace a message's content in place. Keeps FTS index in sync.

    Used by the rapid-fire queue combiner: when several user messages land
    within a short window, the queue collapses them into one DB row whose
    content is rewritten to the formatted combined form. This is the one
    sanctioned mutation of a message body — all other writes go through
    add_message (append-only).
    """
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE messages SET content = ?, char_count = ? WHERE id = ?",
            (content, len(content), message_id),
        )
        # Keep FTS in sync — INSERT-OR-REPLACE is simpler than DELETE+INSERT
        try:
            conn.execute(
                "INSERT OR REPLACE INTO messages_fts (rowid, session_id, role, content) "
                "SELECT m.id, m.session_id, m.role, m.content FROM messages m "
                "JOIN sessions s ON s.id = m.session_id "
                "WHERE m.id = ? AND s.incognito_root IS NULL",
                (message_id,),
            )
        except Exception as e:
            logger.debug("FTS update skipped for message %d: %s", message_id, e)


def get_last_partial(session_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND partial = 1 ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def add_compaction(
    session_id: str,
    summary: str,
    compacted_up_to: int,
    original_count: int,
    coverage: dict | None = None,
) -> int:
    """Add a compaction marker message with metadata in dedicated column.

    ``coverage`` records what the summarizer was actually shown: the id range
    it covered, how many calls it took, and every body that reached it
    clipped. The boundary alone cannot say that — it is one id, and it used
    to be written for rows no summarizer had ever seen.
    """
    import json

    meta = json.dumps(
        {
            "compacted_up_to": compacted_up_to,
            "original_count": original_count,
            **({"coverage": coverage} if coverage else {}),
        }
    )
    with connect_sessions() as conn:
        cur = conn.execute(
            """INSERT INTO messages (session_id, role, content, metadata,
               char_count, partial, created_at)
               VALUES (?, 'compaction', ?, ?, ?, 0, ?)""",
            (session_id, summary, meta, len(summary), _now()),
        )
        return cur.lastrowid


def clear_messages_only(session_id: str) -> None:
    """Clear all messages but keep the session."""
    with connect_sessions() as conn:
        try:
            conn.execute(
                "DELETE FROM messages_fts WHERE rowid IN (SELECT id FROM messages WHERE session_id = ?)",
                (session_id,),
            )
        except Exception:
            pass
        conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))


def search_messages_fts(
    query: str,
    limit: int = 15,
    exclude_session: str = "",
    include_session: str = "",
) -> list[dict]:
    """FTS5 search across session messages. Returns ranked results with session context.

    Filter semantics (mutually exclusive — `include_session` wins if both set):
      - include_session=""   → search all sessions (with optional exclude_session)
      - include_session=<id> → restrict to that single session (exclude_session ignored)
    """
    import logging
    import re

    # Wrap each word in `"..."` so FTS5 treats it as a literal phrase. This
    # neutralises every operator char in one shot: `:` (column syntax),
    # `-` (NOT, e.g. `Re-run` → "no such column: run"), `.` (syntax error),
    # `/`, `=`, `%`, `?`, plus the AND/OR/NOT/NEAR keywords. We still strip
    # the quote/bracket family because they break the wrapper itself, and
    # collapse commas to spaces so `"a,b"` doesn't become one phrase.
    clean = re.sub(r'["\'()\[\]{}]', " ", query)
    clean = clean.replace(",", " ")
    words = [w for w in clean.split() if len(w) >= 2]
    if not words:
        return []
    fts_query = " OR ".join(f'"{w}"' for w in words)

    log = logging.getLogger("pernix.db")
    if include_session and exclude_session:
        # include wins; surface a soft warning so callers learn the precedence.
        log.warning("search_messages_fts called with both include_session and exclude_session — include wins")

    with connect_sessions() as conn:
        sql = """
            SELECT f.rowid as msg_id, f.session_id, f.role, f.content,
                   s.title as session_title, s.session_type,
                   s.space_id as session_space_id,
                   s.archived_at as session_archived_at,
                   s.created_at as session_created_at,
                   s.updated_at as session_updated_at,
                   bm25(messages_fts, 1.0) as score
            FROM messages_fts f
            LEFT JOIN sessions s ON f.session_id = s.id
            WHERE messages_fts MATCH ?
              AND f.role IN ('user', 'assistant', 'tool')
              AND (s.incognito_root IS NULL OR s.incognito_root = ?)
        """
        # An incognito session's messages are found only by a search made
        # from inside that same session. Every other search, the sidebar's
        # included, runs as if they were not there.
        from core import incognito

        params: list = [fts_query, incognito.active_root() or ""]

        if include_session:
            sql += " AND f.session_id = ?"
            params.append(include_session)
        elif exclude_session:
            sql += " AND f.session_id != ?"
            params.append(exclude_session)

        sql += " ORDER BY score LIMIT ?"
        params.append(limit)

        try:
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "msg_id": r["msg_id"],
                    "session_id": r["session_id"],
                    "session_title": r["session_title"] or "untitled",
                    "session_type": r["session_type"] or "normal",
                    "session_space_id": r["session_space_id"],
                    # Search is the one surface an archived session still
                    # appears on — that is the promise archiving makes — so
                    # the hit has to say which of them are archived.
                    "session_archived": bool(r["session_archived_at"]),
                    "session_created_at": (r["session_created_at"] or "")[:16],
                    "session_updated_at": (r["session_updated_at"] or "")[:16],
                    "role": r["role"],
                    "content": (r["content"] or "")[:300],
                    "score": abs(r["score"]),
                }
                for r in rows
            ]
        except sqlite3.OperationalError as e:
            # Most likely FTS5 query syntax error (rare special chars slip through)
            # or missing FTS table on a fresh DB. Log so the agent isn't lied to
            # via a silent empty result.
            log.warning("search_messages_fts SQL error (query=%r): %s", fts_query, e)
            return []
        except Exception as e:
            log.warning("search_messages_fts unexpected error: %s", e)
            return []


def resolve_session_id(prefix_or_id: str) -> str | None:
    """Resolve a session id, accepting either the full id or an unambiguous prefix.

    Returns the full session id on a unique match, or None if the prefix matches
    zero or more than one session. Used by tools that accept agent-supplied ids
    where the agent may copy back the 8/12-char prefix it saw in tool output.
    """
    if not prefix_or_id:
        return None
    with connect_sessions() as conn:
        # Exact match wins regardless of length.
        row = conn.execute("SELECT id FROM sessions WHERE id = ?", (prefix_or_id,)).fetchone()
        if row:
            return row["id"]
        # Prefix match — only accept unambiguous resolution.
        rows = conn.execute(
            "SELECT id FROM sessions WHERE id LIKE ? LIMIT 2",
            (prefix_or_id + "%",),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]
        return None


def recent_termination_reasons(session_id: str, limit: int = 3) -> list[str]:
    """Most recent N non-null termination_reason values for the session, newest-first.

    Used by reflect to detect ceiling-loops: if termination_reason has been
    'round_ceiling' on the current turn AND a prior turn, the agent is hitting
    the same hard wall and reflect should escalate.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT termination_reason FROM session_state_log
               WHERE session_id = ? AND termination_reason IS NOT NULL
               ORDER BY id DESC LIMIT ?""",
            (session_id, limit),
        ).fetchall()
        return [r["termination_reason"] for r in rows]


def ledger_anchor(session_id: str, before_msg_id: int) -> str | None:
    """Timestamp of the last message before this turn's user message — the
    'since when' for the turn-boundary ledger. None on a session's first
    turn (the caller falls back to the session's created_at)."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT created_at FROM messages WHERE session_id = ? AND id < ? ORDER BY id DESC LIMIT 1",
            (session_id, before_msg_id),
        ).fetchone()
        return row["created_at"] if row else None


def ledger_snapshot(session_id: str, anchor_iso: str) -> dict:
    """Everything that changed around this session since `anchor_iso` — the
    read side of the turn-boundary ledger (agent-ergonomics plan, Tier 1).

    Every group is bounded and best-effort: a group whose table or column is
    missing (older DB, feature off) contributes an empty list rather than
    sinking the snapshot. All data already exists in these tables; this is
    composition, not new plumbing.
    """
    out: dict = {
        "finished_workers": [],
        "finished_jobs": [],
        "finished_rlm": [],
        "inflight": {},
        "last_verdict": None,
        "open_questions": [],
        "boot": {},
    }
    with connect_sessions() as conn:
        try:
            out["finished_workers"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT id, title, updated_at FROM sessions
                       WHERE parent_session_id = ? AND session_type = 'worker'
                         AND state_v2 = 'idle_ready' AND updated_at > ?
                       ORDER BY updated_at DESC LIMIT 4""",
                    (session_id, anchor_iso),
                ).fetchall()
            ]
        except Exception:
            pass
        try:
            out["finished_jobs"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT id, name, command, state, exit_code FROM jobs
                       WHERE session_id = ? AND finished_at > ?
                       ORDER BY finished_at DESC LIMIT 3""",
                    (session_id, anchor_iso),
                ).fetchall()
            ]
        except Exception:
            pass
        try:
            out["finished_rlm"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT run_id, status FROM rlm_runs
                       WHERE session_id = ? AND finished_at > ?
                       ORDER BY finished_at DESC LIMIT 2""",
                    (session_id, anchor_iso),
                ).fetchall()
            ]
        except Exception:
            pass
        try:
            busy = "('scouting', 'processing', 'compacting', 'awaiting_workers')"
            out["inflight"] = {
                "workers": conn.execute(
                    f"SELECT COUNT(*) c FROM sessions WHERE session_type = 'worker' AND state_v2 IN {busy}"
                ).fetchone()["c"],
                "jobs": conn.execute("SELECT COUNT(*) c FROM jobs WHERE state = 'running'").fetchone()["c"],
                "rlm": conn.execute("SELECT COUNT(*) c FROM rlm_runs WHERE status = 'running'").fetchone()["c"],
                "cron": conn.execute(
                    f"SELECT COUNT(*) c FROM sessions WHERE session_type = 'cron' AND state_v2 IN {busy}"
                ).fetchone()["c"],
            }
        except Exception:
            pass
        try:
            row = conn.execute(
                """SELECT verdict, failure_cause, payload_json, created_at FROM post_mortems
                   WHERE session_id = ? AND created_at > ?
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id, anchor_iso),
            ).fetchone()
            out["last_verdict"] = dict(row) if row else None
        except Exception:
            pass
        try:
            out["open_questions"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT question, created_at FROM questions
                       WHERE session_id = ? AND answered_at IS NULL
                       ORDER BY created_at DESC LIMIT 2""",
                    (session_id,),
                ).fetchall()
            ]
        except Exception:
            pass
    try:
        out["boot"] = {
            "at": get_snooze_state("app_last_boot_at") or "",
            "was_deploy": get_snooze_state("app_last_boot_was_deploy") == "1",
            "stamp": get_snooze_state("app_version_seen") or "",
        }
    except Exception:
        pass
    return out


def get_message_context(session_id: str, message_id: int, window: int = 2) -> list[dict]:
    """Get a message and its surrounding context (window messages before/after)."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id, role, content FROM messages
               WHERE session_id = ? AND id BETWEEN ? AND ?
               AND role IN ('user', 'assistant', 'tool')
               ORDER BY id""",
            (session_id, message_id - window, message_id + window),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Token Usage
# ---------------------------------------------------------------------------


def add_token_usage(
    session_id: str,
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cost_estimate: float | None = None,
    source: str = "provider",
    provider: str = "",
    goal_id: int | None = None,
    requested_model: str | None = None,
    routing_reason: str = "unknown",
    failure_reason: str | None = None,
) -> None:
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO token_usage (session_id, model, prompt_tokens,
               completion_tokens, total_tokens, cache_read_tokens,
               cache_write_tokens, cost_estimate, source, provider, goal_id,
               requested_model, routing_reason, failure_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                model,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                cache_read_tokens,
                cache_write_tokens,
                cost_estimate,
                source,
                provider,
                goal_id,
                requested_model,
                routing_reason,
                failure_reason,
            ),
        )


def get_session_usage(session_id: str) -> dict:
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT COALESCE(SUM(prompt_tokens), 0) as prompt,
                      COALESCE(SUM(completion_tokens), 0) as completion,
                      COALESCE(SUM(total_tokens), 0) as total,
                      COALESCE(SUM(cache_read_tokens), 0) as cache_read,
                      COALESCE(SUM(cache_write_tokens), 0) as cache_write,
                      COALESCE(SUM(cost_estimate), 0) as cost,
                      COUNT(*) as calls
               FROM token_usage WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
        return dict(row) if row else {}


def session_token_usage_since(
    session_id: str, since_iso: str, until_iso: str = "", until_exclusive: bool = False
) -> dict:
    """Token totals for one session inside a time window — the turn window.

    Reflect stamps this into the post-mortem as turn_metrics: the turn's
    user message created_at is the start anchor (retries included — they
    are part of what the turn cost) and the turn's LAST message is the end
    anchor. The end bound matters for deferred reflect, which grades
    minutes after the turn: without it the window would swallow the
    deferred delay and any next turn already running.
    token_usage.created_at is a SQLite CURRENT_TIMESTAMP ("YYYY-MM-DD
    HH:MM:SS", UTC); message stamps are ISO with offset — normalize the
    anchors to the same shape for comparison.

    until_exclusive drops rows stamped in the bound's own second: the bound
    is then the next turn's first row, and its usage is not this turn's.
    """
    anchor = str(since_iso).replace("T", " ")[:19]
    clauses = "session_id = ? AND created_at >= ?"
    params: list = [session_id, anchor]
    if until_iso:
        clauses += " AND created_at < ?" if until_exclusive else " AND created_at <= ?"
        params.append(str(until_iso).replace("T", " ")[:19])
    with connect_sessions() as conn:
        row = conn.execute(
            f"""SELECT COALESCE(SUM(total_tokens), 0) as total,
                      COUNT(*) as calls
               FROM token_usage WHERE {clauses}""",
            params,
        ).fetchone()
        return dict(row) if row else {}


def session_last_message_at(session_id: str, after_id: int) -> str | None:
    """created_at of the last message of the TURN opened by message
    `after_id` — the turn-end anchor for turn_metrics.

    "The turn" ends before the next user-role message: a deferred reflect
    grade runs minutes later, by which time the next turn may already have
    rows, and the newest-message shortcut would swallow them.
    """
    with connect_sessions() as conn:
        nxt = conn.execute(
            "SELECT MIN(id) FROM messages WHERE session_id = ? AND id > ? AND role = 'user'",
            (session_id, int(after_id)),
        ).fetchone()
        next_user_id = nxt[0] if nxt else None
        q = "SELECT created_at FROM messages WHERE session_id = ? AND id > ?"
        params: list = [session_id, int(after_id)]
        if next_user_id is not None:
            q += " AND id < ?"
            params.append(int(next_user_id))
        row = conn.execute(q + " ORDER BY id DESC LIMIT 1", params).fetchone()
    return str(row[0]) if row and row[0] else None


def turn_end_bound(session_id: str, root_msg_id: int) -> str | None:
    """created_at of the first later user row the user actually sent, or None.

    The turn-metrics end bound. Injected user-role rows (steer corrections,
    worker and sibling messages, harness notes, the resume row) arrive
    inside the turn, so they do not end it; the same rule as the reasoning
    echo floor. A row still waiting in the queue (delivery_status "pending")
    has not started a turn, so it does not end this one either: it was
    saved when the user typed it, mid-turn. None means the turn is still the
    newest one.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT created_at FROM messages
               WHERE session_id = ? AND id > ? AND role = 'user'
                 AND COALESCE(CASE WHEN json_valid(metadata)
                     THEN json_extract(metadata, '$.injected') END, 0) = 0
                 AND COALESCE(CASE WHEN json_valid(metadata)
                     THEN json_extract(metadata, '$.delivery_kind') END, '') != 'correction'
                 AND COALESCE(CASE WHEN json_valid(metadata)
                     THEN json_extract(metadata, '$.delivery_status') END, '') != 'pending'
               ORDER BY id LIMIT 1""",
            (session_id, int(root_msg_id)),
        ).fetchone()
    return str(row[0]) if row and row[0] else None


def mark_message_interjection(session_id: str, message_id: int) -> None:
    """Stamp a user row as the start of an interjection turn.

    An interjection runs while the session's task is parked on its workers.
    The mark is what lets the parked task's record leave that turn's usage
    out (interjection_windows)."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE messages SET metadata = json_set(CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END, "
            "'$.interjection', json('true')) WHERE session_id = ? AND id = ? AND role = 'user'",
            (session_id, int(message_id)),
        )


def interjection_windows(session_id: str, root_msg_id: int, last_leg_msg_id: int) -> list[tuple[str, str]]:
    """(start, end) stamps of the interjection turns inside a multi-leg task.

    Between the row that opened the task and the row of its last leg, each
    run of interjection turns starts at its first marked row and ends at the
    next row that starts a leg of the task (a resume, a timeout note, an
    answer). Injected rows belong to whichever turn was running."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id, created_at, metadata FROM messages
               WHERE session_id = ? AND role = 'user' AND id > ? AND id <= ? ORDER BY id""",
            (session_id, int(root_msg_id), int(last_leg_msg_id)),
        ).fetchall()
    windows: list[tuple[str, str]] = []
    start: str | None = None
    for r in rows:
        try:
            meta = json.loads(r["metadata"] or "{}") or {}
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if meta.get("interjection"):
            if start is None:
                start = str(r["created_at"] or "")
            continue
        if meta.get("injected") or meta.get("delivery_kind") == "correction":
            continue
        if meta.get("delivery_status") == "pending":
            continue  # still queued: it has started no turn
        if start:
            windows.append((start, str(r["created_at"] or "")))
        start = None
    return [(a, b) for a, b in windows if a and b]


def turn_agent_model(session_id: str, turn_user_msg_id: int) -> str | None:
    """The model that wrote the turn opened by `turn_user_msg_id`.

    Read from the turn's own assistant rows, which record the model of each
    call. A deferred grade runs minutes after the turn, and by then the user
    may have switched the session to another model (session 7fdaf04b6918: a
    Qwen turn was filed under the paid model picked three minutes later).
    """
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT json_extract(metadata, '$.model') FROM messages "
            "WHERE session_id = ? AND role = 'assistant' AND id > ? "
            "AND json_valid(metadata) "
            "AND json_extract(metadata, '$.parent_user_msg_id') = ? "
            "AND json_extract(metadata, '$.model') IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (session_id, int(turn_user_msg_id), int(turn_user_msg_id)),
        ).fetchone()
    return str(row[0]) if row and row[0] else None


def token_usage_by_model_since(since_iso: str, until_iso: str | None = None) -> list[dict]:
    """Recorded streaming usage, grouped by route provenance and session.

    Legacy rows remain unknown; a model name alone never proves failover.
    """
    anchor = str(since_iso).replace("T", " ")[:19]
    until = str(until_iso or _now()).replace("T", " ")[:19]
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT model, provider, requested_model, routing_reason, failure_reason, session_id,
                      COALESCE(SUM(total_tokens), 0) as total, COUNT(*) as calls,
                      COALESCE(SUM(cost_estimate), 0) as cost
               FROM token_usage WHERE created_at >= ? AND created_at <= ?
               GROUP BY model, provider, requested_model, routing_reason, failure_reason, session_id
               ORDER BY total DESC""",
            (anchor, until),
        ).fetchall()
        return [dict(r) for r in rows]


# Rows the harness writes as user turns. They continue work the user
# started, so the scan goes back past them to the user's own message.
_SYNTHETIC_USER_PREFIXES = ("[Worker ", "[Watched workers have completed", "[goal continuation ", "[REFLECT")
_SYNTHETIC_KINDS = frozenset({"worker", "refine", "skill_change_sweep", "rlm_probe"})


def turn_user_rows(session_id: str, scan: int = 200) -> list[dict]:
    """The running turn's user rows, oldest first: the row that opened the
    turn plus the corrections sent after it.

    Harness-written rows (worker deliveries, worker resumes, goal
    continuations, reflect retries) are not the user's words: they are
    skipped and the scan goes on back to the message that started the work.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id, content, metadata, created_at FROM messages
               WHERE session_id = ? AND role = 'user' ORDER BY id DESC LIMIT ?""",
            (session_id, int(scan)),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        row = dict(r)
        try:
            meta = json.loads(row.get("metadata") or "{}") or {}
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        kind = meta.get("delivery_kind")
        content = row.get("content") or ""
        if kind in _SYNTHETIC_KINDS or content.startswith(_SYNTHETIC_USER_PREFIXES):
            continue
        out.append(row)
        if kind != "correction" and not meta.get("injected"):
            break
    return list(reversed(out))


def child_sessions_since(parent_id: str, since_iso: str) -> list[dict]:
    """Sessions spawned by `parent_id` at or after `since_iso`."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT id, model_override, created_at FROM sessions
               WHERE parent_session_id = ? AND created_at >= ? ORDER BY created_at""",
            (parent_id, since_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def turn_notice_count(session_id: str, root_msg_id: int) -> int:
    """System notices stamped for this turn only (metadata ephemeral_turn),
    leaving out the one-round kind (ephemeral_rounds)."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT metadata FROM messages WHERE session_id = ? AND role = 'system'
               AND id > ? AND metadata LIKE '%ephemeral_turn%'""",
            (session_id, int(root_msg_id)),
        ).fetchall()
    n = 0
    for r in rows:
        try:
            meta = json.loads(r["metadata"] or "{}")
        except (TypeError, ValueError):
            continue
        if (
            isinstance(meta, dict)
            and meta.get("ephemeral_turn") == int(root_msg_id)
            and not meta.get("ephemeral_rounds")
        ):
            n += 1
    return n


def set_session_reasoning_effort(session_id: str, effort: str | None) -> None:
    """Store a session's reasoning effort. Does not bump updated_at: like a
    rename or a pin, it must not change the session's place in the sidebar."""
    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET reasoning_effort = ? WHERE id = ?", (effort or None, session_id))


def record_model_selection(
    session_id: str, previous: str | None, selected: str | None, source: str = "user", persist: bool = True
) -> None:
    """Audit model choices; only session-scoped choices replace the durable pin."""
    with connect_sessions() as conn:
        if persist:
            conn.execute("UPDATE sessions SET model_override = ? WHERE id = ?", (selected, session_id))
        if previous != selected:
            conn.execute(
                """INSERT INTO model_selection_events
                   (session_id, previous_model, selected_model, source, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, previous, selected, source, _now()),
            )


def update_fallback_incident(body: str | None) -> bool:
    """Quietly refresh/resolve an incident, including an acknowledged one.

    Return true only when a new incident needs a notification. Dismissal does
    not permit reopening the same ongoing condition on the next poll.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id FROM notifications WHERE category='system.fallback_burn' AND resolved_at IS NULL"
        ).fetchall()
        if body is None:
            conn.execute(
                "UPDATE notifications SET resolved_at=? WHERE category='system.fallback_burn' AND resolved_at IS NULL",
                (_now(),),
            )
        elif rows:
            conn.execute(
                "UPDATE notifications SET body=?, updated_at=? WHERE id=? AND body<>?",
                (body, _now(), rows[0]["id"], body),
            )
        return body is not None and not rows


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


def add_question(
    session_id: str,
    question: str,
    session_title: str = "",
    session_type: str = "normal",
    context: str = "",
    urgency: str = "normal",
    question_type: str = "question",
) -> str:
    qid = _new_id()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO questions (id, session_id, session_title, session_type,
               question, context, urgency, question_type, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (qid, session_id, session_title, session_type, question, context, urgency, question_type, _now()),
        )
    return qid


def get_questions(session_id: str | None = None) -> list[dict]:
    """Pending (unanswered) questions. Answered rows stay in the table as an
    audit trail until pruned; queue consumers must not see them."""
    with connect_sessions() as conn:
        if session_id:
            rows = conn.execute(
                "SELECT * FROM questions WHERE session_id = ? AND answered_at IS NULL ORDER BY created_at",
                (session_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM questions WHERE answered_at IS NULL ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]


def delete_question(question_id: str) -> None:
    with connect_sessions() as conn:
        conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------


NOTIFICATION_TIERS = ("interrupt", "bell", "log")
# A row is "open" until the user dismisses it or its cause resolves.
_NOTIFICATION_OPEN = "dismissed_at IS NULL AND resolved_at IS NULL"
_NOTIFICATION_MAX_ROWS = 5000


def add_notification(
    session_id: str = "",
    title: str = "",
    body: str = "",
    urgency: str = "normal",
    dedup_key: str = "",
    *,
    category: str = "legacy",
    tier: str = "bell",
    subject: str = "",
    link: dict | None = None,
    coalesce: bool = False,
) -> str:
    """Insert a notification row.

    `dedup_key` suppresses repeats: the same key inserts at most once per
    UTC day (tracked in snooze_state — no schema change), for idle-loop
    producers that re-derive the same message on a fixed cadence. The FIRST
    notification of a day is byte-identical to the pre-dedup behavior; only
    the repeats are swallowed (returned id is "" then). Empty key = always
    insert (the old behavior).

    `category`/`tier`/`subject`/`link` come from core/notices.py, the one
    caller that should set them. `coalesce=True` folds a repeat of an OPEN
    (category, subject) row into that row — new text, `occurrences` + 1, unread
    again — instead of stacking a second one.
    """
    if dedup_key:
        marker = f"notify_dedup:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}:{dedup_key}"
        if get_snooze_state(marker):
            return ""
        set_snooze_state(marker, "1")
    now = _now()
    link_json = json.dumps(link) if link else None
    with connect_sessions() as conn:
        if coalesce and subject:
            row = conn.execute(
                f"SELECT id FROM notifications WHERE category = ? AND subject = ? AND {_NOTIFICATION_OPEN} "
                "ORDER BY created_at DESC LIMIT 1",
                (category, subject),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE notifications SET title = ?, body = ?, urgency = ?, tier = ?, updated_at = ?, "
                    "occurrences = occurrences + 1, read_at = NULL, link_json = COALESCE(?, link_json) WHERE id = ?",
                    (title, body, urgency, tier, now, link_json, row["id"]),
                )
                return row["id"]
        nid = _new_id()
        conn.execute(
            """INSERT INTO notifications
                   (id, session_id, title, body, urgency, created_at, category, tier, subject, link_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (nid, session_id, title, body, urgency, now, category, tier, subject, link_json),
        )
    return nid


def _notification_row(row) -> dict:
    d = dict(row)
    raw = d.pop("link_json", None)
    try:
        d["link"] = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        d["link"] = None
    cat = d.get("category") or "legacy"
    d["area"] = cat.split(".", 1)[0] if "." in cat else cat
    return d


def list_notifications(
    view: str = "bell", area: str | None = None, before: str | None = None, limit: int = 50
) -> list[dict]:
    """Newest first, bounded. view='bell' = open interrupt/bell rows (what needs
    a look); view='log' = every row in every state (the activity log)."""
    where, params = [], []
    if view == "bell":
        where.append(f"tier IN ('interrupt', 'bell') AND {_NOTIFICATION_OPEN}")
    if area:
        where.append("(category = ? OR category LIKE ?)")
        params += [area, f"{area}.%"]
    if before:
        where.append("created_at < ?")
        params.append(before)
    sql = "SELECT * FROM notifications"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, int(limit)))
    with connect_sessions() as conn:
        return [_notification_row(r) for r in conn.execute(sql, params).fetchall()]


def get_notifications(limit: int = 200) -> list[dict]:
    """The bell's contents, newest first, bounded — the bell renders a list, not an archive."""
    return list_notifications("bell", limit=limit)


def notification_counts() -> dict:
    """needs_you = open interrupt rows (the badge, alongside open questions);
    bell = open quiet rows (a dot); unread = rows never looked at (Activity)."""
    with connect_sessions() as conn:
        row = conn.execute(f"""SELECT
                   COALESCE(SUM(CASE WHEN tier = 'interrupt' AND {_NOTIFICATION_OPEN} THEN 1 ELSE 0 END), 0) AS needs_you,
                   COALESCE(SUM(CASE WHEN tier = 'bell' AND {_NOTIFICATION_OPEN} THEN 1 ELSE 0 END), 0) AS bell,
                   COALESCE(SUM(CASE WHEN read_at IS NULL THEN 1 ELSE 0 END), 0) AS unread
               FROM notifications""").fetchone()
        return {"needs_you": row["needs_you"], "bell": row["bell"], "unread": row["unread"]}


def dismiss_notification(notification_id: str) -> bool:
    """Soft dismiss: the row leaves the bell and stays in the activity log."""
    now = _now()
    with connect_sessions() as conn:
        cur = conn.execute(
            "UPDATE notifications SET dismissed_at = ?, read_at = COALESCE(read_at, ?) "
            "WHERE id = ? AND dismissed_at IS NULL",
            (now, now, notification_id),
        )
        return cur.rowcount > 0


def dismiss_all_notifications() -> int:
    """Clear the bell (every open interrupt/bell row); the log keeps them."""
    now = _now()
    with connect_sessions() as conn:
        cur = conn.execute(
            "UPDATE notifications SET dismissed_at = ?, read_at = COALESCE(read_at, ?) "
            f"WHERE tier IN ('interrupt', 'bell') AND {_NOTIFICATION_OPEN}",
            (now, now),
        )
        return cur.rowcount


def mark_notifications_read(ids: list[str] | None = None) -> int:
    """Mark rows read (all unread rows when ids is None)."""
    now = _now()
    with connect_sessions() as conn:
        if ids is None:
            cur = conn.execute("UPDATE notifications SET read_at = ? WHERE read_at IS NULL", (now,))
        else:
            ids = [str(i) for i in ids][:500]
            if not ids:
                return 0
            marks = ",".join("?" * len(ids))
            cur = conn.execute(
                f"UPDATE notifications SET read_at = ? WHERE read_at IS NULL AND id IN ({marks})", (now, *ids)
            )
        return cur.rowcount


def resolve_notifications(category: str, subject: str = "") -> int:
    """The cause went away: close open rows of this category (and subject,
    when given) so they leave the bell without the user clicking."""
    now = _now()
    sql = f"UPDATE notifications SET resolved_at = ? WHERE category = ? AND {_NOTIFICATION_OPEN}"
    params: list = [now, category]
    if subject:
        sql += " AND subject = ?"
        params.append(subject)
    with connect_sessions() as conn:
        return conn.execute(sql, params).rowcount


def delete_notification(notification_id: str) -> None:
    """Hard delete (tests, retention). The API dismisses softly instead."""
    with connect_sessions() as conn:
        conn.execute("DELETE FROM notifications WHERE id = ?", (notification_id,))


def prune_notifications(retention_days: int) -> int:
    """Delete notifications older than the retention window. Returns count.

    Until v3.1 nothing pruned this table — it only ever shrank by manual
    dismiss clicks while idle-loop producers refilled it on a cadence. Since
    v42 Dismiss keeps the row (it is the activity log), so this is the only
    thing that bounds it: the age cutoff, plus a hard row cap. An OPEN
    interrupt row is never pruned — it is still waiting on the user.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, retention_days))).isoformat()
    keep = f"NOT (tier = 'interrupt' AND {_NOTIFICATION_OPEN})"
    with connect_sessions() as conn:
        deleted = conn.execute(f"DELETE FROM notifications WHERE created_at < ? AND {keep}", (cutoff,)).rowcount
        deleted += conn.execute(
            f"DELETE FROM notifications WHERE {keep} AND id NOT IN "
            "(SELECT id FROM notifications ORDER BY created_at DESC, id DESC LIMIT ?)",
            (_NOTIFICATION_MAX_ROWS,),
        ).rowcount
        return deleted


# ---------------------------------------------------------------------------
# Push subscriptions
# ---------------------------------------------------------------------------


def upsert_push_subscription(endpoint: str, p256dh: str, auth: str) -> str:
    """Insert or update a push subscription (keyed by endpoint). Returns id."""
    sid = _new_id()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO push_subscriptions (id, endpoint, p256dh, auth, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(endpoint) DO UPDATE SET
                   p256dh=excluded.p256dh,
                   auth=excluded.auth,
                   created_at=excluded.created_at""",
            (sid, endpoint, p256dh, auth, _now()),
        )
    return sid


def get_push_subscriptions() -> list[dict]:
    with connect_sessions() as conn:
        rows = conn.execute("SELECT * FROM push_subscriptions").fetchall()
        return [dict(r) for r in rows]


def delete_push_subscription(endpoint: str) -> None:
    with connect_sessions() as conn:
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))


# ---------------------------------------------------------------------------
# Session Messages (inter-session)
# ---------------------------------------------------------------------------


def send_session_message(
    sender_id: str,
    recipient_id: str,
    message_type: str,
    payload: str,
) -> None:
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO session_messages (sender_id, recipient_id,
               message_type, payload, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (sender_id, recipient_id, message_type, payload, _now()),
        )


def add_cron_run(
    job_name: str,
    session_id: str | None = None,
    status: str = "running",
    fire_time: str | None = None,
) -> int:
    """Record a cron run. status='claimed' + fire_time implements
    claim-before-deliver: the row exists before the prompt is dispatched, so
    a crash between claim and dispatch is visible (and never replayed) at the
    next startup."""
    with connect_sessions() as conn:
        cur = conn.execute(
            "INSERT INTO cron_runs (job_name, session_id, started_at, status, fire_time) VALUES (?, ?, ?, ?, ?)",
            (job_name, session_id, _now(), status, fire_time),
        )
        return cur.lastrowid


def update_cron_run(run_id: int, status: str, error: str | None = None, session_id: str | None = None) -> None:
    """Advance a cron run's status. session_id, when given, back-fills the
    row — fresh-session jobs claim the run BEFORE the dispatch session
    exists, and without the back-fill the History tab's session link stayed
    NULL forever for every such run."""
    with connect_sessions() as conn:
        sid_sql = ", session_id = ?" if session_id else ""
        sid_arg = [session_id] if session_id else []
        if status in ("claimed", "running"):
            # Non-terminal transition — completed_at stays empty until the
            # run actually finishes.
            conn.execute(
                f"UPDATE cron_runs SET status = ?, error = ?{sid_sql} WHERE id = ?",
                (status, error, *sid_arg, run_id),
            )
        else:
            conn.execute(
                f"UPDATE cron_runs SET status = ?, error = ?, completed_at = ?{sid_sql} WHERE id = ?",
                (status, error, _now(), *sid_arg, run_id),
            )


def reconcile_uncertain_cron_runs() -> list[dict]:
    """Mark runs stuck in claimed/running as 'uncertain' — never replayed.

    Called at startup BEFORE the scheduler initializes. A 'claimed' row means
    the process died between claim and dispatch (the prompt may or may not
    have been sent); a 'running' row means it died mid-run. Either way the
    honest answer is "uncertain": report it, don't guess, don't re-send.
    Returns the affected rows so the caller can notify the user.
    """
    with connect_sessions() as conn:
        rows = conn.execute("SELECT * FROM cron_runs WHERE status IN ('claimed', 'running')").fetchall()
        affected = [dict(r) for r in rows]
        if affected:
            conn.execute(
                "UPDATE cron_runs SET status = 'uncertain', completed_at = ?, "
                "error = 'server restarted mid-run; outcome unknown, not replayed' "
                "WHERE status IN ('claimed', 'running')",
                (_now(),),
            )
        return affected


# ---------------------------------------------------------------------------
# Goals (adaptation plan 3b)
# ---------------------------------------------------------------------------


def create_goal(
    session_id: str,
    objective: str,
    token_budget: int | None = None,
    time_budget_s: int | None = None,
    continuation_budget: int = 0,
) -> int | None:
    """Create a goal. Returns None if the session already has an active one
    (one active goal per session — update or complete it first).

    The check and the insert are one BEGIN IMMEDIATE transaction. Without it
    the SELECT ran in autocommit — Python's sqlite3 in legacy isolation mode
    begins a transaction only before DML, so the read happened outside the
    transaction the INSERT opened, and two concurrent callers (this is
    reachable from an agent tool) both saw "no active goal" and both inserted.
    Same explicit-transaction pattern as the migration runner. The v26 partial
    unique index is the backstop: if a writer on another connection wins the
    race anyway, the INSERT raises IntegrityError and we honour the documented
    contract by returning None rather than surfacing a DB error to the agent.
    """
    with connect_sessions() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT id FROM session_goals WHERE session_id = ? "
                "AND status IN ('active', 'paused', 'budget_limited')",
                (session_id,),
            ).fetchone()
            if existing:
                conn.execute("ROLLBACK")
                return None
            cur = conn.execute(
                "INSERT INTO session_goals (session_id, objective, status, token_budget, time_budget_s, "
                "continuation_budget, started_at, updated_at) VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (session_id, objective[:4000], token_budget, time_budget_s, continuation_budget, _now(), _now()),
            )
            goal_id = cur.lastrowid
            conn.execute("COMMIT")
            return goal_id
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            return None
        except Exception:
            conn.execute("ROLLBACK")
            raise


def get_active_goal(session_id: str) -> dict | None:
    """The session's live goal (active/paused/budget_limited), if any."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM session_goals WHERE session_id = ? "
            "AND status IN ('active', 'paused', 'budget_limited') ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def get_goal(goal_id: int) -> dict | None:
    """One goal by id, whatever session owns it and whatever its status.

    The owner-scoped lookup above answers "what is THIS session working on",
    which is the right question for creating or mutating a goal. It is the
    wrong one for enforcement: a worker inherits its parent's goal id and
    bills the parent's goal, so budget checks must resolve the goal the spend
    is attributed to, not one the checking session happens to own.
    """
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM session_goals WHERE id = ?", (goal_id,)).fetchone()
        return dict(row) if row else None


def update_goal(goal_id: int, **fields) -> None:
    allowed = {"objective", "status", "token_budget", "time_budget_s", "continuation_budget", "continuations_used"}
    sets, params = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        return
    sets.append("updated_at = ?")
    params.append(_now())
    if fields.get("status") in ("complete", "error"):
        sets.append("completed_at = ?")
        params.append(_now())
    params.append(goal_id)
    with connect_sessions() as conn:
        conn.execute(f"UPDATE session_goals SET {', '.join(sets)} WHERE id = ?", params)


def goal_token_usage(goal_id: int) -> int:
    """Total tokens billed to this goal — flat SUM across all sessions
    (workers stamp the parent's goal_id at write time)."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) AS t FROM token_usage WHERE goal_id = ?",
            (goal_id,),
        ).fetchone()
        return int(row["t"]) if row else 0


# ---------------------------------------------------------------------------
# Goal continuation outbox (harness review 3.2.1 / H12)
# ---------------------------------------------------------------------------
#
# The debit was durable and the dispatch was not: continuations_used was
# written, then a synthetic PendingMessage was appended to an in-memory deque
# that nothing persists, and no boot path swept for the difference. A crash in
# between spent the allowance and ran nothing.
#
# These four functions are the whole outbox: enqueue (debit + insert in ONE
# transaction), claim (take ownership durably), settle (record what happened),
# recover (find rows a dead process left behind). Recovery is deliberately not
# a replay: a row left in `claimed` may have executed shell commands or written
# files, so it comes back marked `recovered` and its dispatcher prepends a
# verify-before-repeating instruction rather than re-running anything.

CONTINUATION_RECOVERY_LIMIT = 3


def enqueue_goal_continuation(
    session_id: str,
    goal_id: int,
    budget: int,
    prompt_for,
    checkpoint: str | None = None,
) -> dict | None:
    """Debit one continuation and enqueue it, atomically. None if refused.

    Refused when the goal is no longer active or its continuation allowance is
    spent — checked inside the same BEGIN IMMEDIATE that writes the debit, so
    two racing finalizers cannot both allocate ordinal N. The UNIQUE index on
    (goal_id, ordinal) is the backstop if one ever slips past on another
    connection: the INSERT raises and this returns None rather than
    double-spending. Same explicit-transaction pattern as create_goal.

    `prompt_for(ordinal, budget)` builds the user-visible text; it is called
    inside the transaction so the wording can name the ordinal it was actually
    allocated. `checkpoint` is a bounded reference to where the work stood —
    what recovery re-reads instead of trusting a bare "continue" instruction.
    """
    with connect_sessions() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            goal = conn.execute(
                "SELECT * FROM session_goals WHERE id = ? AND session_id = ?",
                (goal_id, session_id),
            ).fetchone()
            if not goal or goal["status"] != "active":
                conn.execute("ROLLBACK")
                return None
            used = int(goal["continuations_used"] or 0)
            if budget <= 0 or used >= budget:
                conn.execute("ROLLBACK")
                return None
            ordinal = used + 1
            prompt = prompt_for(ordinal, budget)
            conn.execute(
                "UPDATE session_goals SET continuations_used = ?, updated_at = ? WHERE id = ?",
                (ordinal, _now(), goal_id),
            )
            cur = conn.execute(
                "INSERT INTO goal_continuations "
                "(goal_id, session_id, ordinal, status, prompt, checkpoint, created_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?, ?)",
                (goal_id, session_id, ordinal, prompt, checkpoint, _now()),
            )
            row_id = cur.lastrowid
            conn.execute("COMMIT")
            return {
                "id": row_id,
                "goal_id": goal_id,
                "session_id": session_id,
                "ordinal": ordinal,
                "prompt": prompt,
                "checkpoint": checkpoint,
                "recovered": 0,
            }
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            logger.warning("Goal #%s: continuation ordinal collision — not double-debiting", goal_id)
            return None
        except Exception:
            conn.execute("ROLLBACK")
            raise


def claim_goal_continuation(continuation_id: int) -> dict | None:
    """Take durable ownership of a pending continuation. None if someone else
    already has it (or it was settled) — a duplicate dispatch attempt loses
    here rather than starting a second turn for the same ordinal."""
    with connect_sessions() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE goal_continuations SET status = 'claimed', claimed_at = ?, "
                "attempts = attempts + 1 WHERE id = ? AND status = 'pending'",
                (_now(), continuation_id),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return None
            row = conn.execute("SELECT * FROM goal_continuations WHERE id = ?", (continuation_id,)).fetchone()
            conn.execute("COMMIT")
            return dict(row) if row else None
        except Exception:
            conn.execute("ROLLBACK")
            raise


def settle_goal_continuation(continuation_id: int, status: str, outcome: str | None = None) -> None:
    """Record how a claimed continuation ended: 'dispatched' or 'abandoned'."""
    if status not in ("dispatched", "abandoned"):
        raise ValueError(f"not a settlement status: {status}")
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE goal_continuations SET status = ?, outcome = ?, settled_at = ? "
            "WHERE id = ? AND status IN ('pending', 'claimed')",
            (status, outcome, _now(), continuation_id),
        )


def get_goal_continuation(continuation_id: int) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM goal_continuations WHERE id = ?", (continuation_id,)).fetchone()
        return dict(row) if row else None


def recover_abandoned_continuations() -> list[dict]:
    """Rows a dead process left mid-flight, ready to be re-offered. Startup only.

    Two shapes, and the difference matters:

    `pending` — debited, never claimed. The turn cannot have started, so
    nothing was executed and the row goes back out unchanged.

    `claimed` — a dispatcher owned it when the process died. Whether it ran a
    shell command, wrote a file or called out is UNKNOWN, so it is returned
    to `pending` with `recovered = 1`. Its dispatcher prepends an instruction
    to re-read receipts and artifacts and continue from observed state; the
    harness replays nothing by itself. Same posture as
    reconcile_uncertain_cron_runs: report it, don't guess, don't re-send.

    A row that has been recovered CONTINUATION_RECOVERY_LIMIT times is
    abandoned instead — a crash loop must not replay forever.
    """
    with connect_sessions() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM goal_continuations WHERE status IN ('pending', 'claimed') ORDER BY id"
                ).fetchall()
            ]
            live: list[dict] = []
            for row in rows:
                if int(row["attempts"] or 0) >= CONTINUATION_RECOVERY_LIMIT:
                    conn.execute(
                        "UPDATE goal_continuations SET status = 'abandoned', outcome = ?, settled_at = ? WHERE id = ?",
                        (
                            f"abandoned after {row['attempts']} recovery attempts — "
                            "the process died on this continuation every time",
                            _now(),
                            row["id"],
                        ),
                    )
                    continue
                if row["status"] == "claimed":
                    conn.execute(
                        "UPDATE goal_continuations SET status = 'pending', recovered = 1 WHERE id = ?",
                        (row["id"],),
                    )
                    row["recovered"] = 1
                    row["status"] = "pending"
                live.append(row)
            conn.execute("COMMIT")
            return live
        except Exception:
            conn.execute("ROLLBACK")
            raise


def reconcile_orphan_goals() -> int:
    """Startup sweep: delete goal rows whose session no longer exists.

    delete_session removes a session's goal rows since 2026-12-08; this
    clears what older versions left behind. Returns the goals removed."""
    with connect_sessions() as conn:
        conn.execute("DELETE FROM goal_continuations WHERE session_id NOT IN (SELECT id FROM sessions)")
        cur = conn.execute("DELETE FROM session_goals WHERE session_id NOT IN (SELECT id FROM sessions)")
        return cur.rowcount or 0


def list_cron_runs(job_name: str | None = None, limit: int = 50) -> list[dict]:
    with connect_sessions() as conn:
        if job_name:
            rows = conn.execute(
                "SELECT * FROM cron_runs WHERE job_name = ? ORDER BY started_at DESC LIMIT ?",
                (job_name, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM cron_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def list_cron_runs_paginated(
    limit: int = 50,
    offset: int = 0,
    job_name: str | None = None,
) -> tuple[list[dict], int]:
    """Paginated cron run listing. Returns (rows, total_count)."""
    with connect_sessions() as conn:
        if job_name:
            total = conn.execute("SELECT COUNT(*) as cnt FROM cron_runs WHERE job_name = ?", (job_name,)).fetchone()[
                "cnt"
            ]
            rows = conn.execute(
                "SELECT * FROM cron_runs WHERE job_name = ? ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (job_name, limit, offset),
            ).fetchall()
        else:
            total = conn.execute("SELECT COUNT(*) as cnt FROM cron_runs").fetchone()["cnt"]
            rows = conn.execute(
                "SELECT * FROM cron_runs ORDER BY started_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows], total


def get_cron_run_stats(job_name: str) -> dict:
    """Get run count and last_run_at for a job."""
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT COUNT(*) as run_count, MAX(started_at) as last_run_at
               FROM cron_runs WHERE job_name = ?""",
            (job_name,),
        ).fetchone()
        return dict(row) if row else {"run_count": 0, "last_run_at": None}


def prune_cron_runs(max_age_days: int = 30, keep_per_job: int = 100) -> int:
    """Delete old cron run records. Returns count deleted."""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    with connect_sessions() as conn:
        cur = conn.execute(
            """DELETE FROM cron_runs
               WHERE started_at < ? AND id NOT IN (
                   SELECT id FROM cron_runs cr2
                   WHERE cr2.job_name = cron_runs.job_name
                   ORDER BY cr2.started_at DESC LIMIT ?
               )""",
            (cutoff, keep_per_job),
        )
        return cur.rowcount


def clear_cron_runs(job_name: str | None = None) -> int:
    """Delete completed/error cron run records. Preserves running jobs. Returns count deleted."""
    with connect_sessions() as conn:
        if job_name:
            cur = conn.execute(
                "DELETE FROM cron_runs WHERE job_name = ? AND status NOT IN ('running')",
                (job_name,),
            )
        else:
            cur = conn.execute(
                "DELETE FROM cron_runs WHERE status NOT IN ('running')",
            )
        return cur.rowcount


def list_session_ids_by_type_before(session_type: str, cutoff_iso: str) -> list[str]:
    """Ids of every session of one type not updated since the cutoff — a
    direct query, oldest first. The retention sweeps used to walk
    list_sessions(500), the 500 most RECENTLY updated rows, so once the
    table passed 500 the oldest sessions — the ones due for pruning — were
    the ones the sweep could not see."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id FROM sessions WHERE session_type = ? AND incognito_root IS NULL "
            "AND updated_at < ? ORDER BY updated_at",
            (session_type, cutoff_iso),
        ).fetchall()
        return [r["id"] for r in rows]


def watched_worker_ids() -> set[str]:
    """Worker ids some parent is still waiting on (state awaiting_workers)."""
    out: set[str] = set()
    with connect_sessions() as conn:
        rows = conn.execute("SELECT watched_worker_ids FROM sessions WHERE state_v2 = 'awaiting_workers'").fetchall()
    for r in rows:
        try:
            out.update(str(x) for x in json.loads(r["watched_worker_ids"] or "[]"))
        except (TypeError, ValueError):
            continue
    return out


def referenced_worker_ids() -> set[str]:
    """Every worker id a live session still holds a reference to.

    The narrower `watched_worker_ids()` reads only from parents currently in
    `awaiting_workers`, which made protection a function of what the parent
    happened to be doing at that second: a parent that had moved on to another
    step stopped protecting work it was still going to use. A reference is a
    reference whatever state the referrer is in.
    """
    out: set[str] = set()
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT watched_worker_ids FROM sessions WHERE watched_worker_ids IS NOT NULL "
            "AND watched_worker_ids NOT IN ('', '[]')"
        ).fetchall()
    for r in rows:
        try:
            out.update(str(x) for x in json.loads(r["watched_worker_ids"] or "[]"))
        except (TypeError, ValueError):
            continue
    return out


# A worker session at rest. Anything else — paused, awaiting_user, processing,
# cancelling, finalizing, and whatever a later migration adds — is work in
# progress, and work in progress is not retention residue. Enumerating the
# RESTING states rather than the busy ones is deliberate: a state added to the
# enum later should default to protected, not to deletable.
_WORKER_STATES_AT_REST = ("idle_ready",)


def mark_worker_result_consumed(worker_id: str) -> None:
    """Record that a parent has actually read this worker's result.

    Consumption is what starts the transcript's retention clock. Written once —
    the first read is the one that matters, and re-reading a report months
    later should not push its deletion further out.
    """
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE sessions SET result_consumed_at = ? WHERE id = ? AND result_consumed_at IS NULL",
            (_now(), worker_id),
        )


def mark_worker_abandoned(worker_id: str) -> None:
    """Record that the task this worker was doing was explicitly given up on."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE sessions SET abandoned_at = ? WHERE id = ? AND abandoned_at IS NULL",
            (_now(), worker_id),
        )


def list_prunable_worker_ids(cutoff_iso: str, horizon_iso: str, hold_cap_iso: str) -> list[str]:
    """Worker ids whose transcript may be deleted, oldest first.

    Age was the whole test before this: `session_type = 'worker' AND
    updated_at < cutoff`, with one exemption. A 90-day-old paused worker, one
    waiting on an answer, and a finished report nobody had collected were all
    equally deletable.

    A worker is prunable when it is past ``cutoff_iso``, nothing references it,
    and either

      * it is at rest and its result was consumed or its task abandoned — the
        work reached a resting place and the transcript is now residue, or
      * it is past ``horizon_iso``, the abandonment horizon, which is what
        keeps "protect the unread" from meaning "retain everything forever".

    A referenced worker is exempt from both: a live reference is a statement
    that the work is still wanted.

    So is a worker whose parent is still in use: a parent that is mid-turn,
    paused or waiting (any state but at rest), or one that was active inside
    the transcript window. Such a parent can still resume the worker or point
    the user at its transcript, and the sweep runs on every snooze cycle, so
    the worker's own age is not enough. The window for these workers opens
    once the parent has gone quiet too.

    The parent hold is bounded: it covers only a worker last active at or
    after ``hold_cap_iso``. A parent row can look busy for ever (a state that
    was never settled, a chat that is opened once a month), and without the
    bound each of its workers was kept for as long as it did. Past the cap a
    worker is judged on its own again. The reference hold is not affected.
    """
    referenced = referenced_worker_ids()
    placeholders = ",".join("?" * len(_WORKER_STATES_AT_REST))
    with connect_sessions() as conn:
        rows = conn.execute(
            f"""SELECT w.id FROM sessions w
                 WHERE w.session_type = 'worker' AND w.incognito_root IS NULL AND w.updated_at < ?
                   AND (
                        w.updated_at < ?
                        OR (COALESCE(w.state_v2, '') IN ({placeholders}, '')
                            AND (w.result_consumed_at IS NOT NULL OR w.abandoned_at IS NOT NULL))
                   )
                   AND (
                        w.updated_at < ?
                        OR NOT EXISTS (
                            SELECT 1 FROM sessions p
                             WHERE p.id = w.parent_session_id
                               AND (p.updated_at >= ?
                                    OR COALESCE(p.state_v2, '') NOT IN ({placeholders}, ''))
                        )
                   )
                 ORDER BY w.updated_at""",
            (
                cutoff_iso,
                horizon_iso,
                *_WORKER_STATES_AT_REST,
                hold_cap_iso,
                cutoff_iso,
                *_WORKER_STATES_AT_REST,
            ),
        ).fetchall()
    return [r["id"] for r in rows if r["id"] not in referenced]


def upsert_worker_manifest(manifest: dict) -> None:
    """Write a worker's result manifest. Raises on failure — by design.

    The caller deletes a transcript only once this has returned, so a storage
    error here has to be loud. The digest it replaces was wrapped in
    try/except, ran AFTER the delete loop, and fed on a per-row fetch that
    swallowed its own errors: it could not have blocked a deletion even if
    someone had wanted it to.
    """
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO worker_result_manifests
                 (worker_id, parent_session_id, title, worker_kind, created_at,
                  last_active_at, termination_reason, result, result_source, archived_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(worker_id) DO UPDATE SET
                 parent_session_id = excluded.parent_session_id,
                 title = excluded.title,
                 worker_kind = excluded.worker_kind,
                 created_at = excluded.created_at,
                 last_active_at = excluded.last_active_at,
                 termination_reason = excluded.termination_reason,
                 result = excluded.result,
                 result_source = excluded.result_source,
                 archived_at = excluded.archived_at""",
            (
                manifest["worker_id"],
                manifest.get("parent_session_id"),
                manifest.get("title") or "",
                manifest.get("worker_kind"),
                manifest.get("created_at"),
                manifest.get("last_active_at"),
                manifest.get("termination_reason"),
                manifest.get("result") or "",
                manifest.get("result_source") or "",
                manifest.get("archived_at") or _now(),
            ),
        )


def get_worker_manifest(worker_id: str) -> dict | None:
    """The archived result of a worker whose transcript retention removed."""
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM worker_result_manifests WHERE worker_id = ?", (worker_id,)).fetchone()
        return dict(row) if row else None


def delete_worker_manifests_before(cutoff_iso: str) -> int:
    """Expire result manifests archived before the cutoff. Returns the count."""
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM worker_result_manifests WHERE archived_at < ?", (cutoff_iso,))
        return cur.rowcount


def delete_old_dream_hypotheses(cutoff_iso: str, statuses: tuple[str, ...]) -> int:
    """Delete hypotheses in the given (terminal) statuses created before the
    cutoff. Returns the row count.

    Refuted and promoted rows that carry an evidence key are kept at any age:
    they are the settled-evidence ledger (dream_settled_evidence_keys,
    dream_evidence_key_exists). Deleting one lets the generator raise the
    same judged evidence set again. The ledger stops duplicates, so these
    rows grow only with distinct evidence sets.
    """
    if not statuses:
        return 0
    placeholders = ",".join("?" * len(statuses))
    with connect_sessions() as conn:
        cur = conn.execute(
            f"""DELETE FROM dream_hypotheses
                 WHERE status IN ({placeholders}) AND created_at < ?
                   AND NOT (status IN ('refuted', 'promoted') AND COALESCE(evidence_key, '') != '')""",
            (*statuses, cutoff_iso),
        )
        return cur.rowcount


def list_cron_sessions_before(max_age_days: int = 7) -> list[dict]:
    """Cron sessions the pruner would delete — the single criteria
    definition, shared with retention's distill-before-delete digest.

    Keyed on session_type = 'cron', the column the scheduler stamps on every
    session it creates — never on the title. The title is a display string
    the user and the LLM titler both control: the old `title LIKE 'Cron: %'`
    sweep cascade-deleted a normal session someone had renamed "Cron: …"
    after seven idle days, while the scheduler's own "Job test: …" sessions
    (also type cron) never matched and accumulated forever. Workers spawned
    by a cron run are type 'worker' and go with their parent via
    delete_session's cascade, so no parent clause is needed.
    """
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    with connect_sessions() as conn:
        # pinned exclusion: a user who pins a cron session is saying "keep
        # this run" — the sweep must not eat it.
        rows = conn.execute(
            "SELECT id, title, updated_at FROM sessions "
            "WHERE session_type = 'cron' AND updated_at < ? AND COALESCE(pinned, 0) = 0",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]


def prune_cron_sessions(max_age_days: int = 7) -> int:
    """Delete old auto-created cron sessions and their messages."""
    rows = list_cron_sessions_before(max_age_days)
    for r in rows:
        delete_session(r["id"])
    return len(rows)


# ---------------------------------------------------------------------------
# Schema Meta
# ---------------------------------------------------------------------------


def get_schema_version() -> int:
    with connect_sessions() as conn:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        return int(row["value"]) if row else 0


# ---------------------------------------------------------------------------
# Maintenance helpers
# ---------------------------------------------------------------------------


def cleanup_old_partials(max_age_hours: int = 1) -> int:
    """Delete partial messages older than max_age_hours. Returns count deleted."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM messages WHERE partial = 1 AND created_at < ?", (cutoff,))
        return cur.rowcount


def prune_orphaned_token_usage(max_age_days: int = 400) -> int:
    """Delete token_usage rows older than max_age_days.

    Rows whose session was deleted keep a NULL session_id (FK ON DELETE SET
    NULL) and are kept: they are the only record of what that work cost, and
    usage-by-model totals must not drop when a session is deleted. Incognito
    purges remove their own rows elsewhere.
    """
    from datetime import timedelta

    # created_at is SQLite's CURRENT_TIMESTAMP ("YYYY-MM-DD HH:MM:SS"); an
    # ISO "T" cutoff would compare wrong for rows written on the cutoff day.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
    with connect_sessions() as conn:
        # Rows billed to a LIVE goal are exempt: a long-lived goal must not
        # lose its accounting base to the retention TTL.
        live_goal = "(goal_id IS NULL OR goal_id NOT IN (SELECT id FROM session_goals WHERE status IN ('active', 'paused', 'budget_limited')))"
        cur = conn.execute(f"DELETE FROM token_usage WHERE created_at < ? AND {live_goal}", (cutoff,))
        return cur.rowcount or 0


def prune_old_session_messages(max_age_days: int = 7) -> int:
    """Delete read session_messages older than max_age_days."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    with connect_sessions() as conn:
        cur = conn.execute(
            "DELETE FROM session_messages WHERE read_at IS NOT NULL AND created_at < ?",
            (cutoff,),
        )
        return cur.rowcount or 0


def prune_old_questions(max_age_days: int = 7) -> int:
    """Delete questions older than max_age_days."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM questions WHERE created_at < ?", (cutoff,))
        return cur.rowcount or 0


def incremental_vacuum(pages: int = 100) -> None:
    if not isinstance(pages, int) or pages < 0 or pages > 10000:
        raise ValueError(f"Invalid vacuum pages value: {pages}")
    with connect_sessions() as conn:
        conn.execute(f"PRAGMA incremental_vacuum({pages})")


def checkpoint() -> None:
    with connect_sessions() as conn:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


# ---------------------------------------------------------------------------
# Snooze
# ---------------------------------------------------------------------------


def get_unreviewed_sessions(min_age_minutes: int = 10, limit: int = 5) -> list[dict]:
    """Get sessions eligible for Snooze catch-up distillation.

    Archived sessions are out: archiving is the user saying this
    conversation is finished, and spending a distillation call on it burns
    budget the live backlog wants."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=min_age_minutes)).isoformat()
    with connect_sessions() as conn:
        rows = conn.execute(
            f"""SELECT s.* FROM sessions s
               WHERE s.snooze_reviewed_at IS NULL
                 AND {SQL_SESSION_IS_IDLE}
                 AND s.updated_at < ?
                 AND s.archived_at IS NULL
                 AND s.incognito_root IS NULL
                 AND s.session_type != 'worker'
                 AND (
                     SELECT COUNT(*) FROM messages m
                     WHERE m.session_id = s.id
                       AND m.role IN ('user', 'assistant')
                       AND m.content != ''
                 ) >= 4
                 AND (
                     SELECT COALESCE(SUM(m.char_count), 0) FROM messages m
                     WHERE m.session_id = s.id
                       AND m.role IN ('user', 'assistant')
                 ) >= 500
               ORDER BY s.updated_at ASC
               LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_session_reviewed(session_id: str) -> None:
    """Mark a session as reviewed by Snooze."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE sessions SET snooze_reviewed_at = ? WHERE id = ?",
            (_now(), session_id),
        )


def session_has_llm_scout(session_id: str) -> bool:
    """True once a real scout plan exists: a failed scout may run again."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? AND role = 'scout' "
            "AND content LIKE '%\"from_fallback\": false%' LIMIT 1",
            (session_id,),
        ).fetchone()
    return row is not None


def get_distill_watermark(session_id: str) -> int:
    """Newest message id distillation has both extracted AND stored (v38).

    0 for a session that has never been distilled, and for a session id with
    no row — a distiller handed a synthetic transcript still has to run.
    """
    with connect_sessions() as conn:
        row = conn.execute("SELECT distilled_up_to FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return int(row["distilled_up_to"] or 0) if row else 0


def set_distill_watermark(session_id: str, msg_id: int) -> None:
    """Advance the distillation watermark. Never rewinds.

    Called only after a chunk's entries have been through the memory store,
    so a failed extraction or a failed write leaves the material uncovered
    and the next run picks it up again. Deliberately does not touch
    updated_at: distilling a session is not activity in it.
    """
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE sessions SET distilled_up_to = ? WHERE id = ? AND distilled_up_to < ?",
            (int(msg_id), session_id, int(msg_id)),
        )


def get_unrefined_sessions(min_idle_minutes: int = 10, limit: int = 1) -> list[dict]:
    """Sessions eligible for the snooze tail-end refine pass.

    Broader gate than the removed Activity-2b selector: no reflect verdict
    required. Refine looks at the whole transcript, so a smooth-running
    session (no reflect) or a 'pass with no deviation' session still
    qualifies.

    The watermark in ``snooze_state`` under ``refined:{session_id}`` stores
    the MAX message id refine saw (as text). A session becomes eligible
    again once it grows past that id — refine used to get exactly one shot
    per session, which it routinely spent while the session sat parked on an
    unanswered ask_user, hours before the interesting resolution existed
    (session 83dc931a8596 is the type specimen). Migration v32 converted the
    legacy ISO-timestamp watermarks to "processed up to now" so the fleet
    didn't re-refine its entire history on deploy.

    ``awaiting_user`` / ``awaiting_workers`` are deliberately NOT idle here,
    unlike SQL_SESSION_IS_IDLE: those are mid-task pauses, and grading half
    a story wastes refine's one call per cycle. The re-arm makes the wait
    safe — the session qualifies once it finishes and grows.

    Each returned row carries ``refine_max_message_id`` — the value the
    caller must stamp into the watermark after processing, so messages that
    arrive mid-refine aren't silently skipped.
    """
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=min_idle_minutes)).isoformat()
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT s.*,
                      (SELECT COALESCE(MAX(m.id), 0) FROM messages m
                       WHERE m.session_id = s.id) AS refine_max_message_id
               FROM sessions s
               WHERE (s.state_v2 IS NULL OR s.state_v2 IN
                      ('idle_ready', 'cancelling', 'finalizing'))
                 AND s.updated_at < ?
                 AND s.archived_at IS NULL
                 AND s.incognito_root IS NULL
                 AND s.session_type != 'worker'
                 AND NOT EXISTS (
                     SELECT 1 FROM snooze_state ss
                     WHERE ss.key = 'refined:' || s.id
                       AND CAST(ss.value AS INTEGER) >=
                           (SELECT COALESCE(MAX(m.id), 0) FROM messages m
                            WHERE m.session_id = s.id)
                 )
                 AND EXISTS (
                     SELECT 1 FROM messages m
                     WHERE m.session_id = s.id
                       AND m.role = 'user'
                       AND m.content != ''
                 )
                 AND EXISTS (
                     SELECT 1 FROM messages m
                     WHERE m.session_id = s.id
                       AND m.role = 'assistant'
                       AND m.content != ''
                 )
               ORDER BY s.updated_at ASC
               LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def get_snooze_state(key: str) -> str | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT value FROM snooze_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_snooze_state(key: str, value: str) -> None:
    with connect_sessions() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO snooze_state (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, _now()),
        )


# ---------------------------------------------------------------------------
# Post-mortems (Phase 2c): reflect-as-compiler artifact stream
# ---------------------------------------------------------------------------


def add_post_mortem(
    session_id: str,
    attempt: int,
    verdict: str,
    failure_cause: str,
    confidence: float,
    reflect_model: str,
    reflect_latency_ms: int,
    scout_viability: str | None,
    execution_mode: str | None,
    payload_json: str,
    outcome_source: str = "llm",
) -> str:
    """Insert a post-mortem row and return its id.

    payload_json carries the full ReflectResult + scout-report summary so
    snooze can re-derive anything the indexed columns don't expose.

    outcome_source is an indexed column as well as a payload key: the whole
    point of it is to be countable ("what share of our outcomes is anything
    better than the grader's own opinion?"), and that question should not
    require parsing every payload in the table.
    """
    pm_id = _new_id()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO post_mortems (
                id, session_id, created_at, attempt, verdict, failure_cause,
                confidence, reflect_model, reflect_latency_ms,
                scout_viability, execution_mode, payload_json, outcome_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                pm_id,
                session_id,
                _now(),
                attempt,
                verdict,
                failure_cause,
                float(confidence),
                reflect_model,
                reflect_latency_ms,
                scout_viability,
                execution_mode,
                payload_json,
                outcome_source or "llm",
            ),
        )
    return pm_id


def list_post_mortems(
    session_id: str | None = None, failure_cause: str | None = None, since_iso: str | None = None, limit: int = 100
) -> list[dict]:
    """Query post-mortems with optional filters. Newest first."""
    clauses = []
    params: list = []
    if session_id:
        clauses.append("session_id = ?")
        params.append(session_id)
    if failure_cause:
        clauses.append("failure_cause = ?")
        params.append(failure_cause)
    if since_iso:
        clauses.append("created_at >= ?")
        params.append(since_iso)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    with connect_sessions() as conn:
        rows = conn.execute(
            f"""SELECT * FROM post_mortems {where}
               ORDER BY created_at DESC LIMIT ?""",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def get_post_mortem(pm_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM post_mortems WHERE id = ?",
            (pm_id,),
        ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Ground truth (2026-09-04): the user's own verdict on a turn
# ---------------------------------------------------------------------------


def _mid(message_id) -> str:
    """Canonical string form of a message id.

    message_feedback.message_id is TEXT (the API addresses messages by path
    segment) while messages.id is an INTEGER, so "7" and 7 must not become two
    different rows.
    """
    try:
        return str(int(message_id))
    except (TypeError, ValueError):
        return str(message_id)


def upsert_message_feedback(session_id: str, message_id, signal: str, note: str = "") -> dict:
    """Record (or replace) the user's reaction to one assistant message."""
    now = _now()
    mid = _mid(message_id)
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO message_feedback (session_id, message_id, signal, note, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(message_id) DO UPDATE SET
                   session_id = excluded.session_id,
                   signal = excluded.signal,
                   note = excluded.note,
                   created_at = excluded.created_at""",
            (session_id, mid, signal, note or "", now),
        )
    return {"message_id": mid, "signal": signal, "note": note or "", "created_at": now}


def delete_message_feedback(session_id: str, message_id) -> bool:
    """Remove a reaction. True when a row was actually there."""
    with connect_sessions() as conn:
        cur = conn.execute(
            "DELETE FROM message_feedback WHERE session_id = ? AND message_id = ?",
            (session_id, _mid(message_id)),
        )
    return cur.rowcount > 0


def get_message_feedback(session_id: str, message_id) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM message_feedback WHERE session_id = ? AND message_id = ?",
            (session_id, _mid(message_id)),
        ).fetchone()
    return dict(row) if row else None


def list_message_feedback(session_id: str) -> list[dict]:
    """Every reaction in the session, oldest first — one page for the client."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT message_id, signal, note, created_at FROM message_feedback
               WHERE session_id = ? ORDER BY id""",
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def update_post_mortem_payload(pm_id: str, payload: dict) -> None:
    """Replace a post-mortem's payload. Used to record what a thumb applied."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE post_mortems SET payload_json = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False), pm_id),
        )


def list_unsynthesized_post_mortems(limit: int = 500) -> list[dict]:
    """Return post-mortems not yet processed by snooze synthesis, oldest first."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT * FROM post_mortems WHERE synthesized_at IS NULL
               ORDER BY created_at ASC LIMIT ?""",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_old_post_mortems(cutoff_iso: str) -> int:
    """Delete synthesized post-mortems older than cutoff. Returns rowcount.

    Only touches rows that have already been processed by synthesis — never
    prunes the unsynthesized backlog, regardless of age.
    """
    with connect_sessions() as conn:
        cur = conn.execute(
            "DELETE FROM post_mortems WHERE synthesized_at IS NOT NULL AND created_at < ?",
            (cutoff_iso,),
        )
        return cur.rowcount


def mark_post_mortems_synthesized(pm_ids: list[str]) -> int:
    """Mark post-mortems as processed. Returns rows updated. No-op on empty."""
    if not pm_ids:
        return 0
    placeholders = ",".join(["?"] * len(pm_ids))
    with connect_sessions() as conn:
        cur = conn.execute(
            f"UPDATE post_mortems SET synthesized_at = ? WHERE id IN ({placeholders})",
            [_now(), *pm_ids],
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Tool/skill performance counters (observed from post-mortems)
# ---------------------------------------------------------------------------
#
# One row per (signal_type, subject). Snooze upserts the "tool" rows from the
# per-call tool summary on each post-mortem; the Tools panel displays them.
#
# Active signal_types: "tool" (plus the aggregate "forced_followup" row).
# "skill" rows were counted from turn verdicts and went in migration v52.
# "execution_mode" rows may exist from prior runs — ignored going forward.


def recent_tool_outcomes(tool: str, days: int = 14) -> dict:
    """{calls, failures} for one tool over the last `days` of tool results.

    Reads the per-result metadata the agent stamps on tool rows (tool name,
    was_error, miss, unavailable, command_failed). Misses and by-design
    unavailability are not calls the tool could have got right, so they leave
    both counts. A shell command that ran and exited non-zero is a call the
    tool got right — it counts, but never as a failure of the tool.
    Rows written before the tool name was stamped are invisible, which is
    the point: this is the recent window, not the ledger.
    """
    with connect_sessions() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS calls,
                      COALESCE(SUM(CASE WHEN json_extract(metadata, '$.was_error') IN (1, 'true', 'True')
                                          AND COALESCE(json_extract(metadata, '$.command_failed'), 0) NOT IN (1, 'true', 'True')
                                         THEN 1 ELSE 0 END), 0) AS failures
               FROM messages
               WHERE role = 'tool'
                 AND created_at > datetime('now', ?)
                 AND json_extract(metadata, '$.tool') = ?
                 AND COALESCE(json_extract(metadata, '$.miss'), 0) NOT IN (1, 'true', 'True')
                 AND COALESCE(json_extract(metadata, '$.unavailable'), 0) NOT IN (1, 'true', 'True')""",
            (f"-{int(days)} days", tool),
        ).fetchone()
    return {"calls": int(row["calls"] or 0), "failures": int(row["failures"] or 0)}


def upsert_signal(
    signal_type: str,
    subject: str,
    delta_successes: int = 0,
    delta_failures: int = 0,
    payload_json: str = "{}",
    delta_reinforcements: int = 1,
) -> None:
    """Upsert a signal row. Adds deltas; reinforcements default to +1.

    Call once per observation (e.g. once per post-mortem that touches this
    subject). Pass delta_reinforcements=0 when adding outcome deltas to a
    subject whose usage was already counted elsewhere — double-counting the
    observation would inflate the denominator every ratio divides by. Does not touch user_approved.

    Nothing is counted for work done in an incognito session.
    """
    from core import incognito

    if incognito.is_active():
        return
    now = _now()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO scout_signals (
                signal_type, subject, reinforcements, successes, failures,
                first_seen_at, last_reinforced_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(signal_type, subject) DO UPDATE SET
                reinforcements = reinforcements + excluded.reinforcements,
                successes = successes + excluded.successes,
                failures = failures + excluded.failures,
                last_reinforced_at = excluded.last_reinforced_at,
                payload_json = excluded.payload_json""",
            (
                signal_type,
                subject,
                int(delta_reinforcements),
                int(delta_successes),
                int(delta_failures),
                now,
                now,
                payload_json,
            ),
        )


def get_signal(signal_type: str, subject: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM scout_signals WHERE signal_type = ? AND subject = ?",
            (signal_type, subject),
        ).fetchone()
    return dict(row) if row else None


def get_signals_by_subjects(subjects: list[tuple[str, str]]) -> list[dict]:
    """Lookup performance rows by a list of (signal_type, subject) pairs."""
    if not subjects:
        return []
    placeholders = ",".join(["(?, ?)"] * len(subjects))
    params: list = []
    for t, s in subjects:
        params.extend([t, s])
    with connect_sessions() as conn:
        rows = conn.execute(
            f"SELECT * FROM scout_signals WHERE (signal_type, subject) IN ({placeholders})",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def get_top_signals(
    since_iso: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Return tool and skill performance rows, newest-first.

    Excludes execution_mode rows (no longer tracked).
    limit is a safety cap.
    """
    clauses = ["signal_type IN ('tool', 'skill')"]
    params: list = []
    if since_iso:
        clauses.append("last_reinforced_at >= ?")
        params.append(since_iso)
    where = "WHERE " + " AND ".join(clauses)
    params.append(int(limit))
    with connect_sessions() as conn:
        rows = conn.execute(
            f"""SELECT * FROM scout_signals {where}
               ORDER BY last_reinforced_at DESC LIMIT ?""",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def delete_signal(signal_type: str, subject: str) -> bool:
    """Hard-delete a performance row (used for testing and manual cleanup)."""
    with connect_sessions() as conn:
        cur = conn.execute(
            "DELETE FROM scout_signals WHERE signal_type = ? AND subject = ?",
            (signal_type, subject),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# RLM runs (migration v18)
# ---------------------------------------------------------------------------


def create_rlm_run(
    run_id: str,
    session_id: str,
    task: str,
    source_desc: str,
    root_model: str,
    sub_model: str,
    input_chars: int,
    run_dir: str,
    parent_run_id: str | None = None,
    depth: int = 0,
    ui_session_id: str | None = None,
) -> None:
    """Insert an rlm_runs row with status='running'. run_dir is workspace-relative.
    ui_session_id links the run to its sidebar view session (None = no UI surface)."""
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO rlm_runs
               (run_id, session_id, parent_run_id, depth, status, task, source_desc,
                root_model, sub_model, input_chars, run_dir, ui_session_id, created_at)
               VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                session_id,
                parent_run_id,
                depth,
                task[:500],
                source_desc[:500],
                root_model,
                sub_model,
                int(input_chars),
                run_dir,
                ui_session_id,
                _now(),
            ),
        )


def finish_rlm_run(
    run_id: str,
    status: str,
    iterations: int,
    subcalls: int,
    answer_preview: str,
    error: str = "",
) -> None:
    """Record a run's terminal state (completed/iteration_cap/timeout/cancelled/
    budget_exhausted/failed)."""
    with connect_sessions() as conn:
        conn.execute(
            """UPDATE rlm_runs SET
               status = ?, iterations = ?, subcalls = ?,
               answer_preview = ?, error = ?, finished_at = ?
               WHERE run_id = ?""",
            (status, int(iterations), int(subcalls), answer_preview[:500], error[:1000], _now(), run_id),
        )


def get_unsurfaced_rlm_runs(session_id: str, limit: int = 3) -> list[dict]:
    """Terminal depth-0 runs whose outcome never reached the agent.

    A completed run's answer returns through the rlm_process call that made
    it (and is marked surfaced when that tool result is saved), so only
    non-completed terminal runs can be orphans. Nested runs (depth > 0)
    report to their parent engine, never to the session transcript.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT * FROM rlm_runs
               WHERE session_id = ? AND depth = 0
                 AND finished_at IS NOT NULL AND surfaced_at IS NULL
                 AND status NOT IN ('running', 'completed')
               ORDER BY finished_at DESC LIMIT ?""",
            (session_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_rlm_run_surfaced(run_id: str) -> None:
    """Record that the run's outcome reached the agent's transcript."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE rlm_runs SET surfaced_at = ? WHERE run_id = ? AND surfaced_at IS NULL",
            (_now(), run_id),
        )


def fail_orphaned_rlm_runs() -> int:
    """Mark rlm_runs rows stuck at status='running' as 'orphaned'.

    Called once at startup: a running
    row across a restart is by definition dead — the engine is synchronous and
    its child self-reaps when the server process goes away. Returns rows updated.
    """
    with connect_sessions() as conn:
        # Park the runs' sidebar view sessions first (same transaction) so
        # their dots stop pulsing on a run that will never finish.
        conn.execute("""UPDATE sessions SET state = 'idle'
               WHERE id IN (SELECT ui_session_id FROM rlm_runs
                            WHERE status = 'running' AND ui_session_id IS NOT NULL)""")
        cur = conn.execute(
            """UPDATE rlm_runs SET status = 'orphaned', finished_at = ?
               WHERE status = 'running' AND finished_at IS NULL""",
            (_now(),),
        )
        return cur.rowcount


def list_rlm_runs(session_id: str | None = None, limit: int = 20, space_id: str | None = None) -> list[dict]:
    """Return RLM runs, newest first. Optionally filter by owning session,
    or by SPACE (v33) — a join through sessions, so every run launched from
    any member session of the space is listed. space_id wins over session_id."""
    with connect_sessions() as conn:
        if space_id:
            rows = conn.execute(
                """SELECT r.* FROM rlm_runs r
                   JOIN sessions s ON s.id = r.session_id
                   WHERE s.space_id = ?
                   ORDER BY r.created_at DESC LIMIT ?""",
                (space_id, limit),
            ).fetchall()
        elif session_id:
            rows = conn.execute(
                """SELECT * FROM rlm_runs WHERE session_id = ?
                   ORDER BY created_at DESC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            # The list of every run never names one an incognito session made.
            rows = conn.execute(
                """SELECT r.* FROM rlm_runs r
                   LEFT JOIN sessions s ON s.id = r.session_id
                   WHERE s.incognito_root IS NULL
                   ORDER BY r.created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


def list_rlm_runs_before(cutoff_iso: str) -> list[dict]:
    """Runs created before the cutoff that are no longer running — retention
    candidates (the caller deletes the run dir, then the row). Root runs only:
    nested runs live inside their parent's dir and are removed with it."""
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT * FROM rlm_runs
               WHERE created_at < ? AND status != 'running' AND parent_run_id IS NULL
               ORDER BY created_at""",
            (cutoff_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def delete_rlm_run(run_id: str) -> int:
    """Delete a run row and any nested child rows. Returns rows deleted."""
    with connect_sessions() as conn:
        cur = conn.execute("DELETE FROM rlm_runs WHERE run_id = ? OR parent_run_id = ?", (run_id, run_id))
        return cur.rowcount


def get_rlm_run(run_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM rlm_runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None


def get_rlm_run_by_ui_session(ui_session_id: str) -> dict | None:
    """The run behind a session_type='rlm' view session (newest if several)."""
    with connect_sessions() as conn:
        row = conn.execute(
            "SELECT * FROM rlm_runs WHERE ui_session_id = ? ORDER BY created_at DESC LIMIT 1",
            (ui_session_id,),
        ).fetchone()
        return dict(row) if row else None


def update_rlm_run_progress(run_id: str, iterations: int, subcalls: int) -> None:
    """Mid-run counter refresh so list/detail readers see live progress.

    Guarded on status='running': subcall progress arrives from broker handler
    threads, and a straggler landing after finish_rlm_run must not overwrite
    the terminal counters."""
    with connect_sessions() as conn:
        conn.execute(
            "UPDATE rlm_runs SET iterations = ?, subcalls = ? WHERE run_id = ? AND status = 'running'",
            (int(iterations), int(subcalls), run_id),
        )


def list_rlm_run_children(parent_run_id: str) -> list[dict]:
    """Nested rlm_query runs of a parent, oldest first."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT * FROM rlm_runs WHERE parent_run_id = ? ORDER BY created_at",
            (parent_run_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Skill improvement proposals (migration v14)
# ---------------------------------------------------------------------------


def add_skill_proposal(
    skill_name: str,
    section: str,
    problem: str,
    proposed_change: str,
    confidence: float,
    source_step_id: str = "",
    source_worker_id: str = "",
    source_origin: str = "session",
    session_id: str | None = None,
) -> str:
    """Insert a skill improvement proposal. Returns proposal id.

    `source_origin` is "session" (reflect on a regular session) or "refine".
    The legacy `workflow_name`/`run_id` columns are written NULL: they belong
    to the removed workflow engine and are kept only so historical rows stay
    readable — migrations are forward-only, so the columns outlive the
    feature. Nothing writes them any more.
    """
    pid = _new_id()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO skill_improvement_proposals
               (id, workflow_name, run_id, session_id, source_origin, skill_name,
                section, problem, proposed_change, confidence, source_step_id,
                source_worker_id, status, created_at)
               VALUES (?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                pid,
                session_id,
                source_origin,
                skill_name,
                section,
                problem,
                proposed_change,
                float(confidence),
                source_step_id,
                source_worker_id,
                _now(),
            ),
        )
    return pid


def list_skill_proposals(
    skill_name: str | None = None,
    status: str | None = None,
    source_origin: str | None = None,
    limit: int = 50,
) -> list[dict]:
    clauses = []
    params: list = []
    if skill_name:
        clauses.append("skill_name = ?")
        params.append(skill_name)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if source_origin:
        clauses.append("source_origin = ?")
        params.append(source_origin)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with connect_sessions() as conn:
        rows = conn.execute(
            f"SELECT * FROM skill_improvement_proposals {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_proposal_counts_by_skill() -> dict[str, int]:
    """Return a mapping ``{skill_name: pending_proposal_count}``.

    Single batched ``GROUP BY`` so the Skills API can flag every skill in
    one round trip. Empty dict when there are no pending proposals.
    """
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT skill_name, COUNT(*) AS n FROM skill_improvement_proposals "
            "WHERE status = 'pending' GROUP BY skill_name"
        ).fetchall()
        return {r["skill_name"]: int(r["n"]) for r in rows}


def get_skill_proposal(proposal_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM skill_improvement_proposals WHERE id = ?", (proposal_id,)).fetchone()
        return dict(row) if row else None


def resolve_skill_proposal(proposal_id: str, status: str, *, expected: tuple[str, ...] | None = None) -> bool:
    """Transition a proposal without overwriting a concurrent decision.

    Human decisions and archival only act on pending/approved suggestions.
    Application completion and rollback supply their exact predecessor state.
    """
    if status not in ("pending", "approved", "rejected", "applied", "auto_applied", "archived", "rolled_back"):
        raise ValueError(f"Invalid proposal status: {status!r}")
    expected = expected or (("pending",) if status == "archived" else ("pending", "approved"))
    placeholders = ",".join("?" for _ in expected)
    with connect_sessions() as conn:
        cur = conn.execute(
            f"UPDATE skill_improvement_proposals SET status = ?, resolved_at = ? WHERE id = ? AND status IN ({placeholders})",
            (status, _now(), proposal_id, *expected),
        )
        return cur.rowcount > 0


def claim_skill_proposal(
    proposal_id: str, expected: str, backup_name: str, before_revision: str, after_revision: str
) -> bool:
    """Durable intent before file replacement; an interrupted apply can be rolled back."""
    with connect_sessions() as conn:
        cur = conn.execute(
            "UPDATE skill_improvement_proposals SET status='applying', backup_name=?, before_revision=?, after_revision=? "
            "WHERE id=? AND status=?",
            (backup_name, before_revision, after_revision, proposal_id, expected),
        )
        return cur.rowcount == 1


def iter_pending_skill_proposals(before: str | None = None):
    """Page oldest-first by immutable keys, so mutations cannot skip older suggestions."""
    cursor = None
    while True:
        clauses = ["status='pending'"]
        params = []
        if before is not None:
            clauses.append("created_at < ?")
            params.append(before)
        if cursor is not None:
            clauses.append("(created_at, id) > (?, ?)")
            params.extend(cursor)
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT * FROM skill_improvement_proposals WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at, id LIMIT 200",
                params,
            ).fetchall()
        if not rows:
            return
        for row in rows:
            yield dict(row)
        cursor = (rows[-1]["created_at"], rows[-1]["id"])


def count_pending_skill_proposals() -> int:
    with connect_sessions() as conn:
        return conn.execute("SELECT COUNT(*) FROM skill_improvement_proposals WHERE status='pending'").fetchone()[0]


def count_auto_applied_skill_proposals_since(cutoff_iso: str, skill_name: str | None = None) -> int:
    """How many proposals the auto-apply sweep applied since `cutoff_iso`,
    optionally for one skill.

    Backs the ``skill_proposal_max_auto_applies_per_day`` budget and the
    per-skill monthly cap.
    """
    sql = """SELECT COUNT(*) FROM skill_improvement_proposals
             WHERE status = 'auto_applied' AND resolved_at >= ?"""
    args: list = [cutoff_iso]
    if skill_name is not None:
        sql += " AND skill_name = ?"
        args.append(skill_name)
    with connect_sessions() as conn:
        row = conn.execute(sql, args).fetchone()
        return int(row[0]) if row else 0


def get_db_stats() -> dict:
    with connect_sessions() as conn:
        tables = {}
        for table in [
            "sessions",
            "messages",
            "token_usage",
            "questions",
            "notifications",
            "session_messages",
            "cron_runs",
        ]:
            row = conn.execute(f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
            tables[table] = row["cnt"]
        # DB file size
        row = conn.execute("PRAGMA page_count").fetchone()
        page_count = row[0] if row else 0
        row = conn.execute("PRAGMA page_size").fetchone()
        page_size = row[0] if row else 4096
        tables["db_size_bytes"] = page_count * page_size
    return tables


# ---------------------------------------------------------------------------
# Dream (idle-time introspection add-on — core/dream)
# ---------------------------------------------------------------------------

DREAM_HYPOTHESIS_KINDS = frozenset(
    {"contradiction", "lesson_ineffective", "tool_pattern", "memory_stale", "open_question"}
)
DREAM_HYPOTHESIS_STATUSES = frozenset({"pending", "validated", "refuted", "expired", "promoted", "archived"})


def add_dream_hypothesis(
    kind: str,
    statement: str,
    evidence_json: str,
    origin: str = "dream_cycle",
    confidence: float = 0.0,
    evidence_key: str | None = None,
) -> str:
    """Insert a dream hypothesis (status=pending). Returns id."""
    hid = _new_id()
    now = _now()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO dream_hypotheses
               (id, kind, statement, evidence_json, status, confidence, origin,
                created_at, updated_at, evidence_key)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)""",
            (hid, kind, statement, evidence_json, float(confidence), origin, now, now, evidence_key),
        )
    return hid


def dream_evidence_key_exists(evidence_key: str) -> bool:
    """True when any hypothesis (any status, refuted included) already cites
    exactly this evidence set."""
    with connect_sessions() as conn:
        row = conn.execute("SELECT 1 FROM dream_hypotheses WHERE evidence_key = ? LIMIT 1", (evidence_key,)).fetchone()
        return row is not None


def dream_settled_evidence_keys(statuses: Iterable[str] = ("refuted", "promoted")) -> list[str]:
    """Evidence keys of hypotheses already settled (refuted or promoted), for
    the overlap check at generation."""
    statuses = [s for s in statuses if s in DREAM_HYPOTHESIS_STATUSES]
    if not statuses:
        return []
    marks = ",".join("?" * len(statuses))
    with connect_sessions() as conn:
        rows = conn.execute(
            f"SELECT evidence_key FROM dream_hypotheses WHERE status IN ({marks}) AND evidence_key != ''",
            statuses,
        ).fetchall()
        return [r["evidence_key"] for r in rows if r["evidence_key"]]


def backfill_dream_evidence_keys(key_fn, limit: int = 5000) -> int:
    """Compute evidence_key for rows written before the ledger existed.
    `key_fn(evidence_json) -> str | None`. Returns rows updated."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id, evidence_json FROM dream_hypotheses WHERE evidence_key IS NULL LIMIT ?", (limit,)
        ).fetchall()
        n = 0
        for r in rows:
            key = key_fn(r["evidence_json"]) or ""
            conn.execute("UPDATE dream_hypotheses SET evidence_key = ? WHERE id = ?", (key, r["id"]))
            n += 1
        return n


def list_dream_hypotheses(
    status: str | None = None,
    kind: str | None = None,
    limit: int = 100,
    oldest_first: bool = False,
    exclude_kinds: Iterable[str] | None = None,
) -> list[dict]:
    """List hypotheses, newest-first by default. `oldest_first` orders (and
    therefore windows) from the other end — queue consumers must use it, or
    a backlog larger than `limit` permanently starves its oldest rows.

    `exclude_kinds` filters **inside** the query, which matters for exactly
    the same reason `oldest_first` does. A caller that windows to `limit` and
    then drops rows in Python is windowing over the wrong population: kinds
    it never wanted can fill the entire window and leave it with nothing,
    which is indistinguishable from an empty queue. That is not theoretical —
    `open_question` rows are never validated and never expire, and once 200
    of them accumulated they silently starved the validator (see
    core/dream/__init__.py)."""
    clauses = []
    params: list = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    excluded = [k for k in (exclude_kinds or []) if k]
    if excluded:
        clauses.append(f"kind NOT IN ({','.join('?' for _ in excluded)})")
        params.extend(excluded)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    order = "ASC" if oldest_first else "DESC"
    params.append(limit)
    with connect_sessions() as conn:
        rows = conn.execute(
            f"SELECT * FROM dream_hypotheses {where} ORDER BY created_at {order} LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def update_dream_hypothesis(
    hypothesis_id: str,
    *,
    status: str | None = None,
    confidence: float | None = None,
    validation_json: str | None = None,
    promoted_ref: str | None = None,
) -> bool:
    """Update mutable fields on a hypothesis. Returns True if a row changed."""
    sets = ["updated_at = ?"]
    params: list = [_now()]
    if status is not None:
        if status not in DREAM_HYPOTHESIS_STATUSES:
            raise ValueError(f"invalid dream hypothesis status: {status}")
        sets.append("status = ?")
        params.append(status)
    if confidence is not None:
        sets.append("confidence = ?")
        params.append(float(confidence))
    if validation_json is not None:
        sets.append("validation_json = ?")
        params.append(validation_json)
    if promoted_ref is not None:
        sets.append("promoted_ref = ?")
        params.append(promoted_ref)
    params.append(hypothesis_id)
    with connect_sessions() as conn:
        cur = conn.execute(
            f"UPDATE dream_hypotheses SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        return cur.rowcount > 0


def archive_stale_dream_hypotheses(kind: str, max_age_days: int) -> int:
    """Retire `pending` rows of a kind that has no validation path.

    `open_question` is report material: it is deliberately excluded from
    validation, so nothing ever moves it out of `pending` and the rows
    accumulate forever. Left alone they are not merely clutter — they crowd
    the validator's oldest-first window and starve the kinds that *do* have
    a path. Archiving keeps them readable (the report groups `archived`) and
    terminal, so the queue converges.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, max_age_days))).isoformat()
    with connect_sessions() as conn:
        cur = conn.execute(
            """UPDATE dream_hypotheses SET status = 'archived', updated_at = ?
               WHERE kind = ? AND status = 'pending' AND created_at < ?""",
            (_now(), kind, cutoff),
        )
        return cur.rowcount


def count_dream_hypotheses(status: str | None = None, kind: str | None = None) -> int:
    """Row count without paying to materialize the rows. Used by the queue
    health check, which needs the true population size rather than a
    windowed sample."""
    clauses = []
    params: list = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect_sessions() as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM dream_hypotheses {where}", params).fetchone()
        return int(row[0]) if row else 0


def create_job(
    job_id: str,
    session_id: str,
    name: str,
    command: str,
    pid: int,
    log_path: str,
    deadline_s: int,
) -> None:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    with connect_sessions() as conn:
        conn.execute(
            """INSERT INTO jobs (id, session_id, name, command, pid, state,
                                 created_at, deadline_s, log_path)
               VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
            (job_id, session_id, name, command, pid, now, deadline_s, log_path),
        )


def update_job(job_id: str, *, expected_state: str | None = None, **kwargs) -> None:
    allowed = {"state", "exit_code", "finished_at", "pid"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return
    sets = ", ".join(f"{k} = ?" for k in updates)
    with connect_sessions() as conn:
        where = "id = ?" + (" AND state = ?" if expected_state else "")
        params = (*updates.values(), job_id, *((expected_state,) if expected_state else ()))
        conn.execute(f"UPDATE jobs SET {sets} WHERE {where}", params)


def get_job(job_id: str) -> dict | None:
    with connect_sessions() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(session_id: str | None = None, limit: int = 20) -> list[dict]:
    with connect_sessions() as conn:
        if session_id:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


_ORPHAN_FINAL_JOB = "state != 'running' AND session_id NOT IN (SELECT id FROM sessions)"


def list_orphan_final_jobs(before: str | None = None) -> list[dict]:
    """Job rows in a final state whose session no longer exists: the
    tombstones a session delete leaves. With `before`, only rows that ended
    (or, with no finish time, started) earlier than that ISO time."""
    sql = f"SELECT * FROM jobs WHERE {_ORPHAN_FINAL_JOB}"
    params: tuple = ()
    if before:
        sql += " AND COALESCE(finished_at, created_at) < ?"
        params = (before,)
    with connect_sessions() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def delete_orphan_final_jobs(job_ids: list[str]) -> int:
    """Delete these job rows if they are still final and orphaned. Re-checked
    in the statement, so a row that went back to a live session is kept."""
    if not job_ids:
        return 0
    marks = ",".join("?" * len(job_ids))
    with connect_sessions() as conn:
        cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({marks}) AND {_ORPHAN_FINAL_JOB}", job_ids)
        return cur.rowcount or 0


def job_ids_to_keep() -> set[str]:
    """Ids of jobs whose log folder must stay: still running, or their
    session still exists (archived sessions keep their jobs)."""
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE state = 'running' OR session_id IN (SELECT id FROM sessions)"
        ).fetchall()
        return {r["id"] for r in rows}


def list_running_jobs(limit: int = 100, after_id: str = "") -> list[dict]:
    with connect_sessions() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM jobs WHERE state='running' AND id > ? ORDER BY id LIMIT ?", (after_id, limit)
            ).fetchall()
        ]


# ---------------------------------------------------------------------------
# Scout delivery log + memory-gate shadow log (v55)
# ---------------------------------------------------------------------------


def log_scout_deliveries(session_id: str, turn_user_msg_id: int | None, rows: list[dict]) -> int:
    """One row per entry a turn briefing showed. rows: entry_key, score,
    channel, content. Never raises; returns rows written."""
    if not session_id or not rows:
        return 0
    try:
        with connect_sessions() as conn:
            conn.executemany(
                """INSERT INTO scout_deliveries (session_id, turn_user_msg_id, entry_key, score, channel, content)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (
                        session_id,
                        turn_user_msg_id,
                        str(r.get("entry_key") or ""),
                        r.get("score"),
                        str(r.get("channel") or ""),
                        str(r.get("content") or ""),
                    )
                    for r in rows
                    if r.get("entry_key")
                ],
            )
        return len(rows)
    except sqlite3.Error as e:
        logger.debug("scout delivery log failed for %s: %s", session_id, e)
        return 0


def scout_delivered_keys(session_id: str, channels: tuple[str, ...] = ("memory",)) -> set[str]:
    """Entry keys whose text a briefing already showed in this session."""
    if not session_id:
        return set()
    marks = ",".join("?" * len(channels))
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT entry_key FROM scout_deliveries WHERE session_id = ? AND channel IN ({marks})",
                (session_id, *channels),
            ).fetchall()
        return {r["entry_key"] for r in rows}
    except sqlite3.Error:
        return set()


def scout_deliveries_for_turn(session_id: str, turn_user_msg_id: int) -> list[dict]:
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT * FROM scout_deliveries WHERE session_id = ? AND turn_user_msg_id = ? ORDER BY id",
                (session_id, int(turn_user_msg_id)),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def mark_scout_delivery_use(row_id: int, overlap: float, used: bool) -> None:
    try:
        with connect_sessions() as conn:
            conn.execute(
                "UPDATE scout_deliveries SET overlap = ?, used = ? WHERE id = ?",
                (float(overlap), 1 if used else 0, int(row_id)),
            )
    except sqlite3.Error as e:
        logger.debug("scout delivery mark failed for %s: %s", row_id, e)


def log_scout_gate_shadow(
    session_id: str,
    turn_user_msg_id: int | None,
    *,
    status: str,
    mode: str = "",
    query: str = "",
    why: str = "",
    latency_ms: int | None = None,
    gate_hits: list | None = None,
    raw_hits: list | None = None,
    run_mode: str = "shadow",
    path: str = "",
    fallback: str = "",
) -> None:
    """One row per gate decision (or skip), live or shadow. Never raises."""
    if not session_id:
        return
    try:
        with connect_sessions() as conn:
            conn.execute(
                """INSERT INTO scout_gate_shadow
                   (session_id, turn_user_msg_id, status, mode, query, why, latency_ms, gate_hits, raw_hits,
                    run_mode, path, fallback)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    turn_user_msg_id,
                    status,
                    mode,
                    query,
                    why,
                    latency_ms,
                    json.dumps(gate_hits or []),
                    json.dumps(raw_hits or []),
                    run_mode,
                    path,
                    fallback,
                ),
            )
    except sqlite3.Error as e:
        logger.debug("scout gate shadow log failed for %s: %s", session_id, e)


def scout_gate_shadow_rows(session_id: str) -> list[dict]:
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT * FROM scout_gate_shadow WHERE session_id = ? ORDER BY id", (session_id,)
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def session_tool_texts_like(session_id: str, pattern: str, limit: int = 500) -> list[str]:
    """Contents of this session's tool-result rows matching a LIKE pattern."""
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'tool' AND content LIKE ? "
                "ORDER BY id DESC LIMIT ?",
                (session_id, pattern, int(limit)),
            ).fetchall()
        return [str(r["content"] or "") for r in rows]
    except sqlite3.Error:
        return []


def turn_assistant_texts(session_id: str, after_msg_id: int, limit: int = 400) -> list[str]:
    """Assistant replies and their tool-call arguments after a turn's user row."""
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT content, tool_calls FROM messages WHERE session_id = ? AND role = 'assistant' AND id > ? "
                "ORDER BY id LIMIT ?",
                (session_id, int(after_msg_id), int(limit)),
            ).fetchall()
        return [f"{r['content'] or ''}\n{r['tool_calls'] or ''}" for r in rows]
    except sqlite3.Error:
        return []


# ---------------------------------------------------------------------------
# Large-file tip verdicts (v57)
# ---------------------------------------------------------------------------

_FILE_VERDICT_COLUMNS = frozenset(
    "turn_user_msg_id rel_path size_bytes mtime line_count ext written_this_turn access_count chars_returned "
    "access_lines signature rlm_reach model status action way tip why latency_ms slot_wait_ms delivered_at "
    "delivery_id dropped_reason post_accesses post_chars followed followed_way".split()
)


def log_scout_file_verdict(session_id: str, row: dict) -> int | None:
    """One row per large-file decision, skip or cached verdict. Unknown keys
    are ignored. Never raises; returns the row id."""
    if not session_id:
        return None
    cols = [k for k in row if k in _FILE_VERDICT_COLUMNS]
    vals = [json.dumps(row[k]) if k == "access_lines" and not isinstance(row[k], str) else row[k] for k in cols]
    try:
        with connect_sessions() as conn:
            cur = conn.execute(
                f"INSERT INTO scout_file_verdicts (session_id, {', '.join(cols)}) "
                f"VALUES (?, {', '.join('?' * len(cols))})",
                (session_id, *vals),
            )
            return int(cur.lastrowid)
    except sqlite3.Error as e:
        logger.debug("scout file verdict log failed for %s: %s", session_id, e)
        return None


def update_scout_file_verdict(row_id: int | None, **fields) -> None:
    """Set columns on one verdict row. Never raises."""
    cols = [k for k in fields if k in _FILE_VERDICT_COLUMNS]
    if not row_id or not cols:
        return
    try:
        with connect_sessions() as conn:
            conn.execute(
                f"UPDATE scout_file_verdicts SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                (*(fields[c] for c in cols), int(row_id)),
            )
    except sqlite3.Error as e:
        logger.debug("scout file verdict update failed for %s: %s", row_id, e)


def scout_file_verdict_rows(session_id: str, limit: int = 500) -> list[dict]:
    """The session's newest verdict rows, oldest first."""
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM scout_file_verdicts WHERE session_id = ? ORDER BY id DESC LIMIT ?) "
                "ORDER BY id",
                (session_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


def log_scout_delivery(session_id: str, turn_user_msg_id: int | None, entry_key: str, channel: str, content: str):
    """One scout_deliveries row; returns its id. Never raises."""
    try:
        with connect_sessions() as conn:
            cur = conn.execute(
                """INSERT INTO scout_deliveries (session_id, turn_user_msg_id, entry_key, score, channel, content)
                   VALUES (?, ?, ?, NULL, ?, ?)""",
                (session_id, turn_user_msg_id, entry_key, channel, content),
            )
            return int(cur.lastrowid)
    except sqlite3.Error as e:
        logger.debug("scout delivery log failed for %s: %s", session_id, e)
        return None


def _prune_scout_table(table: str, max_age_days: int, keep_per_session: int) -> int:
    """Retention like prune_state_log: rows older than max_age_days go, but
    the newest keep_per_session rows per session stay; rows of a session that
    no longer exists go regardless."""
    import time

    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - max_age_days * 86400))
    try:
        with connect_sessions() as conn:
            rows = conn.execute(
                f"""SELECT session_id,
                          COALESCE(
                              (SELECT id FROM {table} s2 WHERE s2.session_id = s1.session_id
                               ORDER BY id DESC LIMIT 1 OFFSET ?),
                              0) AS keep_floor
                   FROM (SELECT DISTINCT session_id FROM {table}) s1""",
                # The keep-th newest id: rows below it are past the floor.
                (max(0, keep_per_session - 1),),
            ).fetchall()
            total = 0
            for r in rows:
                floor = int(r["keep_floor"])
                if floor == 0:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE session_id = ? AND created_at < ?", (r["session_id"], cutoff)
                    )
                else:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE session_id = ? AND id < ? AND created_at < ?",
                        (r["session_id"], floor, cutoff),
                    )
                total += cur.rowcount
            total += conn.execute(f"DELETE FROM {table} WHERE session_id NOT IN (SELECT id FROM sessions)").rowcount
            return total
    except sqlite3.OperationalError as e:
        logger.debug("prune of %s failed: %s", table, e)
        return 0


def prune_scout_file_verdicts(max_age_days: int = 30, keep_per_session: int = 500) -> int:
    return _prune_scout_table("scout_file_verdicts", max_age_days, keep_per_session)


def prune_scout_deliveries(max_age_days: int = 30, keep_per_session: int = 500) -> int:
    return _prune_scout_table("scout_deliveries", max_age_days, keep_per_session)


def prune_scout_gate_shadow(max_age_days: int = 30, keep_per_session: int = 500) -> int:
    return _prune_scout_table("scout_gate_shadow", max_age_days, keep_per_session)
