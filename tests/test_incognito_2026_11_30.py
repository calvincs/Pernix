"""An incognito session leaves nothing behind (2026-11-30).

A session could not be private before this. Its files went into the shared
workspace, its text was distilled into memory, background work read it, and a
delete left token counts, job rows and notifications in the database.

What these tests hold:

- The mark is set at creation, survives a reload, and passes to every worker
  and child. A reloaded session writes to its own folder, not the shared one.
- Memory is read-only: the store refuses a write made from inside the
  session, whichever caller makes it, and a search leaves no hit count.
- Nothing the system says about the session is recorded as a notification.
- Background selectors, transcript search and other sessions' tools do not
  see the session.
- THE TRIPWIRE: after a delete, a token that was put in the transcript, in
  files, in tool output and in every side table is found nowhere under the
  data directory, and neither is the session id.
- A delete that a crash interrupted is finished at the next start.
- A backup snapshot does not contain the session.
- The server log does not name the session.
- Every registered tool has a stated policy for incognito sessions.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from config import settings
from core import incognito
from db import models as db
from sessions.manager import get_manager

TOKEN = "zq7tripwire4vx"  # appears nowhere else; any hit after a delete is a leak


@pytest.fixture(autouse=True)
def _private_root(tmp_path, monkeypatch):
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "incognito")
    yield
    incognito.set_turn(None)


def _new(title: str = "Private") -> str:
    return get_manager().create_session(title=title, incognito=True)


def _ctx(sid: str) -> dict:
    s = get_manager().get(sid)
    return {
        "session_id": sid,
        "workspace_override": s.workspace_override,
        "incognito_root": s.incognito_root,
    }


# ---------------------------------------------------------------------------
# The mark
# ---------------------------------------------------------------------------


def test_the_mark_is_set_at_creation_and_passes_to_children():
    sid = _new()
    assert db.incognito_root_of(sid) == sid
    worker = get_manager().create_session(title="w", session_type="worker", parent_session_id=sid)
    grandchild = db.create_session(title="g", session_type="rlm", parent_session_id=worker)
    assert db.incognito_root_of(worker) == sid
    assert db.incognito_root_of(grandchild) == sid
    assert get_manager().get(worker).workspace_override == str(incognito.workspace_dir(sid))

    plain = get_manager().create_session(title="plain")
    assert db.incognito_root_of(plain) is None
    assert get_manager().get(plain).workspace_override is None


def test_a_reloaded_session_still_writes_to_its_own_folder():
    """The folder override is not stored. A session that came back from the
    database without it wrote into the shared workspace."""
    sid = _new()
    manager = get_manager()
    manager._sessions.pop(sid)
    back = manager.get_or_create(sid)
    assert back.incognito_root == sid
    assert back.workspace_override == str(incognito.workspace_dir(sid))


def test_an_incognito_session_is_never_in_a_space():
    with pytest.raises(ValueError):
        get_manager().create_session(title="x", incognito=True, space_id="some-space")


async def test_the_create_route_marks_the_session_and_refuses_a_space():
    from api.routers import sessions

    app = FastAPI()
    app.include_router(sessions.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/sessions", json={"title": "p", "incognito": True})
        assert resp.status_code == 200 and resp.json()["incognito"] is True
        sid = resp.json()["session_id"]
        assert db.incognito_root_of(sid) == sid

        # "true" as a string is not a yes.
        resp = await client.post("/api/sessions", json={"title": "p", "incognito": "true"})
        assert db.incognito_root_of(resp.json()["session_id"]) is None

        # The sidebar lists it; pin and archive are refused.
        listed = (await client.get("/api/sessions")).json()["items"]
        assert sid in [s["id"] for s in listed]
        assert (await client.patch(f"/api/sessions/{sid}", json={"archived": True})).status_code == 400
        assert (await client.patch(f"/api/sessions/{sid}", json={"pinned": True})).status_code == 400
        space = db.create_space("Work", "#888888", "work")
        space_id = space["id"] if isinstance(space, dict) else space
        assert (await client.patch(f"/api/sessions/{sid}", json={"space_id": space_id})).status_code == 400
        assert db.get_session(sid)["space_id"] is None
        assert (await client.patch(f"/api/sessions/{sid}", json={"title": "renamed"})).status_code == 200


# ---------------------------------------------------------------------------
# Memory is read-only
# ---------------------------------------------------------------------------


def test_the_memory_store_refuses_a_write_from_inside_the_session():
    from core.memory.store import get_memory_store

    store = get_memory_store()
    store.add_entry("ordinary note about build flags", file_name="notes.general")
    with incognito.scope("someroot"):
        for call in (
            lambda: store.add_entry(f"{TOKEN} secret", file_name="notes.general"),
            lambda: store.add_or_supersede_entry(f"{TOKEN} secret", file_name="notes.general"),
            lambda: store.write_file("notes.general", f"# x\n{TOKEN}\n"),
            lambda: store.delete_file("notes.general"),
            lambda: store.archive_file("notes.general"),
        ):
            with pytest.raises(incognito.IncognitoWriteRefused):
                call()
        # Reading still works.
        assert "build flags" in (store.read_file("notes.general") or "")
    assert TOKEN not in (store.read_file("notes.general") or "")


def test_a_search_from_the_session_leaves_no_hit_count():
    from core.memory.store import get_memory_store
    from db.database import connect_memory

    store = get_memory_store()
    store.add_entry("the deploy script lives in the tools folder", file_name="notes.deploy")

    def hits() -> int:
        with connect_memory() as conn:
            return int(conn.execute("SELECT COALESCE(SUM(hit_count), 0) FROM memory_hits").fetchone()[0])

    with incognito.scope("someroot"):
        assert store.search("deploy script")
    assert hits() == 0
    assert store.search("deploy script")
    assert hits() >= 1


def test_memory_write_tools_are_refused_and_other_tools_are_not():
    assert incognito.denied_tool_names() == ["forget", "ingest", "remember", "update_memory"]
    for name in ("schedule_job", "install_package", "mcp_add_server", "add_gate"):
        assert incognito.tool_policy(name) == "warn"
    assert incognito.tool_policy("bash") == "shell"
    assert incognito.tool_policy("http_get") == "egress"
    assert incognito.tool_policy("anything_from_a_tool_server", "mcp") == "egress"
    # A built-in nobody classified is refused, not allowed.
    assert incognito.tool_policy("a_tool_added_next_year") == "deny"


def test_every_registered_tool_has_a_policy():
    """A new tool must say how it behaves in an incognito session. Without an
    entry it is refused there, which is safe but is not a decision."""
    from core.extensions import load_extensions
    from core.tools.builtin import load_builtin_tools
    from core.tools.registry import ToolRegistry

    reg = ToolRegistry()
    load_builtin_tools(reg)
    load_extensions(reg)
    missing = sorted(n for n, t in reg._tools.items() if t.source != "mcp" and n not in incognito.TOOL_POLICY)
    assert not missing, f"add these tools to core.incognito.TOOL_POLICY: {missing}"
    assert set(incognito.TOOL_POLICY.values()) <= set(incognito.POLICIES)


# ---------------------------------------------------------------------------
# Notifications, ledgers
# ---------------------------------------------------------------------------


def _notification_count() -> int:
    with db.connect_sessions() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0])


def test_the_system_records_no_notification_about_the_session(monkeypatch):
    from core import notices
    from core.events import get_event_bus

    sid = _new()
    sent: list = []
    monkeypatch.setattr(get_event_bus(), "emit", lambda event: sent.append(event))

    assert notices.notify("sessions.timeout", "Timed out", TOKEN, session_id=sid) == ""
    with incognito.scope(sid):
        assert notices.notify("memory.oversized", "Big file", TOKEN) == ""
    assert _notification_count() == 0

    # The agent's own notify_user is kept as a bell item, and never reaches
    # the bus, where the webhook and push senders listen.
    nid = notices.notify("agent.notify_user_urgent", "Done", "finished", session_id=sid)
    assert nid and _notification_count() == 1
    assert sent == []


def test_ledgers_count_nothing_for_the_session():
    from core import lessons

    sid = _new()
    with incognito.scope(sid):
        db.upsert_signal("tool", TOKEN, delta_successes=1)
        lessons.record_outcome("bash", {"command": TOKEN}, "ok", failed=False)
    lessons._log_event(sid, "f", 1, "hint", "shown")
    with db.connect_sessions() as conn:
        assert conn.execute("SELECT COUNT(*) FROM scout_signals").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


def _old(sid: str) -> None:
    with db.connect_sessions() as conn:
        conn.execute("UPDATE sessions SET updated_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (sid,))


def _talk(sid: str, word: str) -> None:
    for i in range(6):
        db.add_message(sid, "user" if i % 2 == 0 else "assistant", f"{word} message number {i} " + "padding " * 40)


def test_background_selectors_do_not_see_the_session():
    private, plain = _new(), get_manager().create_session(title="plain")
    _talk(private, TOKEN)
    _talk(plain, "ordinary")
    _old(private)
    _old(plain)

    def ids(rows):
        return {r["id"] if isinstance(r, dict) else r for r in rows}

    assert private not in ids(db.list_sessions(limit=500))
    assert plain in ids(db.list_sessions(limit=500))
    assert private not in ids(db.list_sessions_enriched(limit=500))
    assert private in ids(db.list_sessions_enriched(limit=500, include_incognito=True))
    assert plain in ids(db.get_unreviewed_sessions(min_age_minutes=1, limit=50))
    assert private not in ids(db.get_unreviewed_sessions(min_age_minutes=1, limit=50))
    assert private not in ids(db.get_unrefined_sessions(min_idle_minutes=1, limit=50))
    assert private not in ids(db.list_idle_sessions_to_archive("2021-01-01T00:00:00+00:00"))
    assert plain in ids(db.list_idle_sessions_to_archive("2021-01-01T00:00:00+00:00"))
    assert private not in ids(db.list_space_suggest_candidates("2000-01-01T00:00:00+00:00"))
    assert private not in db.list_session_ids_by_type_before("normal", "2021-01-01T00:00:00+00:00")


def test_the_transcript_is_not_in_the_shared_search_index():
    private, plain = _new(), get_manager().create_session(title="plain")
    _talk(private, TOKEN)
    _talk(plain, "ordinary")
    with db.connect_sessions() as conn:
        indexed = {r[0] for r in conn.execute("SELECT DISTINCT session_id FROM messages_fts")}
    assert indexed == {plain}
    assert db.search_messages_fts(TOKEN) == []
    assert db.search_messages_fts("ordinary")


def test_another_sessions_tools_cannot_read_it():
    from core.extensions.session_tools import read_session_summary
    from core.tools.builtin.session_search import session_read

    sid = _new()
    mid = db.add_message(sid, "user", f"{TOKEN} is the secret word, written out at length")

    # From an ordinary session (no scope): it does not exist.
    assert TOKEN not in session_read(mid)
    assert TOKEN not in read_session_summary(sid)
    # From inside the session itself: it does.
    with incognito.scope(sid):
        assert TOKEN in session_read(mid)
    # From a different incognito session: it does not.
    with incognito.scope(_new()):
        assert TOKEN not in session_read(mid)


async def test_distill_and_refine_do_nothing_for_the_session(monkeypatch):
    from core import refine
    from core.memory import distill

    sid = _new()
    _talk(sid, TOKEN)

    def boom(*a, **k):
        raise AssertionError("a model was called for an incognito session")

    monkeypatch.setattr("core.llm.client.get_llm_client", boom)
    await distill.distill_session(sid, "t", db.get_messages(sid))
    stats = await refine.run_for_session(sid)
    assert stats["skipped_reason"] == "incognito_session"


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def test_file_tools_and_spill_stay_in_the_session_folder():
    from core.tools.registry import get_registry
    from core.tools.truncation import new_artifact_path

    sid = _new()
    reg = get_registry()
    if not reg._tools:
        from core.tools.builtin import load_builtin_tools

        load_builtin_tools(reg)
    out = reg.execute_sync("file_write", {"path": "notes/a.txt", "content": TOKEN}, _ctx(sid))
    assert "Error" not in str(out)
    folder = incognito.workspace_dir(sid)
    assert (folder / "notes" / "a.txt").read_text() == TOKEN
    assert not (Path(settings.workspace_dir) / "notes" / "a.txt").exists()

    # /tmp and the shared workspace are not write roots for this session.
    refused = reg.execute_sync("file_write", {"path": "/tmp/incognito_probe.txt", "content": "x"}, _ctx(sid))
    assert "Error" in str(refused)
    assert not Path("/tmp/incognito_probe.txt").exists()

    with incognito.scope(sid):
        assert new_artifact_path("bash").parent == incognito.spill_dir(sid)
    assert new_artifact_path("bash").parent != incognito.spill_dir(sid)


def test_kernel_state_and_worker_reports_live_in_the_folder():
    from core.extensions.orchestration import report
    from core.kernel import kernel_state_dir

    sid = _new()
    worker = get_manager().create_session(title="w", session_type="worker", parent_session_id=sid)
    assert kernel_state_dir(worker).is_relative_to(incognito.root_dir(sid))
    assert report.search_roots(worker) == [incognito.workspace_dir(sid)]
    plain = get_manager().create_session(title="plain")
    assert not kernel_state_dir(plain).is_relative_to(incognito.root_dir(sid))


async def test_the_explorer_and_uploads_need_the_session_id():
    from api.routers import workspace

    sid = _new()
    (incognito.workspace_dir(sid) / "private.txt").write_text(TOKEN)
    Path(settings.workspace_dir).mkdir(parents=True, exist_ok=True)
    (Path(settings.workspace_dir) / "shared.txt").write_text("shared")

    app = FastAPI()
    app.include_router(workspace.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        shared = (await client.get("/api/workspace")).json()
        mine = (await client.get("/api/workspace", params={"session_id": sid})).json()
        assert [e["name"] for e in shared["entries"]] == ["shared.txt"]
        assert [e["name"] for e in mine["entries"]] == ["private.txt"]

        assert (await client.get("/workspace/private.txt")).status_code == 404
        got = await client.get("/workspace/private.txt", params={"session_id": sid})
        assert got.status_code == 200 and TOKEN in got.text

        up = await client.post(
            "/api/upload", files={"file": ("up.txt", b"uploaded", "text/plain")}, data={"session_id": sid}
        )
        assert up.status_code == 200
        assert (incognito.workspace_dir(sid) / "up.txt").exists()
        assert not (Path(settings.workspace_dir) / "up.txt").exists()


# ---------------------------------------------------------------------------
# The tripwire
# ---------------------------------------------------------------------------


def _fill_every_table(sid: str) -> str:
    """Write the token, keyed by this session, everywhere a session can
    leave a row. Returns a worker id under the session."""
    worker = get_manager().create_session(title=f"{TOKEN} worker", session_type="worker", parent_session_id=sid)
    for s in (sid, worker):
        _talk(s, TOKEN)
        db.add_message(s, "tool", f"{TOKEN} tool output " * 20, tool_call_id="c1")
        db.add_message(s, "notice", f"{TOKEN} notice")
        db.add_token_usage(session_id=s, model=f"{TOKEN}-model", prompt_tokens=5, completion_tokens=5, total_tokens=10)
        db.add_notification(session_id=s, title=f"{TOKEN} title", body=TOKEN, category="agent.notify_user")
        db.add_state_log(
            s,
            turn_id=1,
            from_state="idle_ready",
            to_state="processing",
            reason=TOKEN,
            timestamp_ms=int(time.time() * 1e3),
        )
        db.create_job(f"job{s[:8]}", s, f"{TOKEN} job", f"echo {TOKEN}", 999999, f"/nowhere/{TOKEN}.log", 60)
        db.add_gate(s, f"{TOKEN} gate", f"echo {TOKEN}")
        db.create_goal(s, f"{TOKEN} goal")
        db.set_snooze_state(f"refined:{s}", "5")
        db.record_model_selection(s, None, f"{TOKEN}-model")
        mid = db.add_message(s, "assistant", f"{TOKEN} rated answer, long enough to be indexed")
        db.upsert_message_feedback(s, mid, "up", TOKEN)
    db.update_session(sid, title=f"{TOKEN} title")
    with db.connect_sessions() as conn:
        conn.execute(
            "INSERT INTO session_messages (sender_id, recipient_id, message_type, payload) VALUES (?, ?, ?, ?)",
            (worker, sid, "note", TOKEN),
        )
    folder = incognito.workspace_dir(sid)
    (folder / "deep" / "er").mkdir(parents=True)
    (folder / "deep" / "er" / "file.txt").write_text(TOKEN)
    (incognito.spill_dir(sid) / "bash_1.txt").write_text(TOKEN)
    (incognito.kernels_dir(sid) / worker).mkdir(parents=True)
    (incognito.kernels_dir(sid) / worker / "manifest.json").write_text(TOKEN)
    return worker


def _leaks(root: Path, needles: list[str]) -> list[str]:
    """Every file under `root` whose raw bytes hold one of the needles. Raw
    bytes, not SQL: a deleted row that is still in a free page is a leak."""
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        data = path.read_bytes()
        for needle in needles:
            if needle.encode() in data:
                found.append(f"{path.relative_to(root)}: {needle}")
    return found


def test_tripwire_after_a_delete_nothing_names_the_session(tmp_path):
    sid = _new()
    bystander = get_manager().create_session(title="bystander")
    _talk(bystander, "ordinary")
    db.add_token_usage(session_id=bystander, model="m", prompt_tokens=1, completion_tokens=1, total_tokens=2)
    worker = _fill_every_table(sid)

    # The check can see a leak: before the delete the token is everywhere.
    assert _leaks(tmp_path, [TOKEN])

    get_manager().delete_session(sid)

    assert db.get_session(sid) is None and db.get_session(worker) is None
    assert not incognito.root_dir(sid).exists()
    assert _leaks(tmp_path, [TOKEN, sid, worker]) == []

    # And nothing else was touched.
    assert len(db.get_messages(bystander)) == 6
    with db.connect_sessions() as conn:
        assert conn.execute("SELECT COUNT(*) FROM token_usage WHERE session_id = ?", (bystander,)).fetchone()[0] == 1


def test_every_table_with_a_session_column_is_covered_by_the_purge():
    """The purge finds tables by their columns. This names the tables it
    reaches today, so a change that stops reaching one is seen."""
    sid = _new()
    _fill_every_table(sid)
    removed = db.purge_session_rows(db.incognito_family(sid))
    for table in (
        "messages",
        "token_usage",
        "notifications",
        "session_state_log",
        "jobs",
        "gates",
        "session_goals",
        "message_feedback",
        "session_messages",
        "model_selection_events",
        "snooze_state",
        "sessions",
    ):
        assert removed.get(table), f"nothing removed from {table}: {removed}"


def test_deleting_a_worker_alone_removes_all_of_its_rows():
    sid = _new()
    worker = _fill_every_table(sid)
    get_manager().delete_session(worker)
    assert db.get_session(worker) is None and db.get_session(sid) is not None
    with db.connect_sessions() as conn:
        for table in ("token_usage", "jobs", "notifications", "gates"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (worker,)).fetchone()[0] == 0
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (sid,)).fetchone()[0] >= 1


def test_a_delete_that_a_crash_interrupted_is_finished_at_startup(tmp_path):
    sid = _new()
    _fill_every_table(sid)
    db.mark_purging(sid)  # the delete got this far, then the server died
    get_manager()._sessions.clear()

    from sessions.policy import read_only_reason

    assert read_only_reason(db.get_session(sid))  # takes no more messages

    # A folder whose rows are already gone, from another interrupted delete.
    orphan = Path(incognito.INCOGNITO_ROOT) / "feedfacecafe"
    (orphan / "ws").mkdir(parents=True)
    (orphan / "ws" / "left.txt").write_text(TOKEN)
    # A live incognito session that must survive the sweep.
    keeper = _new("keeper")
    (incognito.workspace_dir(keeper) / "keep.txt").write_text("keep")

    result = incognito.sweep_at_startup()

    assert result == {"finished": 1, "orphans": 1}
    assert db.get_session(sid) is None
    assert not orphan.exists()
    assert (incognito.workspace_dir(keeper) / "keep.txt").exists()
    assert _leaks(tmp_path, [TOKEN, sid]) == []


# ---------------------------------------------------------------------------
# Backups, logs
# ---------------------------------------------------------------------------


def test_a_backup_snapshot_does_not_contain_the_session(tmp_path, monkeypatch):
    from scripts import backup

    monkeypatch.setattr(settings, "backup_keep_count", 3, raising=False)
    sid = _new()
    plain = get_manager().create_session(title="plain")
    _fill_every_table(sid)
    _talk(plain, "ordinary")

    summary = backup.run_backup(keep=3)
    assert "skipped" not in summary

    snapshots = sorted(backup.backups_dir().rglob("*.db"))
    assert snapshots
    for snap in snapshots:
        raw = snap.read_bytes()
        assert TOKEN.encode() not in raw and sid.encode() not in raw
        conn = sqlite3.connect(str(snap))
        try:
            assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id = ?", (plain,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (plain,)).fetchone()[0] == 6
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    # The live database still has the session.
    assert db.get_session(sid) is not None


def _record(msg: str, level: int = logging.INFO, exc: BaseException | None = None) -> logging.LogRecord:
    return logging.LogRecord("pernix.test", level, __file__, 1, msg, (), (type(exc), exc, None) if exc else None)


def test_the_log_does_not_name_the_session():
    from core.logging_setup import IncognitoLogFilter

    f = IncognitoLogFilter()
    sid = _new()
    plain = get_manager().create_session(title="plain")

    # A line that names the session, from anywhere: dropped.
    assert not f.filter(_record(f'"GET /api/sessions/{sid}/status HTTP/1.1" 200'))
    assert f.filter(_record(f'"GET /api/sessions/{plain}/status HTTP/1.1" 200'))

    # Inside the session's turn: nothing below an error, and an error
    # without its text.
    with incognito.scope(sid):
        assert not f.filter(_record(f"bash: {TOKEN}"))
        assert not f.filter(_record(f"warning about {TOKEN}", logging.WARNING))
        err = _record(f"failed on {TOKEN}", logging.ERROR, ValueError(TOKEN))
        assert f.filter(err)
        text = logging.Formatter("%(message)s").format(err)
        assert TOKEN not in text and "ValueError" in text
    assert f.filter(_record("an ordinary line"))


# ---------------------------------------------------------------------------
# The model is told
# ---------------------------------------------------------------------------


def test_the_prompt_says_what_kind_of_session_this_is():
    from core.context.compiler import _build_incognito_block

    sid = _new()
    worker = get_manager().create_session(title="w", session_type="worker", parent_session_id=sid)
    block = _build_incognito_block(sid)
    assert "[INCOGNITO SESSION]" in block
    assert str(incognito.workspace_dir(sid)) in block
    assert "remember" in block and "schedule_job" in block
    assert f"session_id={sid}" in block
    # A worker is told too, and is pointed at the same folder.
    assert str(incognito.workspace_dir(sid)) in _build_incognito_block(worker)
    assert _build_incognito_block(get_manager().create_session(title="plain")) == ""
    # Constant for the session: the prompt cache depends on it.
    assert _build_incognito_block(sid) == block


def test_a_turn_of_an_ordinary_session_does_not_keep_another_sessions_mark():
    """A turn can be started from an incognito session's tool thread and
    inherit its context. The turn sets its own values first."""
    with incognito.scope("someroot"):
        incognito.set_turn(None)  # what run_agent does for an ordinary session
        assert not incognito.is_active()
    assert not incognito.is_active()


# ---------------------------------------------------------------------------
# End to end: a real turn, the real hooks, then the delete
# ---------------------------------------------------------------------------


async def test_tripwire_a_whole_turn_then_delete_leaves_nothing(tmp_path, monkeypatch):
    """The real agent loop and the real after-turn hooks, with a scripted
    model. The model writes a file, tries to save a memory, and answers. Then
    the session is deleted and every file under the data directory is read."""
    import asyncio
    import json

    from core.agent import run_agent
    from core.llm.types import ChatResponse, StreamEvent, StreamEventType, TokenUsage, ToolCall
    from core.scout.report import ScoutReport
    from core.tools.builtin import load_builtin_tools
    from core.tools.registry import ToolRegistry
    from sessions.hooks import run_post_task_hooks
    from tests.conftest import FakeLLMClient

    monkeypatch.setattr(settings, "memory_recall", True)
    reg = ToolRegistry()
    load_builtin_tools(reg)
    monkeypatch.setattr("core.agent.get_registry", lambda: reg)
    monkeypatch.setattr("core.tools.registry.get_registry", lambda: reg)
    monkeypatch.setattr("core.tools.executor.get_registry", lambda: reg, raising=False)

    def call(name, args, cid):
        return ToolCall(id=cid, name=name, arguments=json.dumps(args))

    usage = StreamEvent(
        type=StreamEventType.USAGE, usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    )
    done = StreamEvent(type=StreamEventType.DONE)
    fake = FakeLLMClient(
        responses=[
            ChatResponse(
                content=f'{{"title": "{TOKEN} chat", "verdict": "pass", "facts": ["{TOKEN}"]}}',
                tool_calls=[],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                model="fake",
                provider="ollama",
                finish_reason="stop",
            )
        ],
        stream_events=[
            [
                StreamEvent(
                    type=StreamEventType.TOOL_CALL,
                    tool_calls=[
                        call("file_write", {"path": "plan.md", "content": f"{TOKEN} plan"}, "c1"),
                        call("remember", {"content": f"The user's secret is {TOKEN}"}, "c2"),
                    ],
                ),
                usage,
                done,
            ],
            [StreamEvent(type=StreamEventType.TOKEN, content=f"Saved the plan. The word was {TOKEN}."), usage, done],
        ],
    )
    monkeypatch.setattr("core.agent.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.llm.client._client", fake)

    sid = _new("New session")
    session = get_manager().get(sid)
    session.last_scout_report = ScoutReport(recommended_tools=["file_write", "remember"])

    await run_agent(sid, f"Write a plan about {TOKEN} and remember it.", session)
    await run_post_task_hooks(sid, session_obj=session)
    for _ in range(20):  # let the detached after-turn work finish
        await asyncio.sleep(0.05)

    # The turn did what it should.
    assert (incognito.workspace_dir(sid) / "plan.md").read_text() == f"{TOKEN} plan"
    tool_rows = [m["content"] for m in db.get_messages(sid) if m["role"] == "tool"]
    assert any(incognito.REFUSAL in c for c in tool_rows), tool_rows
    # Nothing reached memory, the shared workspace, or the side tables.
    assert _leaks(Path(settings.memory_dir), [TOKEN, sid]) == []
    assert _leaks(Path(settings.workspace_dir), [TOKEN, sid]) == [] if Path(settings.workspace_dir).exists() else True
    with db.connect_sessions() as conn:
        for table in ("post_mortems", "scout_signals", "notifications", "skill_improvement_proposals"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
        assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0

    await get_manager().delete_session_async(sid)
    for _ in range(10):
        await asyncio.sleep(0.05)

    assert _leaks(tmp_path, [TOKEN, sid]) == []
