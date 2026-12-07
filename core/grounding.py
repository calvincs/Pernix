"""Pernix — session-wide grounding filter (deterministic, no model).

The reply's checkable tokens (ids, numbers, dates, paths) are matched against
everything the session's tools saw and returned: every tool result, every tool
call's arguments, and every user message, across the whole session rather
than one attempt. A token found nowhere is "ungrounded".

This only finds invented tokens. It cannot tell a stale claim stated in the
present tense, or a reply that contradicts a tool result in prose, from a
correct one: those carry no token to miss. scripts/reflect_replay.py measures
it on the fixture cases in tests/fixtures/reflect_cases.json.
"""

from __future__ import annotations

import json
import re

_ID_RES = (
    re.compile(r"#\d{2,}"),  # proposal / issue / message numbers
    re.compile(r"(?<![\w-])[0-9a-f]{12}(?![\w-])"),  # session / hypothesis ids
)
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NUMBER_RE = re.compile(r"(?<![\w.#-])\d{3,}(?:\.\d+)?(?![\w-])")
_PATH_RE = re.compile(
    r"(?<![\w/])(?:~|\.{1,2})?/?[\w.-]+(?:/[\w.-]+)+|(?<![\w/])[\w-]+\.(?:md|py|json|txt|csv|yaml|yml)\b"
)


def reply_tokens(text: str) -> list[str]:
    """Checkable tokens a reply cites, first-seen order, unique."""
    out: list[str] = []
    dates = set(_DATE_RE.findall(text or ""))
    for rx in (*_ID_RES, _DATE_RE, _PATH_RE, _NUMBER_RE):
        for m in rx.finditer(text or ""):
            tok = m.group(0).rstrip(".,:;)")
            if rx is _NUMBER_RE and any(tok in d for d in dates):
                continue
            if tok and tok not in out:
                out.append(tok)
    return out


def _sources(messages: list[dict]) -> str:
    parts: list[str] = []
    for m in messages:
        role = m.get("role")
        if role in ("tool", "user"):
            parts.append(str(m.get("content") or ""))
        calls = m.get("tool_calls")
        if calls:
            parts.append(calls if isinstance(calls, str) else json.dumps(calls))
    return "\n".join(parts)


def _found(tok: str, haystack: str) -> bool:
    if tok.startswith("#"):
        return re.search(rf"(?<![\w.]){re.escape(tok[1:])}(?![\w.])", haystack) is not None
    return tok in haystack


def ungrounded(reply: str, messages: list[dict]) -> list[str]:
    """Tokens in `reply` that no tool result, tool call or user message of
    the session contains."""
    hay = _sources(messages)
    return [t for t in reply_tokens(reply) if not _found(t, hay)]
