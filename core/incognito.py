"""Incognito sessions: the mark, the folder, and the running-turn scope.

An incognito session reads long-term memory and writes none. Everything it
makes lives in one folder, and delete removes the folder and every row that
names the session. No background work reads it.

Three things live here because every other module needs them:

* the folder layout (`root_dir` and friends),
* `root_of(session_id)`, the one answer to "is this session incognito",
* the running-turn scope (`active_root`), a ContextVar the sinks read. The
  memory store, the notification writer and the ledgers refuse to write
  while it is set, so a caller that forgot to check the session is stopped
  at the place the data would have landed.

The scope is set in three places: at the start of every agent turn, around
every tool call (tools run on pool threads that do not inherit a context),
and by `scope()` for work done for a session outside its turn.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger("pernix.incognito")

# Beside the workspace, not inside it: nothing another session can list,
# search or open is under this folder. Module attribute so tests repoint it.
INCOGNITO_ROOT = Path("data/incognito")

# What a refused tool or write tells the model. One fixed line, so the model
# learns it once and the user sees the same words every time.
REFUSAL = "Not available in an incognito session — nothing from this session is kept."

_ACTIVE: contextvars.ContextVar[str | None] = contextvars.ContextVar("pernix_incognito_root", default=None)


class IncognitoWriteRefused(RuntimeError):
    """A long-term write was attempted from inside an incognito session."""

    def __init__(self, what: str = ""):
        super().__init__(f"{REFUSAL} ({what})" if what else REFUSAL)


# ---------------------------------------------------------------------------
# Running-turn scope
# ---------------------------------------------------------------------------


def active_root() -> str | None:
    """The incognito root of the work now running, or None."""
    return _ACTIVE.get()


def is_active() -> bool:
    return _ACTIVE.get() is not None


def set_turn(root_id: str | None) -> None:
    """Mark the running turn. Called once per agent turn, always, so a worker
    turn started from inside another session's turn does not keep that
    session's value."""
    _ACTIVE.set(root_id or None)


@contextlib.contextmanager
def scope(root_id: str | None):
    """Run a block as work done for this incognito root (None = ordinary)."""
    token = _ACTIVE.set(root_id or None)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def push(root_id: str | None):
    """Set the scope and return the token for `pop` (tool dispatch)."""
    return _ACTIVE.set(root_id or None)


def pop(token) -> None:
    _ACTIVE.reset(token)


def refuse_if_active(what: str = "") -> None:
    """Raise when called from inside an incognito session. For sinks."""
    if _ACTIVE.get() is not None:
        raise IncognitoWriteRefused(what)


# ---------------------------------------------------------------------------
# The mark
# ---------------------------------------------------------------------------

# Ids of incognito sessions this process has seen, for the log filter: a log
# line that names one of them is dropped. Never shrinks: the line that
# reports a delete is written after the session is gone.
_KNOWN_IDS: set[str] = set()


def remember_id(session_id: str | None) -> None:
    if session_id:
        _KNOWN_IDS.add(session_id)


def known_ids() -> frozenset[str]:
    return frozenset(_KNOWN_IDS)


def root_of(session_id: str | None) -> str | None:
    """The incognito root a session belongs to, or None.

    The loaded session answers first (no query on the hot path); the row
    answers for a session that is not loaded. A failed lookup answers None
    only when the row is absent: a database error is raised, because "could
    not tell" must not read as "ordinary session".
    """
    if not session_id:
        return None
    try:
        from sessions.manager import get_manager

        session = get_manager().get(session_id)
    except Exception:
        session = None
    if session is not None:
        return getattr(session, "incognito_root", None) or None
    from db import models as db

    return db.incognito_root_of(session_id)


def is_incognito(session_id: str | None) -> bool:
    return root_of(session_id) is not None


def may_read(target_session_id: str | None) -> bool:
    """May the work now running read this session's transcript?

    An ordinary session: yes. An incognito session: only from inside that
    same incognito session (itself or a worker under it). For agent tools
    that read a session by id or by message id; the user's own pages do not
    go through here.
    """
    target = root_of(target_session_id)
    return target is None or target == _ACTIVE.get()


# ---------------------------------------------------------------------------
# The folder
# ---------------------------------------------------------------------------


def root_dir(root_id: str) -> Path:
    if not root_id or "/" in root_id or root_id.startswith("."):
        raise ValueError(f"bad incognito root id: {root_id!r}")
    return (Path(INCOGNITO_ROOT) / root_id).resolve()


def workspace_dir(root_id: str) -> Path:
    """The session's only file root: the agent's workspace."""
    return root_dir(root_id) / "ws"


def spill_dir(root_id: str) -> Path:
    """Full tool outputs that were cut short in the transcript."""
    return root_dir(root_id) / "spill"


def kernels_dir(root_id: str) -> Path:
    """Kernel state of the session and of each worker under it."""
    return root_dir(root_id) / "kernels"


def session_workspace(session_id: str | None) -> Path | None:
    """The folder an incognito session's files go in, or None for an
    ordinary session. For code that runs outside a tool call and would
    otherwise reach for the shared workspace."""
    root = root_of(session_id)
    return workspace_dir(root) if root else None


@contextlib.contextmanager
def file_scope(session_id: str | None):
    """Run a block with the session's file root and mark in force.

    For code that handles a session's files outside a tool call (chat
    attachments, context building). For an ordinary session it changes
    nothing.
    """
    root = root_of(session_id)
    if not root:
        yield
        return
    from core.tools import paths

    ws_token = paths.WORKSPACE_OVERRIDE.set(str(ensure_dirs(root)))
    home_token = paths.WORKSPACE_HOME.set(None)
    inc_token = _ACTIVE.set(root)
    try:
        yield
    finally:
        _ACTIVE.reset(inc_token)
        paths.WORKSPACE_HOME.reset(home_token)
        paths.WORKSPACE_OVERRIDE.reset(ws_token)


def ensure_dirs(root_id: str) -> Path:
    """Create the folder tree, owner-only. Returns the workspace dir."""
    base = root_dir(root_id)
    for d in (base, workspace_dir(root_id), spill_dir(root_id), kernels_dir(root_id)):
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError as e:
            logger.debug("chmod %s failed: %s", d, e)
    try:
        os.chmod(Path(INCOGNITO_ROOT), 0o700)
    except OSError:
        pass
    return workspace_dir(root_id)


def remove_dirs(root_id: str) -> bool:
    """Remove the folder tree. True when nothing is left."""
    base = root_dir(root_id)
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    return not base.exists()


def purge(root_id: str) -> dict:
    """Remove an incognito session for good: its folder, and every row that
    names it or a session under it.

    The caller has already stopped the turn and the live programs. Order
    matters for a crash: the mark first, then the files, then the rows. A
    restart finds the mark (or a folder with no row) and finishes the job.
    """
    from db import models as db

    db.mark_purging(root_id)
    family = db.incognito_family(root_id) or [root_id]
    try:
        from core.tools.builtin.jobs_tool import kill_for_sessions

        kill_for_sessions(family)
    except Exception as e:
        logger.warning("incognito purge: job stop failed: %s", type(e).__name__)
    try:
        from core import egress

        egress.forget(root_id)
    except Exception as e:
        logger.debug("incognito purge: egress forget failed: %s", type(e).__name__)
    gone = remove_dirs(root_id)
    removed = db.purge_session_rows(family)
    db.checkpoint_sessions_db()
    if not gone:
        logger.error("incognito purge: the folder could not be removed; it is retried at the next start")
    # Counts only. No id, no title.
    logger.info("Incognito session removed (%d session row(s), folder gone=%s)", removed.get("sessions", 0), gone)
    return {"rows": removed, "folder_removed": gone}


def sweep_at_startup() -> dict:
    """Finish what a crash interrupted.

    * A root marked as being removed: remove it.
    * A folder with no session row: the rows went and the folder did not.
    * A root with no folder: nothing to do; the folder is made on first use.
    """
    from db import models as db

    for root_id in db.list_incognito_roots():
        for sid in db.incognito_family(root_id):
            remember_id(sid)
    finished = 0
    for root_id in db.list_purging_roots():
        try:
            purge(root_id)
            finished += 1
        except Exception as e:
            logger.error("incognito startup sweep: purge failed: %s", type(e).__name__)
    orphans = 0
    base = Path(INCOGNITO_ROOT)
    if base.is_dir():
        live = set(db.list_incognito_roots())
        for child in base.iterdir():
            if child.is_dir() and child.name not in live:
                shutil.rmtree(child, ignore_errors=True)
                orphans += 1
    if finished or orphans:
        logger.info(
            "Incognito startup sweep: %d interrupted delete(s) finished, %d leftover folder(s) removed",
            finished,
            orphans,
        )
    return {"finished": finished, "orphans": orphans}


def is_inside_any_root(path: Path) -> bool:
    """True when the path is under the incognito tree at all."""
    try:
        path.resolve().relative_to(Path(INCOGNITO_ROOT).resolve())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Tool policy
# ---------------------------------------------------------------------------
#
# One table, not a field on each tool, so the whole policy reads in one place.
#   allow  — runs as usual
#   deny   — a write to long-term memory; refused. Memory is read-only here,
#            which is the one promise the session cannot keep any other way.
#   warn   — leaves something behind that outlives the session (a scheduled
#            job, an installed package, a server setting). The user asked for
#            it, so it runs, and the session shows a notice that says what
#            will stay after the chat is deleted.
#   egress — sends data off this machine; runs, and the session shows a notice
#   shell  — runs arbitrary programs; runs, and a pattern check raises a notice
#            when the command looks like network use or a write outside the
#            session folder
# A built-in tool that is not in the table is DENIED. tests/ fails when a
# registered tool is missing here, so a new tool cannot ship unclassified.
# Tools from a remote tool server are `egress` unless listed.

TOOL_POLICY: dict[str, str] = {
    # files and search, inside the session folder
    "file_read": "allow",
    "file_write": "allow",
    "file_edit": "allow",
    "multiedit": "allow",
    "glob": "allow",
    "grep": "allow",
    "view_image": "allow",
    # programs
    "bash": "shell",
    "terminal": "shell",
    "repl": "shell",
    "job_start": "shell",
    "job_status": "allow",
    "job_tail": "allow",
    "job_kill": "allow",
    "rlm_process": "allow",
    # discovery
    "discover_tools": "allow",
    "discover_skills": "allow",
    "load_skill": "allow",
    "read_skill_resource": "allow",
    "lookup": "allow",
    "use_tool": "allow",
    # dialog
    "ask_user": "allow",
    "approve_dangerous_tool": "allow",
    # Its row is keyed by the session and removed with it; it is never
    # pushed off the box for an incognito session.
    "notify_user": "allow",
    # memory: read yes, write no
    "recall": "allow",
    "deep_recall": "allow",
    "search_sessions": "allow",
    "session_read": "allow",
    "remember": "deny",
    "ingest": "deny",
    "update_memory": "deny",
    "forget": "deny",
    # sessions
    "agent_state": "allow",
    "list_recent_sessions": "allow",
    "read_session_summary": "allow",
    # models
    "list_available_models": "allow",
    "switch_model": "allow",
    "call_model": "egress",
    # workers: they inherit the mark and the folder
    "spawn_worker": "allow",
    "await_workers": "allow",
    "check_workers": "allow",
    "cancel_worker": "allow",
    "get_worker_result": "allow",
    "get_worker_transcript": "allow",
    "message_worker": "allow",
    "resume_worker": "allow",
    "set_worker_state": "allow",
    "notify_parent": "allow",
    # goals: rows keyed by the session, removed with it
    "goal_create": "allow",
    "goal_status": "allow",
    "goal_update": "allow",
    "goal_complete": "allow",
    # scheduled jobs outlive the session, and carry their prompt text
    "list_scheduled_jobs": "allow",
    "schedule_job": "warn",
    "update_scheduled_job": "warn",
    "remove_scheduled_job": "warn",
    "set_job_state": "warn",
    "test_job": "warn",
    # checks that run after every later turn of any session
    "list_gates": "allow",
    "add_gate": "warn",
    "remove_gate": "warn",
    "canary_status": "allow",
    # server-wide configuration
    "mcp_list_servers": "allow",
    "mcp_add_server": "warn",
    "mcp_remove_server": "warn",
    "mcp_reload_server": "warn",
    # installs into the environment every session shares
    "install_package": "warn",
    # the network
    "search_web": "egress",
    "http_get": "egress",
    "browse_web": "egress",
    "browser": "egress",
}

POLICIES = ("allow", "deny", "warn", "egress", "shell")


def tool_policy(name: str, source: str = "builtin") -> str:
    """How a tool behaves in an incognito session."""
    policy = TOOL_POLICY.get(name)
    if policy:
        return policy
    return "egress" if source == "mcp" else "deny"


def denied_tool_names() -> list[str]:
    return sorted(n for n, p in TOOL_POLICY.items() if p == "deny")


# What a `warn` tool leaves behind, in words for the notice.
KEPT_AFTER_DELETE: dict[str, str] = {
    "schedule_job": "a scheduled job, with its prompt text",
    "update_scheduled_job": "a change to a scheduled job",
    "remove_scheduled_job": "the removal of a scheduled job",
    "set_job_state": "a change to a scheduled job",
    "test_job": "a test run of a scheduled job",
    "add_gate": "a check that runs after later turns",
    "remove_gate": "the removal of a check",
    "mcp_add_server": "a tool server in the server settings",
    "mcp_remove_server": "a change to the server settings",
    "mcp_reload_server": "a change to the server settings",
    "install_package": "a package in the environment every session shares",
}
