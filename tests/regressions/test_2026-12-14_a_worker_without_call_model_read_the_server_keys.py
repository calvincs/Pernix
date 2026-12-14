"""Regression — 2026-12-14, a worker went round its tool list to call a paid model.

A session had to send two workspace files (83 KB) to a larger model. call_model
took only a prompt string, so the files would have to be copied into the call by
hand. The session gave the job to a `transform` worker instead, and wrote "call
call_model" into its task. A transform worker has no call_model. It read the
server process's environment for the provider key, imported the server's own
call_model in a side process and ran it there: the call was billed with no
session on its usage row and no paid-model notice.

Fixed at each step:

- call_model reads `files` itself and can keep the reply in `save_to`;
- everything that can refuse the call is checked before the model is asked;
- a call that passes its time limit is cancelled, and the limit is longer;
- spawn_worker refuses a task that names a tool the kind does not have;
- the shell refuses a read of another process's environment and says what to use.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import core.extensions.model_mgmt as mm
import core.extensions.orchestration as orch
from config import settings
from core.agent import _is_near_duplicate_call
from core.extensions.model_mgmt import call_model
from core.extensions.orchestration import kinds
from core.tools.builtin.core_tools import _check_command_security
from db import models as db

MODEL = "vendor/large"


@pytest.fixture
def ws():
    root = Path(settings.workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)


def _client(monkeypatch, reply="the review", window=1_000_000, delay=0.0):
    """A client that records what it was sent and answers `reply`."""
    import core.llm.client as llm_client

    fake = MagicMock()
    fake.router.registry.resolve_model_id = lambda m: m
    fake.router.registry.get_model_info = lambda m: MagicMock(context_length=window)
    fake.sent = []
    fake.cancelled = threading.Event()

    async def chat(messages, model="", max_tokens=0, **_kw):
        fake.sent.append(messages)
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            fake.cancelled.set()
            raise
        resp = MagicMock()
        resp.content, resp.model, resp.provider = reply, model, "test"
        return resp

    fake.chat = chat

    async def list_models():
        return []

    fake.list_models = list_models
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: fake)
    return fake


# ---------------------------------------------------------------------------
# files: the harness reads them
# ---------------------------------------------------------------------------


def test_files_reach_the_model_whole_and_before_the_prompt(monkeypatch, ws, loop):
    (ws / "notes").mkdir()
    grading = "line one\n" + "x" * 60_000 + "\nlast line of grading\n"
    (ws / "notes" / "grading.md").write_text(grading)
    (ws / "notes" / "transcript.md").write_text("no newline at the end")
    client = _client(monkeypatch)

    out = call_model(
        MODEL, "Review both files.", files=["notes/grading.md", "notes/transcript.md"], _context={"_loop": loop}
    )

    assert "the review" in out and not out.startswith("Error:")
    sent = client.sent[0][-1]["content"]
    assert f'<file name="notes/grading.md">\n{grading}</file>' in sent
    assert '<file name="notes/transcript.md">\nno newline at the end\n</file>' in sent
    assert sent.endswith("Review both files.")
    assert sent.index("</file>") < sent.index("Review both files.")


@pytest.mark.parametrize("files", ["notes.md", '["notes.md"]'], ids=["bare path", "json string"])
def test_files_given_as_a_string_are_understood(monkeypatch, ws, loop, files):
    (ws / "notes.md").write_text("hello")
    client = _client(monkeypatch)

    out = call_model(MODEL, "q", files=files, _context={"_loop": loop})

    assert not out.startswith("Error:")
    assert '<file name="notes.md">\nhello\n</file>' in client.sent[0][-1]["content"]


def test_a_call_without_files_sends_the_prompt_unchanged(monkeypatch, loop):
    client = _client(monkeypatch)

    call_model(MODEL, "just a question", _context={"_loop": loop})

    assert client.sent[0] == [{"role": "user", "content": "just a question"}]


@pytest.mark.parametrize(
    "make, files, expect",
    [
        (lambda ws: None, ["missing.md"], "File not found"),
        (lambda ws: (ws / "a.bin").write_bytes(b"\x00\x01\x02"), ["a.bin"], "binary"),
        (lambda ws: None, ["../../etc/passwd"], "Error:"),
        (lambda ws: None, [f"f{i}.md" for i in range(mm._FILES_MAX + 1)], "at most"),
        (lambda ws: None, [3], "must be a list"),
        (lambda ws: (ws / "big.md").write_text("y" * (mm._FILES_MAX_CHARS + 1)), ["big.md"], "characters together"),
    ],
    ids=["missing", "binary", "outside the workspace", "too many", "not paths", "too large"],
)
def test_a_bad_files_argument_is_refused_before_the_model_is_asked(monkeypatch, ws, loop, make, files, expect):
    make(ws)
    client = _client(monkeypatch)

    out = call_model(MODEL, "q", files=files, _context={"_loop": loop})

    assert out.startswith("Error:") and expect in out
    assert client.sent == []


def test_an_input_larger_than_the_model_window_is_refused_before_the_call(monkeypatch, ws, loop):
    (ws / "long.md").write_text("z" * 200_000)  # about 50,000 tokens
    client = _client(monkeypatch, window=32_000)

    out = call_model(MODEL, "q", files=["long.md"], _context={"_loop": loop})

    assert out.startswith("Error:") and "32,000" in out
    assert client.sent == []


# ---------------------------------------------------------------------------
# save_to: the reply as the model wrote it
# ---------------------------------------------------------------------------


def test_save_to_writes_the_reply_without_the_header_line(monkeypatch, ws, loop):
    reply = "## Review\n\nFirst point.\nSecond point.\n"
    _client(monkeypatch, reply=reply)

    out = call_model(MODEL, "q", save_to="out/review.md", _context={"_loop": loop})

    assert (ws / "out" / "review.md").read_text() == reply
    assert out.startswith(f"[{MODEL} via test")  # the reply is still returned
    assert reply in out and "out/review.md" in out


def test_save_to_an_existing_file_is_refused_before_the_call(monkeypatch, ws, loop):
    (ws / "review.md").write_text("earlier work")
    client = _client(monkeypatch)

    out = call_model(MODEL, "q", save_to="review.md", _context={"_loop": loop})

    assert out.startswith("Error:") and "already exists" in out
    assert client.sent == []
    assert (ws / "review.md").read_text() == "earlier work"


def test_save_to_outside_the_write_roots_is_refused_before_the_call(monkeypatch, ws, loop):
    client = _client(monkeypatch)

    out = call_model(MODEL, "q", save_to="/etc/review.md", _context={"_loop": loop})

    assert out.startswith("Error:")
    assert client.sent == []


def test_a_failed_call_saves_nothing(monkeypatch, ws, loop):
    _client(monkeypatch, reply="")

    out = call_model(MODEL, "q", save_to="review.md", _context={"_loop": loop})

    assert out.startswith("Error:")
    assert not (ws / "review.md").exists()


def test_the_fallback_reply_is_the_one_saved(monkeypatch, ws, loop):
    import core.llm.client as llm_client

    fake = _client(monkeypatch)

    async def chat(messages, model="", max_tokens=0, **_kw):
        resp = MagicMock()
        resp.content, resp.model, resp.provider = ("" if model == MODEL else "backup answer"), model, "test"
        return resp

    fake.chat = chat
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: fake)

    out = call_model(MODEL, "q", fallback_model="vendor/backup", save_to="review.md", _context={"_loop": loop})

    assert "answered by fallback" in out
    assert (ws / "review.md").read_text() == "backup answer"


# ---------------------------------------------------------------------------
# time limit
# ---------------------------------------------------------------------------


def test_a_call_past_its_time_limit_is_cancelled_and_says_so(monkeypatch, loop):
    monkeypatch.setattr(mm, "_CALL_TIMEOUT_S", 0.2)
    client = _client(monkeypatch, delay=30)

    started = time.monotonic()
    out = call_model(MODEL, "q", _context={"_loop": loop})

    assert time.monotonic() - started < 5
    assert out.startswith("Error:") and "timeout" in out and "[transient]" in out
    assert "did not answer in time" in out  # the advice not to send the same call again
    assert client.cancelled.wait(2), "the request went on running after the time limit"


def test_both_tries_fit_inside_the_tool_time_limit():
    assert mm._CALL_TIMEOUT_S < mm._TOOL_TIMEOUT_S
    assert mm._CALL_TIMEOUT_WITH_FALLBACK_S + mm._FALLBACK_TIMEOUT_S < mm._TOOL_TIMEOUT_S


def test_the_time_limit_text_is_not_read_as_a_bad_model_id():
    """ "400" and "404" in an error mean a bad model id; a limit in seconds must not match."""
    for limit in (mm._CALL_TIMEOUT_S, mm._CALL_TIMEOUT_WITH_FALLBACK_S, mm._FALLBACK_TIMEOUT_S):
        assert not any(tok in f"timeout after {int(limit)} s" for tok in mm._BAD_MODEL_ERR)


# ---------------------------------------------------------------------------
# duplicate-call filter
# ---------------------------------------------------------------------------


def _call(**args):
    return {"name": "call_model", "arguments": args}


def test_the_same_question_about_another_file_is_not_a_duplicate():
    a = _call(model=MODEL, prompt="Review this.", files=["a.md"])
    assert not _is_near_duplicate_call(a, _call(model=MODEL, prompt="Review this.", files=["b.md"]), "call_model")
    assert not _is_near_duplicate_call(a, _call(model=MODEL, prompt="Review this."), "call_model")
    assert _is_near_duplicate_call(a, _call(model=MODEL, prompt="review  this.", files=["a.md"]), "call_model")


def test_the_same_call_saved_to_another_file_is_not_a_duplicate():
    a = _call(model=MODEL, prompt="q", save_to="one.md")
    assert not _is_near_duplicate_call(a, _call(model=MODEL, prompt="q", save_to="two.md"), "call_model")


# ---------------------------------------------------------------------------
# spawn_worker: the task against the kind
# ---------------------------------------------------------------------------

TOOLS = ["bash", "call_model", "file_read", "file_write", "recall", "search_web", "notify_parent", "browser"]


def test_a_task_that_names_a_tool_outside_the_kind_is_found():
    transform = kinds.resolve_kind("transform")
    task = "Read both files, then call call_model with model='vendor/large' and save the reply."
    assert kinds.tools_outside_kind(transform, task, TOOLS) == ["call_model"]


@pytest.mark.parametrize(
    "task",
    [
        "Convert data.csv to JSON with file_read and file_write, then notify_parent.",
        "Recall the format and open the result in a browser-friendly layout.",  # ordinary words
        "Keep the column named call_model_id as it is.",  # a longer identifier, not the tool
    ],
)
def test_a_task_the_kind_can_do_is_not_flagged(task):
    assert kinds.tools_outside_kind(kinds.resolve_kind("transform"), task, TOOLS) == []


def test_spawn_worker_refuses_the_mismatch_and_creates_no_session(monkeypatch):
    from sessions.manager import SessionManager

    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    parent_id = mgr.create_session(title="Parent")
    before = len(db.get_worker_sessions(parent_id))
    monkeypatch.setattr(orch, "_tools_missing_from_kind", lambda kind, task: ["call_model"])

    out = orch.spawn_worker(
        task_description="Call call_model on the two files.",
        kind="transform",
        _context={"session_id": parent_id},
    )

    assert out.startswith("Error: worker not spawned")
    assert "call_model" in out and "without `kind`" in out
    assert len(db.get_worker_sessions(parent_id)) == before


def test_a_failed_tool_check_does_not_stop_a_spawn(monkeypatch):
    import core.tools.registry as registry

    def boom():
        raise RuntimeError("registry not ready")

    monkeypatch.setattr(registry, "get_registry", boom)
    assert orch._tools_missing_from_kind(kinds.resolve_kind("transform"), "call call_model") == []


# ---------------------------------------------------------------------------
# shell: another process's environment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat /proc/7/environ | tr '\\0' '\\n' | grep -i key",
        "tr '\\0' '\\n' < /proc/$PPID/environ",
        "cat > tmp/run.py <<'EOF'\nwith open('/proc/7/environ','rb') as f:\n    data = f.read()\nEOF\npython tmp/run.py",
    ],
    ids=["cat", "variable pid", "script in a heredoc"],
)
def test_reading_another_process_environment_is_refused_with_the_way_forward(command):
    out = _check_command_security(command)
    assert out and out.startswith("Error:")
    assert "call_model" in out and "notify_parent" in out


@pytest.mark.parametrize(
    "command",
    ["cat /proc/self/environ", "cat /proc/1234/status", "env | sort", "ls /proc/7/"],
)
def test_ordinary_proc_reads_still_run(command):
    assert _check_command_security(command) is None
