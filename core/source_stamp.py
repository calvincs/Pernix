"""Pernix — source stamp on tool results that read the past.

A document or a memory entry describes the state of things when it was
written. Read back later, its present tense ("X is not yet exercised") is
easy to repeat as if it were current. When a tool result is a read of a
document (file_read of docs/*.md, a shell cat/head/tail/sed -n/less/bat of a
*.md file, or any such read with a dated status header) or
a memory recall, one line is appended to it saying when the source was
written and to probe live state before stating it as current.

Deterministic and small: no model, one line, appended to the tool result (the
prompt prefix and tool list are untouched, like the lesson hints).
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timezone

_MEMORY_TOOLS = frozenset({"recall", "deep_recall"})
_DOC_PATH_RE = re.compile(r"(?:^|/)docs/(?:[^/]+/)*[^/]+\.md$", re.IGNORECASE)
# "Status (2026-03-02): ...", "**Status:** 2026-03-02", "Last updated: 2026-03-02",
# "Updated 2026-03-02", "Date: 2026-03-02" within the first lines of a file.
_HEADER_RE = re.compile(
    r"^\W{0,6}(?:status|last[ -]updated|updated|date|as of)\b[^\n]{0,40}?(\d{4}-\d{2}-\d{2})",
    re.IGNORECASE | re.MULTILINE,
)
_HEADER_LINES = 30
# A shell read of one document: cat/head/tail/less/bat/sed -n with a file
# operand. Only a simple command qualifies (no pipes, chains or
# substitutions), so a test run or a build never gets the note.
_SHELL_READ_RE = re.compile(r"^\s*(?:cat|head|tail|less|bat|sed\s+-n)\b(?P<rest>[^|;&<>`$()]*)$")
_MD_OPERAND_RE = re.compile(r"(?:^|\s)['\"]?([^\s'\"]+\.md)['\"]?(?=\s|$)", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
# Month-only dates ("after the 2026-12 overhaul"): the fallback when a
# document carries no full date, so the note still names a time.
_MONTH_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])\b(?!-\d)")
_EPOCH_RE = re.compile(r"@(1\d{9})\b")


def _parse(d: str) -> date | None:
    try:
        return datetime.strptime(d, "%Y-%m-%d").date()
    except ValueError:
        return None


def _month_fallback(text: str, today: date) -> date | None:
    months = [date(int(y), int(m), 1) for y, m in _MONTH_RE.findall(text)]
    months = [d for d in months if d <= today]
    return max(months) if months else None


def _when(d: date | None, today: date, month_only: bool = False) -> str:
    if d is None:
        return "at an earlier date"
    if month_only:
        return f"in {d.strftime('%Y-%m')} or earlier"
    days = (today - d).days
    if days <= 0:
        return f"on {d.isoformat()}"
    return f"on {d.isoformat()} ({days} day{'s' if days != 1 else ''} ago)"


def _line(kind: str, when: str) -> str:
    return (
        f"Note: this {kind} was written {when}; it describes the past. "
        "Probe live state before stating it as current."
    )


def stamp(tool_name: str, args: dict | None, content: str, now: float | None = None) -> str:
    """The note line for this tool result, or "" when it reads nothing dated."""
    if not content:
        return ""
    today = datetime.fromtimestamp(now if now is not None else time.time(), timezone.utc).date()
    if tool_name == "file_read":
        path = str((args or {}).get("path") or "")
        head = "\n".join(content.splitlines()[:_HEADER_LINES])
        m = _HEADER_RE.search(head)
        if m:
            return _line("document", _when(_parse(m.group(1)), today))
        if _DOC_PATH_RE.search(path):
            dates = [d for d in (_parse(x) for x in _DATE_RE.findall(head)) if d and d <= today]
            if dates:
                return _line("document", _when(max(dates), today))
            return _line("document", _when(_month_fallback(head, today), today, month_only=True))
        return ""
    if tool_name == "bash":
        command = str((args or {}).get("command") or "")
        m = _SHELL_READ_RE.match(command.strip())
        if not m:
            return ""
        head = "\n".join(content.splitlines()[:_HEADER_LINES])
        h = _HEADER_RE.search(head)
        if h:
            return _line("document", _when(_parse(h.group(1)), today))
        if _MD_OPERAND_RE.search(m.group("rest")):
            dates = [d for d in (_parse(x) for x in _DATE_RE.findall(head)) if d and d <= today]
            if dates:
                return _line("document", _when(max(dates), today))
            return _line("document", _when(_month_fallback(head, today), today, month_only=True))
        return ""
    if tool_name in _MEMORY_TOOLS:
        found: list[date] = [datetime.fromtimestamp(int(e), timezone.utc).date() for e in _EPOCH_RE.findall(content)]
        found += [d for d in (_parse(x) for x in _DATE_RE.findall(content)) if d]
        found = [d for d in found if d <= today]
        return _line("memory", _when(max(found) if found else None, today))
    return ""
