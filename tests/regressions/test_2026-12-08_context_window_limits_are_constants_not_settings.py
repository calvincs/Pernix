"""The context-window step and echo limits are constants, not settings (2026-12-08).

`view_prune_step`, `thinking_shed_step`, `thinking_echo_keep_rows`,
`thinking_echo_max_chars` and `max_inline_attach_bytes` were settings nobody
tuned; each sat beside a `getattr` fallback that could drift from the field's
default. They are now module constants with the same values, read at call
time, and the code no longer reads the settings.
"""

from __future__ import annotations

import re
from pathlib import Path

import core.context.compaction as compaction
import core.context.compiler as compiler

ROOT = Path(__file__).resolve().parents[2]
KEYS = (
    "view_prune_step",
    "thinking_shed_step",
    "thinking_echo_keep_rows",
    "thinking_echo_max_chars",
    "max_inline_attach_bytes",
)
FILES = ("core/context/compiler.py", "core/context/compaction.py", "core/tools/builtin/view_image.py")


def test_constants_keep_the_old_values():
    assert compiler.VIEW_PRUNE_STEP == 0.35
    assert compiler.THINKING_SHED_STEP == 0.35
    assert compiler.MAX_INLINE_ATTACH_BYTES == 32 * 1024 * 1024
    assert compaction.THINKING_ECHO_KEEP_ROWS == 12
    assert compaction.THINKING_ECHO_MAX_CHARS == 120_000


def test_source_no_longer_reads_the_settings():
    for rel in FILES:
        text = (ROOT / rel).read_text()
        for key in KEYS:
            assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), (rel, key)


def test_echo_window_reads_the_module_constants(monkeypatch):
    rows = [{"id": i, "reasoning": "x" * 10} for i in range(10)]
    monkeypatch.setattr(compaction, "THINKING_ECHO_MAX_CHARS", 0)
    monkeypatch.setattr(compaction, "THINKING_ECHO_KEEP_ROWS", 0)
    assert compaction.reasoning_echo_window(rows, lambda r: True) is None
    monkeypatch.setattr(compaction, "THINKING_ECHO_KEEP_ROWS", 4)
    # 10 rows, step 4: the cut lands at 4, so rows 4..9 echo.
    assert compaction.reasoning_echo_window(rows, lambda r: True) == set(range(4, 10))
    monkeypatch.setattr(compaction, "THINKING_ECHO_MAX_CHARS", 45)
    assert compaction.reasoning_echo_window(rows, lambda r: True) == {8, 9}


def test_view_image_budget_reads_the_compiler_constant():
    # Behaviour is covered by test_2026-08-26_view_image_bridge, which patches
    # the compiler constant; this pins that view_image reads it at call time.
    src = (ROOT / "core/tools/builtin/view_image.py").read_text()
    assert "from core.context.compiler import MAX_INLINE_ATTACH_BYTES" in src
    assert "budget = int(MAX_INLINE_ATTACH_BYTES)" in src
