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
