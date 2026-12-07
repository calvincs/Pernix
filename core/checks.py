"""Pernix — deterministic shell checks and their result type.

A check is a shell command whose exit code is the verdict. Canary runs
register theirs as scope='canary' rows and score the final workspace with
run_checks; worker checks (core/worker_checks.py) report through the same
CheckResult so turn close and the retry path read one shape. A passing check
verifies only what that check runs.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from config import settings

logger = logging.getLogger("pernix.checks")

GATE_TIMEOUT_S = 120
GATE_OUTPUT_TAIL = 4096


@dataclass
class CheckResult:
    name: str
    command: str
    passed: bool
    exit_code: int | None = None
    output_tail: str = ""
    error: str = ""  # runner-level problem (timeout, spawn failure)
    fingerprint: str = ""
    scope: str = "session"
    # The gate never actually ran: its command or working directory does not
    # resolve on this host. That is a broken gate, not failing work, and it
    # must not be graded as if the agent's turn had failed a check.
    broken: bool = False
    # Where it ran. Reported because a check that verifies the wrong copy of
    # a project is the one failure mode nothing downstream can detect.
    cwd: str = ""

    @property
    def state(self) -> str:
        """passed | failed | unavailable — three states, never two.

        `unavailable` is a gate that never ran. It is not a failure of the
        work and it is not evidence the check would have passed: whatever it
        was supposed to verify stays unverified.
        """
        if self.passed:
            return "passed"
        return "unavailable" if self.broken else "failed"

    def to_payload(self) -> dict:
        return {
            "kind": "gate",
            "name": self.name,
            "command": self.command,
            "passed": self.passed,
            "state": self.state,
            "exit_code": self.exit_code,
            "output_tail": self.output_tail[-1500:],
            "error": self.error,
            "broken": self.broken,
            "cwd": self.cwd,
        }


# Launch diagnostics: the shell reporting that it never got as far as running
# the command. Each is anchored to the launcher's own wording, because every
# one of these phrases as a bare substring also appears in ordinary
# application output — "404 Not Found", "config key not found", "expected
# output file not found", a FileNotFoundError traceback.
#
# `sh: 1: foo: not found` / `bash: line 1: foo: command not found`
_NOT_FOUND_RE = re.compile(r"(?:^|:\s)(?P<word>[^\s:]+):\s*(?:command not found|not found)\.?$", re.I)
# `sh: 1: ./x.sh: Permission denied` / `... : Is a directory`
_NOT_EXECUTABLE_RE = re.compile(
    r"(?:^|:\s)(?P<word>[^\s:]+):\s*(?:permission denied|is a directory|cannot execute)", re.I
)
# `/bin/sh: 1: cd: can't cd to /x` / `/bin/bash: line 1: cd: /x: No such file or directory`
_CD_ERROR_RE = re.compile(
    r"(?:^|[:\s])(?:cd|chdir):\s.*?(?:can'?t cd to|cannot cd to|no such file or directory|not a directory|permission denied)",
    re.I,
)
_SEGMENT_SPLIT_RE = re.compile(r"\|\||&&|;|\||\n")


def _command_words(command: str) -> set[str]:
    """The words this gate actually asks the shell to launch.

    First token of each `&&` / `||` / `;` / pipe segment, plus its basename, so
    a diagnostic can be checked against the command it claims to name.
    """
    words: set[str] = set()
    for segment in _SEGMENT_SPLIT_RE.split(command or ""):
        for token in segment.split():
            if "=" in token and not token.startswith(("-", "/", ".")):
                continue  # leading VAR=value assignment
            words.add(token)
            words.add(os.path.basename(token))
            break
    return {w for w in words if w}


def _names_the_command(match: re.Match[str] | None, words: set[str]) -> bool:
    """Whether a launch diagnostic names one of this gate's own command words.

    An empty `words` means the caller has only the output (the classifier is
    also called directly in tests): the shell-shaped diagnostic stands alone.
    """
    if match is None:
        return False
    if not words:
        return True
    word = match.group("word")
    return word in words or os.path.basename(word) in words


def _looks_unrunnable(exit_code: int | None, output_tail: str, command: str = "") -> bool:
    """True when a non-zero exit is LAUNCH evidence: the gate never started.

    A gate registered against a directory that does not exist yet exits 2 with
    `/bin/sh: 1: cd: can't cd to <path>`. Treating that as a failing check made
    the Agent Mesh build's completion gate force three retry turns in the
    middle of an active build and graded three turns of real progress as
    escalate — for a gate that had verified nothing at all.

    The evidence has to come from the launcher, not from the application: a
    smoke check that exits 1 saying "expected output file ... not found" ran
    perfectly and found the work wanting, and an application is free to exit
    126 or 127 for its own reasons. So 127 must carry a shell-shaped
    `command not found` naming this gate's own command word, 126 a permission
    or not-executable message about that same word, and a cd failure must be
    the shell's `cd:` diagnostic. Only the first and last lines are scanned —
    the launcher speaks before anything else runs, or is all there is.
    """
    if exit_code == 0 or exit_code is None:
        return False
    tail = (output_tail or "").strip()
    if not tail:
        return False  # a bare non-zero exit is a failing check, not a broken one
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    words = _command_words(command)
    for line in {lines[0], lines[-1]}:
        if _CD_ERROR_RE.search(line):
            return True
        if exit_code == 127 and _names_the_command(_NOT_FOUND_RE.search(line), words):
            return True
        if exit_code == 126 and _names_the_command(_NOT_EXECUTABLE_RE.search(line), words):
            return True
    return False


def _gate_env(venv_root: Path, home: Path) -> dict:
    """Split the same way build_shell_env splits it for bash and jobs: the
    toolchain is shared, so PATH keeps pointing at the containment root's venv,
    while HOME follows the session's working root."""
    from core.tools.paths import scratch_tmpdir

    venv_bin = venv_root / ".venv" / "bin"
    env = {
        "PATH": f"{venv_bin}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "C.UTF-8",
    }
    # The same scratch folder bash and jobs get, so a gate's mktemp lands
    # where the sweep can age it out rather than in the server's /tmp.
    scratch = scratch_tmpdir(venv_root)
    if scratch:
        env["TMPDIR"] = scratch
    return env


def check_gate_command(command: str) -> str | None:
    """Reject a gate command that the bash tool would also reject.

    A check is shell that runs unattended, so it must not be a way around the
    policy `bash` is subject to. The
    denylist scan is applied in every shell_security_mode, including "strict":
    strict mode's allowlist is a first-word check tuned for interactive
    commands and would reject ordinary gates (`pytest -q`, `make test`), while
    the denylist is the part that speaks to blast radius.

    Returns an error string (the bash tool's own wording) or None.
    """
    from core.tools.builtin.core_tools import _check_command_security

    return _check_command_security(command)


def resolve_gate_cwd(cwd: str, base: Path, containment: Path | None = None) -> Path:
    """Resolve a gate's working directory.

    A check row carries its own cwd, and checks run with shell=True, so an
    unconstrained cwd relocates the whole policy surface (`cwd="/"`). Mirrors
    safe_read_path's rule: a relative path is taken against the session's
    working root (not the server's process cwd, which is the source tree),
    resolve() collapses `..` and symlinks, then containment is required.

    base is the default cwd — the space home for a space session — and
    containment is the root nothing may escape, which stays the global
    workspace. They are separate arguments because they are separate ideas: a
    space is a default, not a sandbox.

    Raises ValueError when the result escapes both.
    """
    base = base.resolve()
    root = containment.resolve() if containment is not None else base
    if not cwd:
        return base
    candidate = Path(cwd)
    resolved = (candidate if candidate.is_absolute() else base / candidate).resolve()
    if not (resolved.is_relative_to(root) or resolved.is_relative_to(base)):
        raise ValueError(f"Error: gate cwd must be inside the workspace ({root}); got {resolved}")
    return resolved


def check_gate_cwd(cwd: str, base: Path, containment: Path | None = None) -> str | None:
    """Validation-only wrapper over resolve_gate_cwd. Returns an error or None."""
    try:
        resolve_gate_cwd(cwd, base, containment)
    except ValueError as e:
        return str(e)
    except OSError as e:
        return f"Error: gate cwd could not be resolved: {e}"
    return None


def _gate_child_setup() -> None:
    """Applied in the gate child: new session + the same rlimits bash uses.

    setsid gives the gate its own process group so a timeout kills the whole
    tree rather than leaving orphans behind every turn.
    """
    import resource

    os.setsid()
    try:
        as_limit = int(getattr(settings, "shell_address_space_limit_bytes", 0) or 0)
        fsize_limit = int(getattr(settings, "shell_fsize_limit_bytes", 0) or 0)
        if as_limit > 0:
            resource.setrlimit(resource.RLIMIT_AS, (as_limit, as_limit))
        if fsize_limit > 0:
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_limit, fsize_limit))
    except (ValueError, OSError):
        pass


def run_checks(session_id: str, session_obj=None) -> list[CheckResult]:
    """Run every enabled check row for the session. Blocking — call via to_thread.

    session_obj: the live session, when the caller already holds it. The path
    contract comes off it directly then; the manager lookup is only a fallback
    for callers that have the id alone.
    """
    from core.tools.paths import roots_for_context
    from db import models as db

    rows = db.get_gates(session_id)
    if not rows:
        return []
    # Both halves of the path contract are read off the session: the
    # workspace override (canary runs execute in a temp workspace and their
    # checks must too) and the space home.
    _s = session_obj
    if _s is None:
        try:
            from sessions.manager import get_manager

            _s = get_manager().get(session_id)
        except Exception:
            _s = None
    _override = getattr(_s, "workspace_override", None)
    _home = getattr(_s, "workspace_home", None)
    ws, base = roots_for_context(_override, _home)
    base.mkdir(parents=True, exist_ok=True)
    return [_run_one(row, ws, base, "") for row in rows]


def _refused(row: dict, fingerprint: str, reason: str) -> CheckResult:
    """A gate that policy will not run. Refusal is a FAILURE, not a skip: an
    unrunnable gate has verified nothing, and the same clamp that blocks a pass
    on a failing gate should block one here. Gates registered before command
    and cwd were validated at registration time land here — logged and refused
    rather than raising, so one legacy row cannot break the whole turn-end
    sweep for every other gate in the session."""
    logger.warning("Gate '%s' refused by shell policy: %s", row.get("name"), reason)
    return CheckResult(
        name=row["name"],
        command=row["command"],
        passed=False,
        error=reason,
        fingerprint=fingerprint,
        scope=row.get("scope", "session"),
        broken=True,
    )


def _run_one(row: dict, workspace: Path, base: Path, fingerprint: str) -> CheckResult:
    name, command = row["name"], row["command"]
    # Validate at execution time: rows persist in the DB, so a row written by
    # any path into the table would otherwise run unchecked.
    blocked = check_gate_command(command)
    if blocked:
        return _refused(row, fingerprint, blocked)
    try:
        cwd = str(resolve_gate_cwd(row.get("cwd") or "", base, workspace))
    except (ValueError, OSError) as e:
        return _refused(row, fingerprint, str(e))
    start = time.monotonic()
    proc = None
    try:
        # File-backed capture + wait(), not PIPE + communicate(): communicate()
        # returns only on pipe EOF, so a gate that backgrounds anything holding
        # the pipe fds would stall the whole gate pass until GATE_TIMEOUT_S
        # (same defect as the bash tool, fixed in core_tools.bash).
        import tempfile

        from core.tools.builtin.core_tools import _read_capture

        with (
            tempfile.TemporaryFile(mode="w+b") as out_f,
            tempfile.TemporaryFile(mode="w+b") as err_f,
        ):
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=cwd,
                env=_gate_env(workspace, base),
                stdout=out_f,
                stderr=err_f,
                preexec_fn=_gate_child_setup,
            )
            proc.wait(timeout=GATE_TIMEOUT_S)
            stdout = _read_capture(out_f)
            stderr = _read_capture(err_f)
        tail = ((stdout or "") + ("\n" + stderr if stderr else ""))[-GATE_OUTPUT_TAIL:]
        result = CheckResult(
            name=name,
            command=command,
            passed=proc.returncode == 0,
            exit_code=proc.returncode,
            output_tail=tail.strip(),
            fingerprint=fingerprint,
            scope=row.get("scope", "session"),
            broken=_looks_unrunnable(proc.returncode, tail, command),
            cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        # Kill the group, not just the shell: checks run unattended,
        # so a leaked child here accumulates silently.
        if proc is not None:
            from core.tools.builtin.core_tools import _kill_process_tree

            _kill_process_tree(proc)
        result = CheckResult(
            name=name,
            command=command,
            passed=False,
            error=f"timed out after {GATE_TIMEOUT_S}s",
            fingerprint=fingerprint,
            scope=row.get("scope", "session"),
            cwd=cwd,
        )
    except OSError as e:
        # The spawn itself failed — a cwd that does not exist, a command that
        # is not executable. Structured launch evidence: no exit code, no
        # output, and nothing about the work was checked.
        result = CheckResult(
            name=name,
            command=command,
            passed=False,
            error=f"{type(e).__name__}: {e}",
            fingerprint=fingerprint,
            scope=row.get("scope", "session"),
            broken=True,
        )
    except Exception as e:
        # Anything else is ours, not the gate's: leave it a failure so it is
        # not quietly excused as a gate the user has to fix.
        result = CheckResult(
            name=name,
            command=command,
            passed=False,
            error=f"{type(e).__name__}: {e}",
            fingerprint=fingerprint,
            scope=row.get("scope", "session"),
            cwd=cwd,
        )
    logger.info(
        "Gate '%s': %s (exit=%s, %.1fs, cwd=%s)",
        name,
        "PASS" if result.passed else "FAIL",
        result.exit_code,
        time.monotonic() - start,
        cwd,
    )
    return result


def failing(results: list[CheckResult]) -> list[CheckResult]:
    """Gates that RAN and reported a failure.

    Broken gates are excluded on purpose: they never executed, so they are
    evidence about the gate, not about the turn. Including them made a gate
    registered one turn too early force retries and block pass verdicts on
    work it had never looked at.
    """
    return [r for r in results if not r.passed and not r.broken]


def broken(results: list[CheckResult]) -> list[CheckResult]:
    """Gates that could not run at all — a gate to fix, not work to redo."""
    return [r for r in results if r.broken]


def format_retry_guidance(results: list[CheckResult]) -> str:
    """Failure text carried to the retry attempt via turn.reflect_lessons — the
    only channel the next attempt's scout message actually reads."""
    bad = failing(results)
    if not bad:
        return ""
    lines = ["Deterministic checks failed — the retry must make these pass:"]
    for r in bad:
        detail = f"exit {r.exit_code}" if r.exit_code is not None else (r.error or "failed")
        lines.append(f"- `{r.name}` ({detail}): {r.command}")
        if r.output_tail:
            lines.append(f"  {r.output_tail[-400:]}")
    return "\n".join(lines)
