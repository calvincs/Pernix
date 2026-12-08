"""Regression 2026-12-07: Signal 12's rlm_process hint fired on directory
greps, small manifests and `grep -r` through bash. It now counts only content
reads of one existing file of at least _GRIND_MIN_BYTES inside the workspace,
and only when rlm_process is on the turn's tool surface."""

from __future__ import annotations

import json

import pytest

from core.agent import _GRIND_MIN_BYTES, StuckDetector, _resolve_in_roots

TOOLS = ["file_read", "grep", "bash", "rlm_process"]


class _Reg:
    def exists(self, name):
        return True


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.rlm_enabled", True)
    (tmp_path / "manifest.json").write_text("{}" * 1000)
    (tmp_path / "big.log").write_bytes(b"x" * 400_000)
    (tmp_path / "src").mkdir()
    return tmp_path


def _run(ws, calls, tools=TOOLS):
    d = StuckDetector(resolve_path=lambda p: _resolve_in_roots(p, [ws]))
    for i, (name, args) in enumerate(calls):
        d.evaluate("", [{"name": name, "arguments": json.dumps({**args, "_i": i})}], {}, _Reg(), allowed_tools=tools)
    return [h for h in d.pending_hints if "rlm_process" in h]


def test_directory_greps_do_not_count(ws):
    assert _run(ws, [("grep", {"pattern": "x", "path": "."})] * 5) == []


def test_small_file_reads_do_not_count(ws):
    assert _run(ws, [("file_read", {"path": "manifest.json"})] * 5) == []


def test_windowed_reads_of_a_large_file_fire_once(ws):
    assert _GRIND_MIN_BYTES <= 400_000
    hints = _run(ws, [("file_read", {"path": "big.log", "offset": i}) for i in range(7)])
    assert len(hints) == 1 and "big.log" in hints[0] and "KB" in hints[0]


def test_no_hint_without_rlm_on_the_surface(ws):
    calls = [("file_read", {"path": "big.log", "offset": i}) for i in range(5)]
    assert _run(ws, calls, tools=["file_read", "grep"]) == []


def test_recursive_bash_grep_does_not_count(ws):
    assert _run(ws, [("bash", {"command": "grep -rn foo src/"})] * 5) == []


def test_bash_sed_windows_on_a_large_file_count(ws):
    calls = [("bash", {"command": f"sed -n '{i},{i + 40}p' big.log"}) for i in range(5)]
    assert len(_run(ws, calls)) == 1


def test_path_outside_the_workspace_does_not_count(ws, tmp_path_factory):
    other = tmp_path_factory.mktemp("elsewhere") / "big.log"
    other.write_bytes(b"x" * 400_000)
    assert _run(ws, [("file_read", {"path": str(other), "offset": i}) for i in range(5)]) == []
