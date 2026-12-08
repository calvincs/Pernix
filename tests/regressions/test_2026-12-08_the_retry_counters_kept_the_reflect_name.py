"""Regression — 2026-12-08, the retry counters kept the reflect name.

TurnState counted check retries in reflect_count, reflect_lessons and
reflect_retry_requested, named for the LLM grade that was removed. They are
retry_count, retry_lessons and retry_requested. The state-log column keeps
its name, reflect_count, so no migration is needed: the queries alias it, and
a written count reads back as retry_count. The turn summary carries both
names until 3.5.3.
"""

from __future__ import annotations

import dataclasses
import time

from db import models
from sessions.state import TurnState


def test_turnstate_uses_the_retry_names():
    names = {f.name for f in dataclasses.fields(TurnState)}
    assert {"retry_count", "retry_lessons", "retry_requested"} <= names
    assert not {n for n in names if n.startswith("reflect_")}


def test_a_written_retry_count_reads_back_under_the_new_name():
    sid = "s-retry-names"
    now = int(time.time() * 1000)
    for i, (frm, to, reason) in enumerate(
        [
            (None, "scouting", "user-message"),
            ("finalizing", "scouting", "reflect-retry"),
            ("finalizing", "idle_ready", "turn-complete"),
        ]
    ):
        models.add_state_log(
            sid,
            turn_id=1,
            from_state=frm,
            to_state=to,
            reason=reason,
            timestamp_ms=now + i,
            retry_index=min(i, 1),
            retry_count=min(i, 1),
        )
    rows = models.get_state_log(sid)
    assert [r["retry_count"] for r in rows] == [0, 1, 1]
    turn = models.get_turns(sid)["turns"][0]
    assert turn["retry_count"] == 1 and turn["reflect_count"] == 1
