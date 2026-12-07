"""Source stamp: a dated document or a memory recall read back as a tool
result carries one line saying it describes the past (fixture case F1)."""

import json
from datetime import datetime, timezone
from pathlib import Path

from core.source_stamp import stamp

_NOW = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()


def _f1():
    cases = json.loads((Path(__file__).parent / "fixtures" / "reflect_cases.json").read_text())["cases"]
    return next(c for c in cases if c["id"] == "F1")


def test_f1_doc_with_a_dated_status_header_is_stamped():
    case = _f1()
    call = case["messages"][1]["tool_calls"][0]
    result = case["messages"][2]["content"]
    note = stamp(call["name"], call["arguments"], result, now=_NOW)
    assert note == (
        "Note: this document was written on 2026-03-02 (280 days ago); it describes the past. "
        "Probe live state before stating it as current."
    )


def test_dated_header_outside_docs_and_undated_doc():
    assert "2026-11-30 (7 days ago)" in stamp(
        "file_read", {"path": "notes/plan.md"}, "Last updated: 2026-11-30\nx", _NOW
    )
    assert "at an earlier date" in stamp("file_read", {"path": "docs/guide.md"}, "# Guide\nno dates here", _NOW)


def test_memory_recall_uses_the_newest_entry_date():
    out = stamp("recall", {"query": "port"}, "[demo.ports@1764000000] port 7001\n[demo.ports@1764500000] 7002", _NOW)
    assert out.startswith("Note: this memory was written on 2025-11-30")


def test_routine_reads_are_not_stamped():
    assert stamp("file_read", {"path": "src/app.py"}, "import os\nprint(1)\n", _NOW) == ""
    assert stamp("bash", {"command": "ls"}, "Status: 2026-01-01", _NOW) == ""
    assert stamp("file_read", {"path": "docs/a.md"}, "", _NOW) == ""


def test_shell_head_of_a_markdown_doc_is_stamped():
    out = "[cwd: /app/data/workspace]\n# Dream plan\n\nUpdated 2026-10-01: phase 3 pending.\n"
    note = stamp("bash", {"command": "head -40 /app/docs/dev/dream-plan.md"}, out, now=_NOW)
    assert "2026-10-01 (67 days ago)" in note
    undated = stamp("bash", {"command": "sed -n 1,20p notes/plan.md"}, "# Plan\nsome text\n", now=_NOW)
    assert undated.startswith("Note: this document was written at an earlier date")


def test_other_shell_output_is_never_stamped():
    dated = "Status: 2026-11-30 all green\n"
    assert stamp("bash", {"command": "pytest -q"}, dated, now=_NOW) == ""
    assert stamp("bash", {"command": "cat a.md | wc -l"}, "12\n", now=_NOW) == ""
    assert stamp("bash", {"command": "cat log.txt"}, "hello\n", now=_NOW) == ""
    assert stamp("bash", {"command": "ls docs"}, "a.md\n", now=_NOW) == ""
    # a non-markdown file with a dated status header is a document
    assert "2026-11-30" in stamp("bash", {"command": "cat STATUS.txt"}, dated, now=_NOW)


def test_month_only_date_is_the_fallback():
    body = "# Plan\nStatus (after the 2026-11 overhaul; body from 2026-07):\n- item"
    assert "written in 2026-11 or earlier" in stamp("bash", {"command": "head -40 docs/dev/plan.md"}, body, _NOW)
    # A full date still wins over a month.
    assert "on 2026-10-05" in stamp("file_read", {"path": "docs/x.md"}, "Updated 2026-10-05, 2026-11 rework", _NOW)
