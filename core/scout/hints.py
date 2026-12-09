"""Pernix — mid-turn scout hints (Phase 4).

Scout's third clock: no model call, no wait. When a tool call names a host
or a command that a stored lesson covers, and this session has not been
shown that lesson, one line is added to the tool result. A large file read
points to rlm_process; an install or build command points to a matching
skill. Before this, lessons reached a tool result only after a failure
(core/lessons.py error_hint).

Limits: one hint per result, each entry once per session, every hint
logged in scout_deliveries with channel "hint". Append-only to the tool
message: the prompt prefix and the tool list are untouched.
"""

from __future__ import annotations

import logging
import re

from config import settings
from db import models as db

logger = logging.getLogger("pernix.scout.hints")

# A file_read result longer than this points to rlm_process.
LARGE_READ_CHARS = 60_000
_URL_ARG_KEYS = ("url", "urls", "start_url")
# Commands too common for a lesson on them to be a useful hint every session.
_COMMON_COMMANDS = frozenset(
    "cd ls cat echo pwd mkdir rm cp mv head tail true false test export set sleep printf wc sort "
    "uniq tee touch chmod grep find sed awk xargs env which source".split()
)
_INSTALL_BUILD_RE = re.compile(
    r"\b(?:pip3?\s+install|uv\s+(?:pip\s+install|add|sync)|npm\s+(?:install|i|ci)|yarn\s+add|"
    r"pnpm\s+(?:add|install)|apt(?:-get)?\s+install|brew\s+install|conda\s+install|"
    r"cargo\s+(?:build|install)|go\s+(?:build|install)|make\b|cmake\b|mvn\b|gradle\b|docker\s+build)",
    re.IGNORECASE,
)


def _shown_keys(session_id: str) -> set[str]:
    return db.scout_delivered_keys(session_id, ("hint", "pitfalls", "memory", "plan"))


def _log(session_id: str, turn_user_msg_id: int | None, key: str, content: str) -> None:
    try:
        from core import incognito

        if incognito.is_incognito(session_id):
            return
    except Exception:
        return
    db.log_scout_deliveries(
        session_id, turn_user_msg_id, [{"entry_key": key, "score": None, "channel": "hint", "content": content}]
    )


def call_tokens(tool: str, args: dict) -> list[str]:
    """Hosts and leading commands a tool call names, in order."""
    from core.lessons import _URL_HOST_RE, _host_of, _leading_commands

    out: list[str] = []
    if tool == "bash":
        for cmd in _leading_commands(str((args or {}).get("command", ""))):
            c = cmd.lower()
            if c and c not in _COMMON_COMMANDS and c not in out:
                out.append(c)
    for k in _URL_ARG_KEYS:
        v = (args or {}).get(k)
        for url in v if isinstance(v, list) else [v]:
            m = _URL_HOST_RE.search(str(url or ""))
            if m:
                h = _host_of(m.group(1))
                if h not in out:
                    out.append(h)
    if tool == "bash":
        for m in _URL_HOST_RE.finditer(str((args or {}).get("command", ""))):
            h = _host_of(m.group(1))
            if h not in out:
                out.append(h)
    return out


def _lesson_hint(session_id: str, tool: str, args: dict, shown: set[str]) -> tuple[str, str, str]:
    from core import lessons

    toks = [t for t in call_tokens(tool, args) if t not in lessons._GENERIC]
    if not toks:
        return "", "", ""
    from core.memory.store import get_memory_store

    store = get_memory_store()
    if not store:
        return "", "", ""
    conn = lessons._conn()
    try:
        rows = conn.execute(
            "SELECT file_name, epoch, token FROM lesson_sig WHERE token IN (%s)" % ",".join("?" * len(toks)),
            toks,
        ).fetchall()
    finally:
        conn.close()
    # Newest first: an older lesson on the same token is likelier stale.
    for fn, ep, tok in sorted(rows, key=lambda r: int(r[1]), reverse=True):
        key = f"{fn}@{int(ep)}"
        if key in shown or lessons._shown_before(session_id, fn, int(ep)):
            continue
        e = store.get_entry(fn, int(ep))
        if e is None or e.entry_type != "lesson":
            continue
        lessons._log_event(session_id, fn, int(ep), "tool_hint", "shown")
        snippet = re.sub(r"\s+", " ", e.content).strip()[:300]
        return key, f"[harness hint] past lesson on {tok}: {snippet}", e.content
    return "", "", ""


def _rlm_hint(tool: str, content: str, shown: set[str]) -> tuple[str, str]:
    if tool != "file_read" or len(content or "") < LARGE_READ_CHARS or "rlm:large_read" in shown:
        return "", ""
    if not getattr(settings, "rlm_enabled", False):
        return "", ""
    from core.tools.registry import get_registry

    reg = get_registry()
    if not reg.exists("rlm_process") or reg.is_disabled("rlm_process"):
        return "", ""
    return "rlm:large_read", (
        f"[harness hint] This file is large ({len(content):,} chars). For questions over the whole file, "
        "rlm_process reads it in pieces without filling your context."
    )


def _skill_hint(tool: str, args: dict, shown: set[str]) -> tuple[str, str]:
    if tool == "install_package":
        text = " ".join(str(v) for v in (args or {}).values())
        text = f"install {text}"
    elif tool == "bash":
        text = str((args or {}).get("command", ""))
        if not _INSTALL_BUILD_RE.search(text):
            return "", ""
    else:
        return "", ""
    from core.scout.runner import _keyword_skill_pointer
    from core.skills.registry import get_skill_registry

    name, _ = _keyword_skill_pointer(get_skill_registry(), text)
    if not name or f"skill:{name}" in shown:
        return "", ""
    return f"skill:{name}", f'[harness hint] Skill "{name}" covers this kind of step: load_skill("{name}") if it fits.'


def tool_hint(
    session_id: str,
    tool: str,
    args: dict | None,
    content: str,
    *,
    failed: bool = False,
    turn_user_msg_id: int | None = None,
) -> str:
    """At most one hint line for this tool result, or "". Never raises."""
    if not session_id or not getattr(settings, "scout_tool_hints_enabled", True):
        return ""
    try:
        args = args if isinstance(args, dict) else {}
        shown = _shown_keys(session_id)
        if getattr(settings, "lesson_hints_enabled", True):
            key, line, body = _lesson_hint(session_id, tool, args, shown)
            if line:
                _log(session_id, turn_user_msg_id, key, body)
                logger.info("scout.hint lesson session=%s key=%s", session_id[:12], key)
                return line
        if not failed:
            key, line = _rlm_hint(tool, content, shown)
            if not line:
                key, line = _skill_hint(tool, args, shown)
            if line:
                _log(session_id, turn_user_msg_id, key, line)
                logger.info("scout.hint session=%s key=%s", session_id[:12], key)
                return line
    except Exception as e:
        logger.debug("scout tool hint failed for %s: %s", session_id, e)
    return ""
