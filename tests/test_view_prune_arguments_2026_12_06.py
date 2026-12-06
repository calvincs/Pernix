"""View pruning sees tool-call arguments too (2026-12-06).

Pruning counted and stubbed only `role == "tool"` rows. A long run that
writes and rewrites a page carries every file_write body in its assistant
rows, and none of it was counted or stubbed. Now the pressure sum counts
tool-call argument chars, old long string arguments of any tool become
their opening plus an unmistakable marker (valid JSON, same keys), and
file_write / file_edit refuse content that carries the marker.
"""

from __future__ import annotations

import json

import pytest

from config import settings
from core.context.compaction import PRUNED_MARKER, apply_view_pruning, stub_tool_call_arguments

BODY = "<html>" + "x" * 5_000 + "</html>"


def _call(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args)}


def test_a_long_argument_becomes_its_opening_plus_the_marker():
    tcs = json.dumps([_call("file_write", {"path": "page.html", "content": BODY})])
    out = json.loads(stub_tool_call_arguments(tcs, 2_000))
    assert out[0]["id"] == "c1" and out[0]["name"] == "file_write"
    args = json.loads(out[0]["arguments"])
    assert set(args) == {"path", "content"}
    assert args["path"] == "page.html"
    assert args["content"].startswith(BODY[:200])
    assert PRUNED_MARKER in args["content"]
    assert f"{len(BODY)} chars" in args["content"]
    assert len(args["content"]) < 400


def test_short_arguments_are_left_alone():
    tcs = json.dumps([_call("bash", {"cmd": "ls"})])
    assert stub_tool_call_arguments(tcs, 2_000) is None


def test_a_call_wrapped_in_use_tool_is_stubbed_inside_and_stays_valid_json():
    inner = json.dumps({"path": "page.html", "content": BODY})
    for wrapped in (inner, json.loads(inner)):
        tcs = [_call("use_tool", {"name": "file_write", "arguments": wrapped})]
        out = stub_tool_call_arguments(tcs, 2_000)
        args = json.loads(out[0]["arguments"])
        assert set(args) == {"name", "arguments"}
        nested = args["arguments"]
        nested = json.loads(nested) if isinstance(nested, str) else nested
        assert set(nested) == {"path", "content"}
        assert PRUNED_MARKER in nested["content"]


def test_a_bash_heredoc_is_stubbed_and_the_list_form_is_kept():
    tcs = [{"id": "c9", "function": {"name": "bash", "arguments": json.dumps({"cmd": "cat <<EOF\n" + BODY})}}]
    out = stub_tool_call_arguments(tcs, 2_000)
    assert isinstance(out, list)
    assert out[0]["id"] == "c9"
    assert PRUNED_MARKER in json.loads(out[0]["function"]["arguments"])["cmd"]


def test_stubbing_is_idempotent():
    tcs = json.dumps([_call("file_write", {"path": "p", "content": BODY})])
    once = stub_tool_call_arguments(tcs, 100)
    assert stub_tool_call_arguments(once, 100) is None


def test_view_pruning_stubs_old_assistant_arguments_but_not_recent_ones():
    rows = []
    for i in range(4):
        rows.append(
            {
                "id": 2 * i + 1,
                "role": "assistant",
                "content": "",
                "tool_calls": json.dumps([_call("file_write", {"path": "p", "content": BODY}, f"c{i}")]),
            }
        )
        rows.append({"id": 2 * i + 2, "role": "tool", "content": "Written", "tool_call_id": f"c{i}"})
    out = apply_view_pruning(rows, keep_recent=2, min_chars=2_000)
    assert [bool(m.get("_view_pruned")) for m in out] == [True, False, True, False, True, False, False, False]
    # The stored rows are untouched.
    assert PRUNED_MARKER not in rows[0]["tool_calls"]


@pytest.fixture
def prune_cfg(monkeypatch):
    monkeypatch.setattr("core.context.compiler.model_factor", lambda m: 1.0)
    monkeypatch.setattr(settings, "view_prune_keep_recent", 4, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 1_000, raising=False)
    monkeypatch.setattr(settings, "view_prune_pressure", 0.4, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", False, raising=False)


def _write_round(db, sid, root, i):
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([_call("file_write", {"path": "page.html", "content": f"v{i} " + BODY}, f"w{i}")]),
        metadata=json.dumps({"parent_user_msg_id": root}),
    )
    db.add_message(sid, "tool", "Written", tool_call_id=f"w{i}", metadata=json.dumps({"parent_user_msg_id": root}))


def test_file_write_bodies_count_toward_pressure_and_get_stubbed(prune_cfg):
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session(title="rewrites")
    root = db.add_message(sid, "user", "write the page, then rewrite it")
    for i in range(12):
        _write_round(db, sid, root, i)
    # 12 x ~5k chars of arguments, ~0 of tool results; 20k budget x 4 x 0.4
    # = 32k pressure chars, crossed by the arguments alone.
    payload = compile_context(sid, turn_user_msg_id=root, context_budget=20_000, max_output_tokens=1000)
    calls = [m for m in payload.messages if m["role"] == "assistant" and m.get("tool_calls")]
    stubbed = [m for m in calls if PRUNED_MARKER in m["tool_calls"][0]["function"]["arguments"]]
    assert stubbed and len(stubbed) < len(calls)
    # The newest call is whole, every argument string is valid JSON with
    # the same keys, and every call still has its result.
    assert PRUNED_MARKER not in calls[-1]["tool_calls"][0]["function"]["arguments"]
    for m in calls:
        assert set(json.loads(m["tool_calls"][0]["function"]["arguments"])) == {"path", "content"}
    ids = {m["tool_calls"][0]["id"] for m in calls}
    assert ids == {m["tool_call_id"] for m in payload.messages if m["role"] == "tool"}
    # Same rows, same output.
    again = compile_context(sid, turn_user_msg_id=root, context_budget=20_000, max_output_tokens=1000)
    assert json.dumps(again.messages[:-1], sort_keys=True) == json.dumps(payload.messages[:-1], sort_keys=True)


def test_file_write_refuses_the_marker(tmp_path, monkeypatch):
    from core.tools.builtin.core_tools import file_write

    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "page.html").write_text("real")
    stubbed = stub_tool_call_arguments([_call("file_write", {"path": "page.html", "content": BODY})], 100)
    out = file_write("page.html", json.loads(stubbed[0]["arguments"])["content"])
    assert out.startswith("Error") and "re-read" in out.lower()
    assert (tmp_path / "page.html").read_text() == "real"


def test_file_edit_and_multiedit_refuse_the_marker(tmp_path, monkeypatch):
    from core.tools.builtin.file_edit import file_edit, multiedit

    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "a.txt").write_text("hello world\n")
    bad = f"x {PRUNED_MARKER}: 5000 chars; the file on disk / the command's output is the record⟧"
    assert file_edit("a.txt", "hello", bad).startswith("Error")
    assert multiedit("a.txt", [{"old_string": "hello", "new_string": bad}]).startswith("Error")
    assert (tmp_path / "a.txt").read_text() == "hello world\n"
    # Ordinary edits still work.
    assert not file_edit("a.txt", "hello", "goodbye").startswith("Error")
