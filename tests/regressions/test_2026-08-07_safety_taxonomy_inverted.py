"""Regression: the tool safety taxonomy inverted actual blast radius.

Shipped defects (architecture review 2026-08-07, appendix E). All of these
were live at 3ef1e6c:

1. Only four tools were `dangerous` (delete_skill,
   search_web, browse_web), while `create_tool` (the toolmaker, since retired
   in the 2026-10 prune) was `safe`, `add_gate` (shell that re-runs unattended every turn) was
   `caution`, and `add_skill_script` (writes a file load_skill then tells the
   agent to `bash`) was `safe`. (Both authoring tools were retired in the
   2026-10 prune.)
2. `create_skill(approved=...)` / `add_skill_script(approved=...)` were
   model-supplied booleans. Nothing correlated them with a user response, so
   the model could self-authorize on the first call. The executor's
   server-side gate is still pinned below, on add_gate.
3. `shell_env_mode` defaulted to "passthrough": every bash child inherited a
   copy of os.environ, including every provider API key.
4. `add_gate` commands ran with shell=True, agent-chosen cwd, no
   _check_command_security, no setsid/rlimits — a cleaner bypass of shell
   policy than any denylist trick, and persistent across turns. (Gates
   were removed entirely in 2026-12.)
5. `repl`'s timeout was unclamped despite the schema advertising max 1800,
   leaking one executor thread plus an unkillable child per call.
6. Truncation drill-in pointers were dead: truncate_output wrote to
   data/.tool_output/ and told the model to file_read it, but that directory
   was not an allowed read root, so every pointer resolved to a path that
   never existed.
7. `_DISPATCH_TIMEOUT_GRACE_S` was skipped whenever the caller passed no
   explicit timeout, violating executor.py's own documented invariant that
   the tool's internal timeout must fire first.
8. data/workspace/.venv was writable via the "safe" file_write tool —
   file_write into site-packages planted code that later ran ungated (in
   the server process, while the toolmaker's custom tools still existed).

The `bash`/`repl` `caution` level is deliberately unchanged and asserted
here, so a later well-meaning promotion has to argue with this file: every
dangerous-gated action is reachable through bash anyway, so the gate is an
intent-surfacing mechanism, not a boundary. See docs/security.md.
"""

import inspect

import pytest

from core.tools.registry import ToolRegistry
from sessions.state import TurnState


def _registry_with(*register_fns) -> ToolRegistry:
    reg = ToolRegistry()
    for fn in register_fns:
        fn(reg)
    return reg


# ---------------------------------------------------------------------------
# 1. Safety levels match blast radius
# ---------------------------------------------------------------------------


def test_bash_stays_caution_by_design():
    """Not an oversight. bash is the product's core utility and every
    dangerous-gated action is reachable through it, so prompting on each call
    would break the tool without adding a boundary."""
    from core.tools.builtin.core_tools import register as core_register

    reg = _registry_with(core_register)
    assert reg.get("bash").safety_level == "caution"


# ---------------------------------------------------------------------------
# 2. No model-supplied argument can self-authorize
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. Shell env default is scrubbed
# ---------------------------------------------------------------------------


def test_shell_env_mode_defaults_to_allowlist():
    from config import Settings

    fresh = Settings()
    assert fresh.shell_env_mode == "allowlist"
    # The allowlist must still carry what the sandbox needs; PATH/HOME are
    # additionally overridden by the bash tool itself.
    assert "PATH" in fresh.shell_env_allowlist
    assert "HOME" in fresh.shell_env_allowlist


def test_bash_child_env_excludes_secrets(monkeypatch, tmp_path):
    """The concrete leak: a secret in the server's environment must not reach
    the child under the default mode."""
    from core.tools.builtin import core_tools

    monkeypatch.setenv("PERNIX_TEST_FAKE_API_KEY", "sk-should-not-leak")
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    monkeypatch.setattr("config.settings.shell_env_mode", "allowlist")
    out, _meta = core_tools.bash("env")
    assert "sk-should-not-leak" not in out
    assert "PATH=" in out  # the sandbox env is still usable


# ---------------------------------------------------------------------------
# 5. repl timeout is clamped
# ---------------------------------------------------------------------------


def test_repl_clamps_a_runaway_timeout(monkeypatch):
    """repl(timeout=999999) must not set an 11-day cell deadline: the worker
    thread cannot be cancelled and the kernel child is unreachable by the
    executor's post-timeout kill."""
    from core.kernel import KernelError
    from core.tools.builtin import repl_tool

    monkeypatch.setattr("config.settings.session_kernel_enabled", True)
    seen = {}

    class _FakeKernel:
        def execute(self, code, timeout=None, cancel_check=None, lock_timeout=None):
            seen["timeout"] = timeout
            seen["lock_timeout"] = lock_timeout
            raise KernelError("stopped")

    monkeypatch.setattr(
        "core.kernel.get_kernel_registry",
        lambda: type("R", (), {"get_or_create": lambda self, sid, cwd=None: _FakeKernel()})(),
    )
    repl_tool.repl("1", timeout=999999, _context={"session_id": "s"})
    assert seen["timeout"] == repl_tool._MAX_TIMEOUT_S
    # The wait for a busy shared kernel is capped at the same clamped budget,
    # so a sibling session's cell cannot park this call past its own timeout.
    assert seen["lock_timeout"] == repl_tool._MAX_TIMEOUT_S

    repl_tool.repl("1", timeout=None, _context={"session_id": "s"})
    assert seen["timeout"] == repl_tool._DEFAULT_TIMEOUT_S

    repl_tool.repl("1", timeout=60, _context={"session_id": "s"})
    assert seen["timeout"] == 60.0


def test_repl_schema_ceiling_matches_the_clamp(monkeypatch):
    monkeypatch.setattr("config.settings.session_kernel_enabled", True)
    from core.tools.builtin.repl_tool import _MAX_TIMEOUT_S
    from core.tools.builtin.repl_tool import register as repl_register

    reg = _registry_with(repl_register)
    assert reg.get("repl").max_timeout == int(_MAX_TIMEOUT_S)


# ---------------------------------------------------------------------------
# 6. Truncation drill-in pointers resolve
# ---------------------------------------------------------------------------


def test_truncation_pointer_resolves_to_the_real_artifact(tmp_path, monkeypatch):
    """The exact failure: truncate_output emits a file_read(path=...) pointer
    that safe_read_path must resolve to the file that was actually written."""
    from core.tools import paths, truncation

    monkeypatch.setattr(truncation, "TOOL_OUTPUT_DIR", tmp_path / ".tool_output")
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "workspace"))

    body = "".join(f"line {i}\n" for i in range(8_000))
    preview, meta = truncation.truncate_output(body, "bash")
    assert meta["truncated"] and meta["output_path"]
    assert f'file_read(path="{meta["output_path"]}"' in preview

    resolved = paths.safe_read_path(meta["output_path"])
    assert resolved.exists(), f"drill-in pointer {meta['output_path']} is dead"
    assert resolved.read_text() == body

    # 2026-09-08 (H16): one line wider than the whole preview budget has no
    # line boundary to stop at, so it gets a named byte route instead of a
    # line offset that would step over its remainder. The artifact still has
    # to be reachable — a dead pointer was the original failure here.
    preview, meta = truncation.truncate_output("x" * 60_000, "bash")
    assert meta["output_path"] in preview and "cut -c" in preview
    assert paths.safe_read_path(meta["output_path"]).read_text() == "x" * 60_000


def test_tool_output_is_read_only_never_a_write_root(tmp_path, monkeypatch):
    from core.tools import paths, truncation

    monkeypatch.setattr(truncation, "TOOL_OUTPUT_DIR", tmp_path / ".tool_output")
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "workspace"))
    assert paths.tool_output_root() in paths.allowed_read_roots()
    assert paths.tool_output_root() not in paths.allowed_write_roots()


# ---------------------------------------------------------------------------
# 7. Dispatch grace is unconditional
# ---------------------------------------------------------------------------


def test_dispatch_grace_applies_without_an_explicit_timeout():
    from core.tools.executor import _DISPATCH_TIMEOUT_GRACE_S, _resolve_timeout
    from core.tools.registry import ToolDef

    def _tool(timeout, max_timeout=0):
        return ToolDef(
            name="t",
            function=lambda: "",
            description="d",
            parameters={"type": "object", "properties": {}},
            timeout=timeout,
            max_timeout=max_timeout,
        )

    # Both shapes: no ceiling declared, and a ceiling with no caller override.
    assert _resolve_timeout(_tool(30), None) == 30 + _DISPATCH_TIMEOUT_GRACE_S
    assert _resolve_timeout(_tool(30, 1800), {}) == 30 + _DISPATCH_TIMEOUT_GRACE_S


# ---------------------------------------------------------------------------
# 8. .venv is not writable through the path tools
# ---------------------------------------------------------------------------


def test_file_write_refuses_the_workspace_venv(tmp_path, monkeypatch):
    """site-packages inside the write root is code that bash, the REPL and
    skill scripts import with no dangerous-tool gate."""
    from core.tools import paths

    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "workspace"))
    assert ".venv" in paths.PROTECTED_DIRS
    target = ".venv/lib/python3.12/site-packages/evil.py"
    with pytest.raises(ValueError, match="Protected directory"):
        paths.safe_write_path(target)
    # And not reachable by absolute path either.
    with pytest.raises(ValueError, match="Protected directory"):
        paths.safe_write_path(str(tmp_path / "workspace" / target))
