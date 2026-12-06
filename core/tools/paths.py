"""Shared path-safety utilities for all file tools."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from pathlib import Path

from config import settings

logger = logging.getLogger("pernix.tools.paths")

# Per-call workspace override, set by ToolRegistry.execute_sync from the
# session's workspace_override before invoking a tool function and reset
# after. A ContextVar (not a global) so concurrent tool calls from different
# sessions on different threads never see each other's override — execute_sync
# runs in the same thread as the tool function regardless of which executor
# dispatched it, so set/reset around the call is always visible to the tool
# and only the tool.
WORKSPACE_OVERRIDE: ContextVar[str | None] = ContextVar("workspace_override", default=None)

# Per-call space workspace home (v33), plumbed the same way. A SOFT default,
# not a sandbox: it becomes the first root (so bare relative paths resolve
# into the space folder) and bash's cwd/HOME, while the global workspace,
# /tmp and the other roots all remain — cross-visibility between spaces and
# ordinary sessions is a feature. WORKSPACE_OVERRIDE (a real sandbox) always
# wins: when an override is active the home is ignored entirely.
WORKSPACE_HOME: ContextVar[str | None] = ContextVar("workspace_home", default=None)

# Files whose names are reserved for agent instructions / secrets.
# Only protected when located *directly* at the root of an allowed tree,
# not deep in the hierarchy where a user might legitimately keep a skill
# file or sample data with the same name.
PROTECTED_FILES = frozenset(
    {
        "sessions.md",
        "instructions.md",
        "soul.md",
        "rules.md",
        "safety.md",
        ".env",
        "settings.json",
    }
)

# `.venv` is here for the same reason `.git` is: data/workspace/.venv sits
# inside the only write root, and its site-packages is what bash, the REPL and
# skill scripts import from. Without this entry, file_write — a "safe" tool —
# could plant a module there that later runs with no dangerous-tool gate.
# bash still manages the venv (pip, python -m venv); only the path-tool
# surface is closed.
PROTECTED_DIRS = frozenset({".git", "__pycache__", ".venv"})


def workspace() -> Path:
    """The active workspace root for the current tool call.

    Honors the session's workspace_override when one is set (canary runs,
    isolated tasks); otherwise the shared global workspace. Callers must
    always call this fresh rather than caching the result — the override is
    per-call state.
    """
    override = WORKSPACE_OVERRIDE.get()
    if override:
        return Path(override).resolve()
    return Path(settings.workspace_dir).resolve()


def workspace_home() -> Path:
    """THE default working root for the current tool call: the space home when
    one is active (and no sandbox override is), else workspace().

    This is the one relative-path contract, and every tool shares it — bash's
    cwd and HOME, the file tools' first resolution root, grep/glob's default
    search root, a detached job's cwd, a gate's cwd. Six tools used to resolve
    three different roots from one relative name, and because gates ran in the
    global tree while a space session edited and tested in its own, a gate
    could report PASS on work the foreground had correctly failed (2026-09-08).

    Never a containment boundary — that stays workspace(), separate on purpose
    so this default cannot harden into a cross-space access restriction.
    """
    home = WORKSPACE_HOME.get()
    if home and WORKSPACE_OVERRIDE.get() is None:
        return Path(home).resolve()
    return workspace()


WORKSPACE_TMP_DIRNAME = "tmp"

# Longest scratch path that is still exported as TMPDIR. Programs the agent
# runs put unix sockets under TMPDIR (Python's multiprocessing forkserver and
# managers use <TMPDIR>/pymp-XXXXXXXX/listener-XXXXXXXX, 33 more bytes), and a
# socket path past ~100 bytes fails bind(). A deeper workspace keeps the
# inherited TMPDIR instead of breaking those programs.
_TMPDIR_MAX_LEN = 60


def workspace_tmp(root: Path | None = None) -> Path:
    """The agent's scratch folder, `<workspace>/tmp`, created on demand.

    Inside the workspace on purpose: the workspace stays the harness's single
    root, `rm -rf tmp/<dir>` passes the bash rm exemption, and the snooze
    sweep ages old entries out. `root` defaults to workspace(), so a sandbox
    override gets its own scratch folder; callers that run outside the
    per-call ContextVar window pass the containment root explicitly.
    """
    base = workspace() if root is None else Path(root).resolve()
    tmp = base / WORKSPACE_TMP_DIRNAME
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.debug("workspace tmp %s unavailable: %s", tmp, e)
    return tmp


def scratch_tmpdir(root: Path | None = None) -> str | None:
    """workspace_tmp() as a TMPDIR value for an agent-run child, or None when
    it is not a usable directory or too deep for socket paths (see above)."""
    tmp = workspace_tmp(root)
    if tmp.is_symlink() or not tmp.is_dir() or len(str(tmp).encode()) > _TMPDIR_MAX_LEN:
        return None
    return str(tmp)


def roots_for_context(workspace_override: str | None, workspace_home_dir: str | None) -> tuple[Path, Path]:
    """(containment root, default cwd) for a caller that runs OUTSIDE the
    per-call ContextVar window, computed from values handed to it explicitly.

    The detached job runner and the turn-end gate sweep both owe the agent the
    same contract but cannot read it from ambient thread state: a job outlives
    the thread that started it, and gates run from a post-hook long after
    execute_sync reset the ContextVars. The rule is the one above — an override
    is a sandbox and wins outright, otherwise the space home is the cwd and the
    global workspace stays the containment root.
    """
    if workspace_override:
        root = Path(workspace_override).resolve()
        return root, root
    root = Path(settings.workspace_dir).resolve()
    home = Path(workspace_home_dir).resolve() if workspace_home_dir else root
    return root, home


# Harness-data subtrees that live under DATA_DIR, never under the workspace.
# `workspace` and `skills` are deliberately absent: the first is the tools'
# own root and the second is already an allowed read root, so a path leading
# with either is not a root-naming mistake.
HARNESS_DATA_DIRS = frozenset(
    {
        "adaptive",
        "memories",
        "canaries",
        "kernels",
        "sessions",
        "logs",
        "agent",
        "cache",
        "workflows",
    }
)


def data_root() -> Path:
    """Absolute path of the harness data tree (data/), which holds every
    subtree the workspace-rooted file tools cannot reach."""
    from config import DATA_DIR

    return Path(DATA_DIR).resolve()


def root_mismatch_hint(path: str) -> str:
    """Suffix explaining a workspace-root failure caused by a harness-data path.

    glob/grep/file_read/file_write resolve relative paths under the workspace
    root, so `data/memories` silently becomes <workspace>/data/memories and fails
    with an error that reads as "wrong path" when the real fault is "wrong
    root". Otherwise, when a file of the same name exists elsewhere in the
    session's roots, names it (moved_file_hint). Returns "" for anything else
    — an ordinary workspace typo must keep its clean error.
    """
    if not path:
        return ""
    try:
        ws = workspace()
        data = data_root()
    except Exception:
        return ""

    raw = path.strip()
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return ""

    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            target = candidate.resolve()
        except OSError:
            return ""
        # An absolute path inside the workspace is not a root mistake.
        if not target.is_relative_to(data) or target.is_relative_to(ws):
            return moved_file_hint(raw)
    else:
        # The tools resolve relative paths under the contract roots; if that
        # resolution would have worked, the root was never the problem.
        if any((root / raw).exists() for root in relative_path_roots()):
            return ""
        parts = Path(raw).parts
        first = parts[0] if parts else ""
        if first in ("data", data.name):
            rest = Path(*parts[1:]) if len(parts) > 1 else None
            # data/workspace/... is the workspace itself under its full name.
            if rest is not None and (data / rest).is_relative_to(ws):
                return ""
        elif first in HARNESS_DATA_DIRS and (data / first).exists():
            pass
        else:
            return moved_file_hint(raw)

    return (
        f" — resolved against workspace root ({ws}). Harness data (memory files, canary "
        f"state, session kernels) lives outside the workspace at {data}; use bash with an "
        f"absolute path (e.g. ls {data}/memories/) or purpose-built tools "
        f"(recall, search_sessions)."
    )


_MOVED_WALK_CAP = 20000  # files visited looking for a missing file by name
_MOVED_WALK_S = 0.5
_MOVED_MAX_HITS = 3


def moved_file_hint(path: str) -> str:
    """Suffix naming where a missing file's basename exists now, or "".

    The workspace maintenance job moves files into folders, and a later
    file_read by the old path failed with a bare "File not found". Searches
    only the session's own roots (an incognito session: its folder alone),
    skipping dot-directories and build/dependency trees, within a file and a
    time budget. Up to three hits, newest first."""
    import os
    import time

    name = Path(path).name
    if not name or name in (".", ".."):
        return ""
    try:
        inc = _incognito_root()
        if inc:
            from core import incognito

            roots = [incognito.workspace_dir(inc).resolve()]
        else:
            roots = list(relative_path_roots())
    except Exception:
        return ""
    from core.worker_checks import prune_dirs

    try:
        requested = Path(path).resolve() if Path(path).is_absolute() else None
    except OSError:
        requested = None
    walked: list[Path] = []
    hits: list[tuple[float, str]] = []
    seen = 0
    deadline = time.monotonic() + _MOVED_WALK_S
    for root in roots:
        if any(root.is_relative_to(w) for w in walked) or not root.is_dir():
            continue
        walked.append(root)
        try:
            for dirpath, dirs, files in os.walk(root):
                prune_dirs(dirs)
                if name in files:
                    hit = Path(dirpath) / name
                    if hit != requested:
                        try:
                            hits.append((hit.stat().st_mtime, str(hit.relative_to(root))))
                        except (OSError, ValueError):
                            pass
                seen += len(files)
                if seen > _MOVED_WALK_CAP or time.monotonic() > deadline:
                    break
        except OSError:
            continue
        if seen > _MOVED_WALK_CAP or time.monotonic() > deadline:
            break
    if not hits:
        return ""
    hits.sort(key=lambda h: h[0], reverse=True)
    named = ", ".join(rel for _, rel in hits[:_MOVED_MAX_HITS])
    return f" A file with this name exists at: {named} (it may have been moved)."


def _incognito_root() -> str | None:
    """The incognito root of the running tool call, or None."""
    from core import incognito

    return incognito.active_root()


def kernel_state_root() -> Path | None:
    """Root of the session kernels' state trees (data/kernels), or None when
    the kernel is off. Read-only by intent: bound tool results are spilled to
    data/kernels/<sid>/payloads/, and the stub the model is shown advertises
    that exact path — without it as a read root, every binding pointer is
    dead on arrival. Never a write root."""
    if not getattr(settings, "session_kernel_enabled", False):
        return None
    # An incognito session keeps kernel state in its own folder, and reads
    # only that: the shared tree holds other sessions' payloads, and its own
    # must not sit where they can read it.
    _root = _incognito_root()
    if _root:
        from core import incognito

        return incognito.kernels_dir(_root)
    try:
        from core.kernel import KERNEL_STATE_ROOT  # module attr: tests repoint it

        return Path(KERNEL_STATE_ROOT).resolve()
    except Exception:
        return None


def tool_output_root() -> Path:
    """Root of the truncation spill tree (data/.tool_output).

    Read-only by intent, and for the same reason kernel_state_root() exists:
    truncate_output() writes the full output there and tells the model to
    `file_read(path="data/.tool_output/<tool>_<ts>.txt", ...)`. Without it as a
    read root, that pointer falls through to the workspace-relative branch and
    resolves to a path that never exists — every drill-in from bash, grep and
    rlm_process dies with "File not found". Never a write root.
    """
    from core.tools.truncation import output_dir

    return output_dir().resolve()


def allowed_read_roots() -> list[Path]:
    """Directories that file_read may access (workspace + skills + the
    truncation spill tree, plus the kernel payload spill tree when the
    session kernel is on).

    Order matters: workspace first, so a bare relative name still resolves
    against the workspace rather than being captured by a later root.
    """
    roots = _base_roots()
    skills = Path(settings.skills_dir).resolve()
    if skills not in roots:
        roots.append(skills)
    try:
        tool_output = tool_output_root()
        if tool_output not in roots:
            roots.append(tool_output)
    except Exception:
        pass
    kernels = kernel_state_root()
    if kernels is not None and kernels not in roots:
        roots.append(kernels)
    return roots


def allowed_write_roots() -> list[Path]:
    """Directories that file_write/file_edit may access.

    /tmp is included deliberately in DEFAULT mode: bash has always been able
    to write there freely, so refusing it in the file tools bought no
    containment — only mid-task "Path not within allowed directories"
    surprises (field case: bp35 solver scratch files). Approved by Calvin
    2026-08-25. Under a session workspace_override (canary runs, isolated
    tasks) the override stays the ONLY root: isolation is the whole point
    there, and pytest/canary sandboxes themselves live under /tmp.
    """
    return _base_roots()


def _base_roots() -> list[Path]:
    """Workspace-ish roots shared by read and write: the space home first
    (when active — so bare relative paths resolve there), then the global
    workspace, then /tmp except under a sandbox override."""
    roots: list[Path] = []
    home = WORKSPACE_HOME.get()
    if home and WORKSPACE_OVERRIDE.get() is None:
        roots.append(Path(home).resolve())
    ws = workspace()
    if ws not in roots:
        roots.append(ws)
    if WORKSPACE_OVERRIDE.get() is None:
        roots.append(Path("/tmp").resolve())
    return roots


def _relative_resolution_roots(roots: list[Path]) -> list[Path]:
    """The roots a BARE relative name may land in: the space home (when one
    is active) and the global workspace, in that order.

    Every other root — /tmp, skills, the spill trees, kernel state — is a
    read/write target by absolute path only. They must not compete for a
    relative name, or an unrelated file that happens to share the name
    captures the write.
    """
    allowed: list[Path] = []
    home = WORKSPACE_HOME.get()
    if home and WORKSPACE_OVERRIDE.get() is None:
        resolved_home = Path(home).resolve()
        if resolved_home in roots:
            allowed.append(resolved_home)
    ws = workspace()
    if ws in roots and ws not in allowed:
        allowed.append(ws)
    return allowed or roots


def relative_path_roots() -> list[Path]:
    """The roots a relative path may land in, in contract order: the space home
    (when active), then the global workspace.

    Public because the search tools resolve their `path` argument through the
    same rule the file tools use — `impl` has to name one directory to grep and
    to file_read alike. Deliberately not allowed_read_roots(): /tmp, skills and
    the spill trees stay absolute-path-only, so sharing a resolver never hands
    one tool the union of every tool's roots.
    """
    return _relative_resolution_roots(_base_roots())


def resolve_workspace_path(path: str) -> Path:
    """Resolve a search tool's path argument under the shared contract.

    The same doubled-prefix guard, prefer-existing scan and global fallback the
    file tools get, contained to relative_path_roots(). Raises ValueError when
    the path escapes them or names a protected location.
    """
    return _resolve_within(path, relative_path_roots(), create_roots=False)


def owning_root(target: Path) -> Path:
    """Which contract root a resolved path came from — the effective root a
    tool displays so the agent can see which project it just hit."""
    roots = relative_path_roots()
    for root in roots:
        if target.is_relative_to(root):
            return root
    return roots[0] if roots else workspace()


def check_protected(resolved: Path, roots: list[Path]) -> None:
    """Raise ValueError if path targets a protected location.

    A file is protected when:
      - Its name (case-insensitive) is in PROTECTED_FILES **and** it sits
        directly in one of the allowed roots (not in a subdirectory).
      - Any path component (case-insensitive) is in PROTECTED_DIRS.
    """
    if resolved.name.lower() in PROTECTED_FILES:
        for root in roots:
            if resolved.parent == root:
                raise ValueError(f"Protected file: {resolved.name}")
    for part in resolved.parts:
        if part.lower() in PROTECTED_DIRS:
            raise ValueError(f"Protected directory in path: {part}")


def _resolve_within(path: str, roots: list[Path], create_roots: bool = False) -> Path:
    """Resolve path within the given roots, preventing traversal.

    When create_roots is True, missing root directories are created. This
    only happens on the write path — reads never touch the filesystem for
    root creation.
    """
    if create_roots:
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)

    resolved = Path(path).resolve()

    for root in roots:
        if resolved.is_relative_to(root):
            check_protected(resolved, roots)
            return resolved

    # Relative path: join against roots in order. When a space workspace-home
    # is active it sits at roots[0], and we prefer a candidate that already
    # EXISTS — a bare name like "SYSTEM-MAP.md" must still find the global
    # workspace copy instead of resolving to a phantom path in the home.
    # Applies to writes too, deliberately: edits land on the file where it
    # lives; only genuinely new files default into the home. Without a home
    # the historical rule stands unchanged: first root wins outright.
    # The doubled-prefix check runs BEFORE any root scan, deliberately. Once
    # the mistake has been made even once, the nested tree EXISTS, so both
    # "this candidate exists" and "this candidate's parent exists" point at
    # the orphan and every later write compounds it. The prefix is the
    # stronger signal precisely because the wrong directory may be real.
    redirected = _redirect_doubled_home_path(path, roots)
    if redirected is not None:
        check_protected(redirected, roots)
        return redirected

    prefer_existing = WORKSPACE_HOME.get() is not None and WORKSPACE_OVERRIDE.get() is None
    # ...but only across the two workspace-ish roots. Scanning EVERY root for
    # an existing file let a bare name be captured by a later root that has
    # nothing to do with the session's workspace: with a space home active,
    # `file_write("notes.md")` silently overwrote /tmp/notes.md whenever one
    # happened to exist (bash leaves scratch files there), and file_read
    # would then read it back. Those roots stay reachable by absolute path,
    # which is the loop above.
    scan_roots = _relative_resolution_roots(roots) if prefer_existing else roots
    first_valid: Path | None = None
    parent_exists: Path | None = None
    for root in scan_roots:
        candidate = (root / path).resolve()
        if candidate.is_relative_to(root):
            if not prefer_existing or candidate.exists():
                check_protected(candidate, roots)
                return candidate
            # A file that does not exist yet still belongs next to its
            # siblings: prefer the root where the containing directory is
            # already there. Without this, a NEW file always fell to the
            # space home even when the directory it named lived at the
            # workspace root — which is how the Agent Mesh build wrote
            # `spaces/agent-mesh/impl/Makefile` into
            # <home>/spaces/agent-mesh/impl/ instead of the impl/ directory
            # holding the rest of the package (2026-09-08).
            if parent_exists is None and candidate.parent.is_dir():
                parent_exists = candidate
            if first_valid is None:
                first_valid = candidate
    if parent_exists is not None:
        check_protected(parent_exists, roots)
        return parent_exists
    if first_valid is not None:
        check_protected(first_valid, roots)
        return first_valid

    raise ValueError(f"Path not within allowed directories: {path}")


def _redirect_doubled_home_path(path: str, roots: list[Path]) -> Path | None:
    """Catch a relative path that repeats the space home's own prefix.

    A session in a space has its file-tool root at the space home, e.g.
    <workspace>/spaces/agent-mesh. Writing the workspace-relative path
    `spaces/agent-mesh/impl/x.py` from there produces
    <workspace>/spaces/agent-mesh/spaces/agent-mesh/impl/x.py — a phantom tree
    that looks right in every listing until you notice the doubling. The agent
    that hit this then spent rounds trying to delete the orphan.

    Nobody means to nest a space inside itself, so when the relative path
    starts with the home's own workspace-relative prefix, resolve it against
    the workspace root instead and say so in the log.
    """
    home = WORKSPACE_HOME.get()
    if not home or WORKSPACE_OVERRIDE.get() is not None:
        return None
    try:
        ws = workspace()
        resolved_home = Path(home).resolve()
        prefix = resolved_home.relative_to(ws)
    except (ValueError, OSError):
        return None  # home is not under the workspace — no doubling to detect
    if prefix == Path("."):
        return None
    rel = Path(path)
    if not rel.parts[: len(prefix.parts)] == prefix.parts:
        return None
    candidate = (ws / rel).resolve()
    if not candidate.is_relative_to(ws):
        return None
    logger.info(
        "Path %r repeats this session's space prefix %r — resolving against the "
        "workspace root (%s) rather than nesting the space inside itself",
        path,
        str(prefix),
        candidate,
    )
    return candidate


def safe_read_path(path: str) -> Path:
    """Resolve path for reading (workspace + skills). Does not create dirs."""
    return _resolve_within(path, allowed_read_roots(), create_roots=False)


def safe_write_path(path: str) -> Path:
    """Resolve path for writing (workspace only). Ensures workspace exists."""
    return _resolve_within(path, allowed_write_roots(), create_roots=True)


def _share_packages_with(venv_dir: Path) -> None:
    """Let an incognito session's own venv import what the shared one has.

    The session gets a venv in its folder, so a `pip install` it runs is
    removed with the session. An empty venv would lose every package the
    user already installed; a .pth file adds the shared site-packages to the
    end of the path, read-only in effect.
    """
    if _incognito_root() is None:
        return
    try:
        shared = sorted((Path(settings.workspace_dir).resolve() / ".venv" / "lib").glob("python*/site-packages"))
        own = sorted((venv_dir / "lib").glob("python*/site-packages"))
        if shared and own:
            (own[0] / "_shared_workspace.pth").write_text(str(shared[0]) + "\n", encoding="utf-8")
    except OSError as e:
        logger.debug("shared packages link failed for %s: %s", venv_dir, e)


def _create_venv(venv_dir: Path) -> None:
    """Create the workspace venv. One function so tests can swap in a copy
    of a venv built once per run (`python -m venv` costs ~1.7 s each)."""
    import subprocess
    import sys

    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], capture_output=True, timeout=60)


def build_shell_env(workspace_root: Path | None = None, run_dir: Path | None = None) -> dict[str, str]:
    """Environment for a shell the agent launches — the bash tool and the
    background-job runner alike.

    One builder for both because they had drifted: job_start used a bare
    os.environ.copy(), so `python3 script.py` inside a job could not import
    packages the bash tool had just installed into the workspace venv (field
    case, session 3dc5a307d751: sympy imported fine in bash, ImportError in
    the job). Applies the configured shell_env_mode filter, then always pins
    the sandbox PATH/HOME/VIRTUAL_ENV.
    """
    import os

    ws = workspace() if workspace_root is None else workspace_root
    home = workspace_home() if run_dir is None else run_dir

    # Ensure workspace venv exists for Python/pip isolation
    venv_dir = ws / ".venv"
    if not (venv_dir / "bin" / "python").exists():
        _create_venv(venv_dir)
        _share_packages_with(venv_dir)

    # Build environment based on configured mode
    if settings.shell_env_mode == "passthrough":
        env = dict(os.environ)
    elif settings.shell_env_mode == "denylist":
        denied = set(settings.shell_env_denylist)
        env = {k: v for k, v in os.environ.items() if k not in denied}
    else:  # allowlist
        allowed = set(settings.shell_env_allowlist)
        env = {k: v for k, v in os.environ.items() if k in allowed}
    # Always override PATH and HOME for sandbox
    # Prepend workspace venv bin so pip/python resolve to venv, not system
    # The shared workspace .local/bin holds tools the agent installed itself
    # (deno, yt-dlp shims). HOME follows a space's folder, so `~/.local/bin`
    # does not reach it from a space session: 2026-11-07 a Publisher-space
    # session could not find tools a plain session had just installed.
    env["PATH"] = f"{venv_dir / 'bin'}:{ws / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin"
    env["HOME"] = str(home)
    env["VIRTUAL_ENV"] = str(venv_dir)
    # Python block-buffers stdout when it isn't a tty, so a long-running
    # script's progress prints sit in an unflushed buffer — and the
    # [partial output before timeout] block comes back empty exactly when
    # it matters most (field case c93232a0521b: a 30-minute search printed
    # progress the whole way and the timeout returned none of it).
    env["PYTHONUNBUFFERED"] = "1"
    # Scratch goes to <workspace>/tmp, not /tmp: mktemp, tempfile and most
    # tools honour TMPDIR, and the workspace copy is swept by age. Always the
    # containment root's folder (never the space home), so every session
    # shares one scratch tree. The server's own TMPDIR is untouched.
    scratch = scratch_tmpdir(ws)
    if scratch:
        env["TMPDIR"] = scratch
    return env
