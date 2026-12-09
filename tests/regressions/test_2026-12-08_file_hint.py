"""2026-12-08: the large-file tip is decided by the local model.

The old hint fired only when file_read returned 60k+ chars and always named
rlm_process. Now a stat-only trigger notices that a tool call named a large
workspace text file, a small background call on the local model decides
tip / no tip from the user's request, the file facts and the access
pattern, and a tip rides on the NEXT tool result with no other hint. At
most once per file per turn, logged in scout_deliveries (channel hint).
2026-12-09: every observe here carries the turn id; a call without one never
starts a decision (tests/regressions/test_2026-12-09_file_hint_long_sessions.py).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.scout import filehint
from db import models as db


class _Client:
    def __init__(self, reply, free=True):
        self.reply, self.free = reply, free
        self.calls: list[dict] = []

    def has_capacity(self, model=""):
        return self.free

    async def chat(self, messages, **kw):
        from core.llm import reasoning
        from core.llm.router import _no_backup

        self.calls.append({"messages": messages, "no_backup": _no_backup.get(), "effort": _effort(reasoning), **kw})
        return SimpleNamespace(content=self.reply)


def _effort(reasoning):
    for name in ("_call_effort", "_CALL_EFFORT", "_effort"):
        var = getattr(reasoning, name, None)
        if var is not None and hasattr(var, "get"):
            return var.get()
    return None


TIP = '{"action": "tip", "tip": "Use a python script to total the amounts per row.", "why": "csv math"}'
NONE = '{"action": "none", "tip": "", "why": "grep fits"}'


@pytest.fixture
def env(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.log").write_text("2026-01-01 INFO start\n" + "line of a fictional log\n" * 6000)
    (ws / "small.log").write_text("x\n" * 5000)
    (ws / "pic.png").write_bytes(b"\x89PNG" + b"a" * 120_000)
    (ws / "blob.txt").write_bytes(b"a\0b" * 40_000)
    outside = tmp_path / "outside.log"
    outside.write_text("y\n" * 60_000)
    client = _Client(NONE)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": False)
    monkeypatch.setattr("config.settings.background_model", "")
    monkeypatch.setattr("config.settings.llm_model", "local-small")
    monkeypatch.setattr("config.settings.scout_tool_hints_enabled", True)
    monkeypatch.setattr("config.settings.rlm_enabled", False)
    filehint._sessions.clear()
    sid = db.create_session()
    uid = db.add_message(sid, "user", "What is the total of the amounts in the fictional ledger?")
    return SimpleNamespace(ws=ws, roots=[ws], client=client, sid=sid, uid=uid, outside=outside)


def _grep(env, n=1):
    return filehint.observe(
        env.sid, "bash", {"command": "grep ERROR big.log"}, "hit\n" * n, env.roots, turn_user_msg_id=env.uid
    )


def _decide(env, req):
    return asyncio.run(filehint.decide(req, env.uid, ["bash", "file_read"]))


# 1. trigger ---------------------------------------------------------------


def test_trigger_needs_a_large_text_file_in_the_workspace_named_by_the_call(env):
    assert _grep(env) is not None
    filehint._sessions.clear()
    obs = lambda tool, args: filehint.observe(env.sid, tool, args, "", env.roots, turn_user_msg_id=env.uid)  # noqa
    assert obs("bash", {"command": "grep ERROR small.log"}) is None
    assert obs("bash", {"command": "file pic.png"}) is None
    assert obs("bash", {"command": "head blob.txt"}) is None
    assert obs("bash", {"command": "echo hi > big.log"}) is None
    assert obs("bash", {"command": "echo hi >>big.log"}) is None
    assert obs("glob", {"pattern": "*.log", "path": "big.log"}) is None
    assert obs("file_write", {"path": "big.log"}) is None
    assert obs("bash", {"command": f"wc -l {env.outside}"}) is None
    assert obs("file_read", {"path": "big.log"}) is not None


# 2. none verdict ----------------------------------------------------------


def test_a_none_verdict_parks_nothing_and_asks_again_only_after_a_new_pattern(env):
    req = _grep(env)
    row = _decide(env, req)
    assert (row["action"], row["status"]) == ("none", "ok")
    assert filehint.take_ready(env.sid, env.uid) == ""
    assert db.scout_delivered_keys(env.sid, ("hint",)) == set()
    assert _grep(env) is None
    for _ in range(2):
        assert _grep(env) is None
    # The new pattern is still the same evidence (file, request, way): the
    # stored none is reused without a model call (2026-12-09).
    assert _grep(env) is None
    req2 = filehint.observe(
        env.sid, "file_read", {"path": "big.log", "offset": 10, "limit": 50}, "w", env.roots, turn_user_msg_id=env.uid
    )
    assert req2 is None  # two decisions per file per turn
    assert len(env.client.calls) == 1


# 3. tip verdict -----------------------------------------------------------


def test_a_tip_rides_on_the_next_result_once_and_is_logged(env):
    env.client.reply = TIP
    req = _grep(env)
    assert filehint.take_ready(env.sid, env.uid) == ""  # not on the triggering result
    _decide(env, req)
    line = filehint.take_ready(env.sid, env.uid)
    assert line.startswith("[harness hint] big.log (") and "python script" in line
    rows = db.scout_deliveries_for_turn(env.sid, env.uid)
    assert [(r["channel"], r["entry_key"]) for r in rows] == [("hint", "file:big.log")]
    assert filehint.take_ready(env.sid, env.uid) == ""
    assert _grep(env) is None
    filehint.drop_session(env.sid)
    assert _grep(env) is None  # read back from the db: once per turn
    assert filehint.hint_delivered(env.sid, env.ws / "big.log", env.roots)


def test_a_tip_for_a_file_that_shrank_is_dropped(env):
    env.client.reply = TIP
    _decide(env, _grep(env))
    (env.ws / "big.log").write_text("short\n")
    assert filehint.take_ready(env.sid, env.uid) == ""


def test_a_tip_never_lands_in_a_later_turn(env):
    """A late tip is about the turn that touched the file, not the next topic."""
    env.client.reply = TIP
    _decide(env, _grep(env))
    assert filehint.take_ready(env.sid, env.uid + 1) == ""


# 4. one hint per result ---------------------------------------------------


def test_a_result_with_another_hint_keeps_it_and_the_tip_waits():
    src = (Path(__file__).resolve().parents[2] / "core/agent.py").read_text()
    block = src[src.index("_filehint.observe") : src.index("_filehint.start(")]
    assert "if not _hint and not _failed:" in block
    assert src.index("_scout_hints.tool_hint,") < src.index("_filehint.observe")


# 5. model call rules ------------------------------------------------------


def test_busy_is_not_counted_and_paid_is_skipped(env, monkeypatch):
    env.client.free = False
    req = _grep(env)
    assert _decide(env, req)["status"] == "skipped: busy"
    assert env.client.calls == []
    assert filehint._sessions[env.sid].decisions == 0
    filehint._sessions[env.sid].cooloff_until = 0  # past the cool-off
    assert _grep(env) is not None
    env.client.free = True
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": True)
    assert _decide(env, req)["status"] == "skipped: paid model"
    assert env.client.calls == []


def test_the_call_is_local_low_effort_temperature_one_without_backup(env):
    _decide(env, _grep(env))
    call = env.client.calls[0]
    assert call["temperature"] == 1.0 and call["no_backup"] is True
    assert call["model"] == "local-small" and call["usage_source"] == "scout_file_hint"
    assert call["max_tokens"] == 800
    assert call["effort"] == "low"
    user = call["messages"][1]["content"]
    assert "fictional ledger" in user and "FILE: big.log" in user and "bash: grep ERROR big.log" in user
    assert ": no" not in user


def test_the_low_effort_is_set_per_call():
    src = (Path(__file__).resolve().parents[2] / "core/scout/filehint.py").read_text()
    assert 'reasoning_mod.call_effort("low"), no_backup()' in src


# 6. parse -----------------------------------------------------------------


def test_parse_is_tolerant_and_strict_on_content():
    fenced = '```json\n{"action": "tip", "tip": "Read it whole.", "why": "small"}\n```'
    assert filehint.parse_reply(fenced, "")["action"] == "tip"
    assert filehint.parse_reply('Sure. {"action": "none", "why": "ok"} done', "")["action"] == "none"
    assert filehint.parse_reply("no idea", "") is None
    assert filehint.parse_reply('{"action": "tip", "tip": ""}', "") is None
    rlm_tip = '{"action": "tip", "tip": "Use rlm_process to summarize it.", "why": "whole"}'
    assert filehint.parse_reply(rlm_tip, "")["action"] == "none"
    assert filehint.parse_reply(rlm_tip, "direct")["action"] == "tip"


def test_the_prompt_has_the_rlm_bullet_only_when_reachable(env, monkeypatch):
    assert "rlm_process" not in filehint.system_prompt("")
    assert "rlm_process (the big-document reader)" in filehint.system_prompt("direct")
    assert "through use_tool" in filehint.system_prompt("use_tool")
    assert filehint.rlm_reach(["rlm_process"]) == ""  # rlm disabled
    monkeypatch.setattr("config.settings.rlm_enabled", True)
    reg = SimpleNamespace(exists=lambda n: True, is_disabled=lambda n: False)
    monkeypatch.setattr("core.tools.registry.get_registry", lambda: reg)
    assert filehint.rlm_reach(["rlm_process"]) == "direct"
    assert filehint.rlm_reach(["use_tool"]) == "use_tool"
    assert filehint.rlm_reach(["bash"]) == ""


def test_a_garbage_reply_is_none(env):
    env.client.reply = "I think you should probably"
    row = _decide(env, _grep(env))
    assert (row["action"], row["status"]) == ("none", "parse_error")
    assert filehint.take_ready(env.sid, env.uid) == ""


# 7. setting off -----------------------------------------------------------


def test_setting_off_stops_both_stages(env, monkeypatch):
    env.client.reply = TIP
    _decide(env, _grep(env))
    monkeypatch.setattr("config.settings.scout_tool_hints_enabled", False)
    assert _grep(env) is None
    assert filehint.take_ready(env.sid, env.uid) == ""


# 8. incognito -------------------------------------------------------------


def test_incognito_gets_the_tip_but_no_row(env, monkeypatch):
    monkeypatch.setattr("core.incognito.is_incognito", lambda sid: True)
    env.client.reply = TIP
    _decide(env, _grep(env))
    assert filehint.take_ready(env.sid, env.uid).startswith("[harness hint]")
    assert db.scout_delivered_keys(env.sid, ("hint",)) == set()
    assert _grep(env) is None  # remembered in memory


# 10. cache safety ---------------------------------------------------------


def test_the_tip_is_only_appended_to_a_tool_result_before_it_is_saved():
    src = (Path(__file__).resolve().parents[2] / "core/agent.py").read_text()
    body = src[src.index("async def _record_round_results(") :]
    body = body[: body.index("\nasync def ", 10)]
    assert body.index("_filehint.take_ready") < body.index('await save_turn_msg(\n            "tool"')
    fh = (Path(__file__).resolve().parents[2] / "core/scout/filehint.py").read_text()
    for forbidden in ("add_message", "update_message", "get_schemas", "build_system_prompt"):
        assert forbidden not in fh


def test_start_runs_in_the_background_and_keeps_a_reference(env):
    async def go():
        req = _grep(env)
        task = filehint.start(req, env.uid, ["bash"])
        assert filehint._sessions[env.sid].inflight is task
        assert _grep(env) is None  # one decision in flight per session
        await task

    asyncio.run(go())
    assert len(env.client.calls) == 1


def test_signal_12_stays_quiet_after_a_delivered_tip(tmp_path, monkeypatch):
    import json

    from core.agent import StuckDetector

    monkeypatch.setattr("config.settings.rlm_enabled", True)
    big = tmp_path / "big.txt"
    big.write_text("z" * 250_000)
    det = StuckDetector(resolve_path=lambda p: big, file_hint_shown=lambda p: True)
    for _ in range(5):
        det._grind_signal([{"name": "file_read", "arguments": json.dumps({"path": "big.txt"})}])
    assert det.pending_hints == []
    det = StuckDetector(resolve_path=lambda p: big, file_hint_shown=lambda p: False)
    for _ in range(5):
        det._grind_signal([{"name": "file_read", "arguments": json.dumps({"path": "big.txt"})}])
    assert len(det.pending_hints) == 1


def test_a_second_decision_needs_growth_since_the_verdict(env):
    size = (env.ws / "big.log").stat().st_size
    whole = filehint.observe(env.sid, "file_read", {"path": "big.log"}, "x" * size, env.roots, turn_user_msg_id=env.uid)
    assert whole is not None
    _decide(env, whole)
    assert _grep(env) is None  # half the file was returned BEFORE the verdict
    # A window is a different way than the whole read the none was about.
    req = filehint.observe(
        env.sid,
        "file_read",
        {"path": "big.log", "limit": 9000},
        "x" * (size // 2 + 1),
        env.roots,
        turn_user_msg_id=env.uid,
    )
    assert req is not None


def test_the_input_wording_is_plain(env):
    _decide(env, _grep(env))
    user = env.client.calls[0]["messages"][1]["content"]
    assert "(1 call," in user
    assert filehint._tokens(122_632) == "31,000" and filehint._tokens(2000) == "500"


# Live test follow-up: verdicts are per turn, a file written this turn waits,
# and `cd dir` / heredoc commands still name their files.


def _touch(env, turn, cmd="grep ERROR big.log", n=1):
    return filehint.observe(env.sid, "bash", {"command": cmd}, "hit\n" * n, env.roots, turn_user_msg_id=turn)


def test_a_new_user_turn_gets_a_fresh_decision(env):
    req = _touch(env, env.uid)
    assert req is not None
    assert asyncio.run(filehint.decide(req, env.uid, ["bash"]))["action"] == "none"
    assert _touch(env, env.uid) is None  # same turn: the none verdict stands
    uid2 = db.add_message(env.sid, "user", "Now tell the story of that fictional log.")
    req2 = _touch(env, uid2)
    assert req2 is not None  # new turn, first new access
    env.client.reply = TIP
    assert asyncio.run(filehint.decide(req2, uid2, ["bash"]))["action"] == "tip"
    assert filehint.take_ready(env.sid, uid2).startswith("[harness hint] big.log")
    assert _touch(env, uid2) is None  # one tip per file per turn
    uid3 = db.add_message(env.sid, "user", "And once more.")
    assert _touch(env, uid3) is not None  # a new request is new evidence (2026-12-09)


def test_a_file_written_this_turn_waits_for_a_pattern_then_says_so(env):
    import os
    import time

    uid2 = db.add_message(env.sid, "user", "Generate a fictional log and check it.")
    fresh = env.ws / "fresh.log"
    fresh.write_text("2026-01-01 INFO made up\n" * 6000)
    os.utime(fresh, (time.time() + 5, time.time() + 5))
    cmd = "wc -l fresh.log"
    assert _touch(env, uid2, cmd) is None
    assert _touch(env, uid2, cmd) is None
    req = _touch(env, uid2, cmd)
    assert req is not None  # third access in the writing turn
    fs = filehint._sessions[env.sid].files[req.path]
    assert "written during this turn" in filehint.build_input(req, fs, "x", "")
    filehint._sessions.clear()
    uid3 = db.add_message(env.sid, "user", "Later turn.")
    os.utime(fresh, (time.time() - 3600, time.time() - 3600))
    assert _touch(env, uid3, cmd) is not None  # an older file: first access asks


def test_bash_names_resolve_after_cd_and_past_a_heredoc(env):
    import os
    import time

    sub = env.ws / "logs"
    sub.mkdir()
    (sub / "app.log").write_text("2026-01-01 INFO made up\n" * 6000)
    os.utime(sub / "app.log", (time.time() - 3600, time.time() - 3600))  # not written this turn
    req = filehint.observe(
        env.sid, "bash", {"command": "cd logs\ngrep -c ERROR app.log | sort"}, "3", env.roots, turn_user_msg_id=env.uid
    )
    assert req is not None and req.rel == "logs/app.log"
    filehint._sessions.clear()
    script = "\n".join(f"a{i}.b{i} = c{i}.d{i}" for i in range(30))
    cmd = f"python3 - <<'EOF'\n{script}\nEOF\nwc -c logs/app.log"
    req = filehint.observe(env.sid, "bash", {"command": cmd}, "1", env.roots, turn_user_msg_id=env.uid)
    assert req is not None and req.rel == "logs/app.log"
