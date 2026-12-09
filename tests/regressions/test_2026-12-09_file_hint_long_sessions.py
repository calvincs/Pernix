"""2026-12-09: the large-file tip in long sessions.

A fixed per-session cap (12 decisions) went silent for the rest of a long
session, and a file that got one tip never got another, whatever changed.
Now a decision is asked again only on new evidence (signature: file, size,
mtime, request, access way), a stored "none" is reused without a model call,
model calls draw on a refilling budget, run one at a time process-wide and
only with a spare stream, and every decision, skip and delivery is a
scout_file_verdicts row the tracker is rebuilt from.
"""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from core.scout import filehint
from db import models as db


class _Client:
    def __init__(self, reply, slots=3):
        self.reply, self.slots = reply, slots
        self.calls: list[dict] = []

    def available_slots(self, model=""):
        return self.slots

    async def chat(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        return SimpleNamespace(content=self.reply)


REQUEST = "What is the total of the amounts in the fictional ledger?"
TIP = '{"action": "tip", "tip": "Use a python script to total the amounts.", "way": "script", "why": "math"}'
RLM_TIP = '{"action": "tip", "tip": "Use rlm_process to read it whole.", "way": "rlm", "why": "whole"}'
NONE = '{"action": "none", "tip": "", "why": "grep fits"}'


@pytest.fixture
def env(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    big = ws / "big.log"
    big.write_text("2026-01-01 INFO start\n" + "line of a fictional log\n" * 6000)
    os.utime(big, (time.time() - 3600, time.time() - 3600))
    client = _Client(NONE)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": False)
    monkeypatch.setattr("config.settings.background_model", "")
    monkeypatch.setattr("config.settings.llm_model", "local-small")
    monkeypatch.setattr("config.settings.scout_tool_hints_enabled", True)
    monkeypatch.setattr("config.settings.rlm_enabled", False)
    monkeypatch.setattr(filehint, "_SLOT_WAIT_S", 0.0)
    filehint._sessions.clear()
    monkeypatch.setattr(filehint, "_global_inflight", 0)
    sid = db.create_session()
    uid = db.add_message(sid, "user", REQUEST)
    return SimpleNamespace(ws=ws, big=big, roots=[ws], client=client, sid=sid, uid=uid)


def _touch(env, turn, cmd="grep ERROR big.log", sid=None, tool="bash", args=None):
    args = args if args is not None else {"command": cmd}
    return filehint.observe(sid or env.sid, tool, args, "hit\n", env.roots, turn_user_msg_id=turn)


def _decide(req, turn, tools=("bash",)):
    return asyncio.run(filehint.decide(req, turn, list(tools)))


def _rows(sid):
    return db.scout_file_verdict_rows(sid)


def _turn(env, text=REQUEST):
    return db.add_message(env.sid, "user", text)


def test_thirteen_decisions_across_turns_still_ask(env):
    for i in range(14):
        turn = env.uid if i == 0 else _turn(env, f"Question {i} about the fictional log.")
        req = _touch(env, turn)
        assert req is not None, f"turn {i} did not ask"
        assert _decide(req, turn)["status"] == "ok"
    assert len(env.client.calls) == 14


def test_same_signature_reuses_none_and_new_evidence_asks(env):
    assert _decide(_touch(env, env.uid), env.uid)["action"] == "none"
    t2 = _turn(env)  # the same request text
    assert _touch(env, t2) is None
    assert len(env.client.calls) == 1
    assert _rows(env.sid)[-1]["status"] == "cached"
    t3 = _turn(env)
    os.utime(env.big, (time.time() - 60, time.time() - 60))
    req = _touch(env, t3)
    assert req is not None  # mtime changed
    _decide(req, t3)
    t4 = _turn(env, "Explain what went wrong in the fictional log.")
    assert _touch(env, t4) is not None  # request changed
    assert len(env.client.calls) == 2


def test_the_budget_refills_and_an_empty_budget_writes_one_row(env):
    assert _touch(env, env.uid) is not None
    st = filehint._sessions[env.sid]
    st.tokens, st.refilled_at = 0.2, time.time()
    assert _touch(env, env.uid) is None
    assert _touch(env, env.uid) is None
    skips = [r for r in _rows(env.sid) if r["status"] == "skipped: budget"]
    assert len(skips) == 1 and skips[0]["rel_path"] == "big.log"
    st.refilled_at -= filehint._REFILL_S
    assert _touch(env, env.uid) is not None  # +1 per 10 minutes
    st.tokens = 0.2
    t2 = _turn(env, "A new typed question.")
    assert _touch(env, t2) is not None  # +1 per typed user turn


def test_busy_cools_off_doubling_and_resets_on_success(env):
    env.client.slots = 1  # no spare stream
    req = _touch(env, env.uid)
    assert _decide(req, env.uid)["status"] == "skipped: busy"
    st = filehint._sessions[env.sid]
    assert st.cooloff_s == 30 and st.cooloff_until > time.time()
    assert _touch(env, env.uid) is None
    st.cooloff_until = 0
    req = _touch(env, env.uid)
    assert req is not None
    assert _decide(req, env.uid)["status"] == "skipped: busy"
    assert st.cooloff_s == 60
    assert [r["status"] for r in _rows(env.sid)] == ["skipped: busy"]  # coalesced
    st.cooloff_until, env.client.slots = 0, 2
    assert _decide(_touch(env, env.uid), env.uid)["status"] == "ok"
    assert st.cooloff_s == 0
    assert env.client.calls and filehint._MAX_GLOBAL_INFLIGHT == 1


def test_one_decision_process_wide_across_two_sessions(env):
    sid2 = db.create_session()
    uid2 = db.add_message(sid2, "user", REQUEST)

    async def go():
        task = filehint.start(_touch(env, env.uid), env.uid, ["bash"])
        assert task is not None
        assert _touch(env, uid2, sid=sid2) is None
        await task

    asyncio.run(go())
    assert [r["status"] for r in _rows(sid2)] == ["skipped: busy"]
    assert _touch(env, uid2, sid=sid2) is not None  # free again


def test_a_none_turn_never_starts_nor_receives_a_tip(env):
    assert _touch(env, None) is None
    env.client.reply = TIP
    req = _touch(env, env.uid)
    assert filehint.start(req, None, ["bash"]) is None
    _decide(req, env.uid)
    assert filehint.take_ready(env.sid, None) == ""
    assert filehint.take_ready(env.sid, env.uid).startswith("[harness hint] big.log")


def test_the_tracker_is_rebuilt_from_rows_after_a_drop(env):
    assert _decide(_touch(env, env.uid), env.uid)["action"] == "none"
    filehint.drop_session(env.sid)
    t2 = _turn(env)
    assert _touch(env, t2) is None  # the stored none, read back
    assert len(env.client.calls) == 1
    # A parked tip does not survive: it is stamped dropped at the rebuild.
    env.client.reply = TIP
    t3 = _turn(env, "Total it per row.")
    _decide(_touch(env, t3), t3)
    filehint.drop_session(env.sid)
    t4 = _turn(env, "Another question.")
    _touch(env, t4)
    tip = [r for r in _rows(env.sid) if r["action"] == "tip"][0]
    assert tip["dropped_reason"] == "restart" and tip["delivered_at"] is None
    # The budget comes back from the rows too.
    filehint.drop_session(env.sid)
    for r in _rows(env.sid):
        db.update_scout_file_verdict(r["id"], status="ok")
    for _ in range(6):
        db.log_scout_file_verdict(env.sid, {"rel_path": "x.log", "status": "ok", "action": "none"})
    _touch(env, t4, cmd="wc -l big.log")
    assert filehint._sessions[env.sid].tokens < 1


def test_none_row_is_written_and_delivery_stamps_the_tip_row(env):
    _decide(_touch(env, env.uid), env.uid)
    row = _rows(env.sid)[0]
    assert (row["status"], row["action"], row["way"]) == ("ok", "none", "unknown")
    assert row["rel_path"] == "big.log" and row["model"] == "local-small" and row["signature"]
    assert row["line_count"] == 6001 and row["access_count"] == 1 and "grep ERROR big.log" in row["access_lines"]
    env.client.reply = TIP
    t2 = _turn(env, "Total it per row.")
    _decide(_touch(env, t2), t2)
    assert filehint.take_ready(env.sid, t2)
    tip = _rows(env.sid)[-1]
    assert tip["way"] == "script" and tip["delivered_at"]
    deliveries = db.scout_deliveries_for_turn(env.sid, t2)
    assert tip["delivery_id"] == deliveries[0]["id"]
    assert "EARLIER VERDICTS ON THIS FILE" in env.client.calls[-1]["messages"][1]["content"]


def test_followed_is_set_when_rlm_process_follows_the_tip(env, monkeypatch):
    monkeypatch.setattr("config.settings.rlm_enabled", True)
    reg = SimpleNamespace(exists=lambda n: True, is_disabled=lambda n: False)
    monkeypatch.setattr("core.tools.registry.get_registry", lambda: reg)
    env.client.reply = RLM_TIP
    _decide(_touch(env, env.uid), env.uid, tools=("bash", "rlm_process"))
    assert filehint.take_ready(env.sid, env.uid)
    args = {"task": "explain", "source": "big.log"}
    assert _touch(env, env.uid, tool="rlm_process", args=args) is None  # recorded, never decides
    assert filehint.close_turn(env.sid, env.uid) == 1
    row = _rows(env.sid)[-1]
    assert (row["followed"], row["followed_way"], row["post_accesses"]) == (1, "rlm", 1)


def test_a_repl_access_is_recorded_without_a_decision(env):
    args = {"code": "import pandas as pd\ndf = open('big.log').read()"}
    assert _touch(env, env.uid, tool="repl", args=args) is None
    fs = filehint._sessions[env.sid].files[env.big.resolve()]
    assert fs.way == "script" and fs.count == 1


def test_incognito_writes_nothing(env, monkeypatch):
    monkeypatch.setattr("core.incognito.is_incognito", lambda sid: True)
    env.client.reply = TIP
    _decide(_touch(env, env.uid), env.uid)
    assert filehint.take_ready(env.sid, env.uid)
    assert _rows(env.sid) == []
    assert db.scout_delivered_keys(env.sid, ("hint",)) == set()


def test_delete_session_removes_the_rows(env):
    _decide(_touch(env, env.uid), env.uid)
    assert _rows(env.sid)
    db.delete_session(env.sid)
    assert _rows(env.sid) == []


def test_prune_keeps_the_newest_rows_per_session(env):
    from db.database import connect_sessions

    for i in range(10):
        db.log_scout_file_verdict(env.sid, {"rel_path": f"f{i}.log", "status": "ok"})
    with connect_sessions() as conn:
        conn.execute("UPDATE scout_file_verdicts SET created_at = '2020-01-01T00:00:00+00:00'")
    assert db.prune_scout_file_verdicts(max_age_days=30, keep_per_session=3) == 7
    assert [r["rel_path"] for r in _rows(env.sid)] == ["f7.log", "f8.log", "f9.log"]
    db.log_scout_delivery(env.sid, env.uid, "file:a", "hint", "x")
    db.log_scout_gate_shadow(env.sid, env.uid, status="ok")
    assert db.prune_scout_deliveries(max_age_days=30, keep_per_session=3) == 0
    assert db.prune_scout_gate_shadow(max_age_days=30, keep_per_session=3) == 0


def test_the_hygiene_duty_prunes_the_scout_logs():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "maintenance.py").read_text()
    body = src[src.index("def _duty_prune_hygiene") : src.index("def _duty_workspace_hygiene")]
    for fn in ("prune_scout_file_verdicts", "prune_scout_deliveries", "prune_scout_gate_shadow"):
        assert fn in body


def test_close_turn_runs_beside_the_delivery_marks():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "core/turn_close.py").read_text()
    assert src.index("mark_delivery_use(session_id, int(turn_user_msg_id))") < src.index("filehint.close_turn(")


def test_v57_is_idempotent(tmp_path, monkeypatch):
    from db import database
    from db.database import connect_sessions

    full = list(database.MIGRATIONS)
    assert [m[0] for m in full] == sorted(m[0] for m in full)
    v57 = [m for m in full if m[0] == 57][0]
    monkeypatch.setattr("config.settings.db_path", str(tmp_path / "v57.db"))
    database.init_sessions_db()
    with connect_sessions() as conn:
        for sql in v57[2]:
            conn.execute(sql)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert {"scout_file_verdicts", "idx_scout_file_verdicts_turn", "idx_scout_file_verdicts_file"} <= names
    database.init_sessions_db()


def test_a_missing_way_is_unknown_not_a_parse_error():
    assert filehint.parse_reply('{"action": "none", "why": "ok"}', "")["way"] == "unknown"
    assert filehint.parse_reply('{"action": "none", "way": "warp"}', "")["way"] == "unknown"
    assert filehint.parse_reply('{"action": "tip", "tip": "Read it whole.", "way": "whole"}', "")["way"] == "whole"
    assert filehint.parse_reply('{"action": "tip", "tip": "x y.", "way": "rlm"}', "")["way"] == "unknown"
    assert '"rlm"' in filehint.system_prompt("direct") and '"rlm"' not in filehint.system_prompt("")


def test_files_are_bounded(env, monkeypatch):
    monkeypatch.setattr(filehint, "_MAX_FILES", 2)
    for name in ("a.log", "b.log", "c.log"):
        (env.ws / name).write_text("x\n" * 40_000)
        os.utime(env.ws / name, (time.time() - 3600, time.time() - 3600))
        _touch(env, env.uid, cmd=f"wc -l {name}")
    assert [p.name for p in filehint._sessions[env.sid].files] == ["b.log", "c.log"]


def test_a_turn_that_waited_on_workers_still_settles_its_tip(env, monkeypatch):
    # The turn's verdict was made under the user's message id; after the
    # worker wait the turn closes under a later id. The outcome must still land.
    monkeypatch.setattr("config.settings.rlm_enabled", True)
    reg = SimpleNamespace(exists=lambda n: True, is_disabled=lambda n: False)
    monkeypatch.setattr("core.tools.registry.get_registry", lambda: reg)
    env.client.reply = RLM_TIP
    _decide(_touch(env, env.uid), env.uid, tools=("bash", "rlm_process"))
    assert filehint.take_ready(env.sid, env.uid)
    _touch(env, env.uid, tool="rlm_process", args={"task": "explain", "source": "big.log"})
    assert filehint.close_turn(env.sid, env.uid + 40) == 1
    row = _rows(env.sid)[-1]
    assert (row["followed"], row["post_accesses"]) == (1, 1)


def test_a_new_turn_settles_the_last_turns_verdict_when_close_never_ran(env):
    _decide(_touch(env, env.uid), env.uid)
    _touch(env, env.uid)
    t2 = env.uid + 5
    _touch(env, t2)
    first = _rows(env.sid)[0]
    assert first["post_accesses"] is not None
