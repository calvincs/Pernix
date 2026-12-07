"""Pernix — Dream daily secret sweep.

Runs once a day from the dream daily slot. Two halves with different rights:

  - memory files and the memory index: credential-shaped values are MASKED
    in place (the file is rewritten through store.rewrite_file and its index
    rows rebuilt). New writes are already masked at the chokepoint
    (core.memory.format.sanitize_entry_content); this catches what was
    stored before the chokepoint existed or arrived by hand edit.
  - workspace files and the sessions database: REPORTED only. Dream has no
    right to rewrite them; one notice lists the paths / session ids, never
    the value.

Incremental: the workspace pass only reads files modified since the last
sweep, the sessions pass only messages newer than the last seen row id.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from config import settings
from core import notices
from db import models as db

logger = logging.getLogger("pernix.dream.secrets")

_WS_MTIME_KEY = "dream_secret_ws_mtime"
_MSG_ROWID_KEY = "dream_secret_msg_rowid"
_MAX_FILE_BYTES = 1_000_000
_MAX_REPORTED = 40
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", ".kernels"}
_TEXT_SUFFIXES = {
    ".md", ".txt", ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".env", ".sh", ".csv", ".html", ".xml", ".sql", ".log", "",
}  # fmt: skip


def mask_memory(store) -> list[str]:
    """Mask secrets in every memory file. Returns the files rewritten."""
    from core.memory.secrets import find_secrets, mask_secrets

    changed: list[str] = []
    for f in store.list_files():
        raw = store.read_file(f.name) or ""
        if not find_secrets(raw):
            continue
        if store.rewrite_file(f.name, mask_secrets):
            store._reindex_commit(f.name, store.read_file(f.name) or "")
            changed.append(f.name)
    return changed


def scan_workspace(root: str | Path, since_mtime: float) -> tuple[list[str], float]:
    """Relative paths of text files modified after `since_mtime` that hold a
    secret, and the newest mtime seen. Never rewrites anything."""
    from core.memory.secrets import find_secrets

    root = Path(root)
    hits: list[str] = []
    newest = since_mtime
    if not root.is_dir():
        return hits, newest
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() not in _TEXT_SUFFIXES:
                continue
            try:
                st = path.stat()
                if st.st_mtime <= since_mtime or st.st_size > _MAX_FILE_BYTES:
                    continue
                newest = max(newest, st.st_mtime)
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if find_secrets(text):
                hits.append(str(path.relative_to(root)))
    return hits, newest


def scan_sessions(after_rowid: int) -> tuple[list[str], int]:
    """Session ids whose messages (newer than `after_rowid`) hold a secret,
    and the highest row id seen. Never rewrites anything."""
    from core.memory.secrets import find_secrets
    from db.database import connect_sessions

    sessions: list[str] = []
    top = after_rowid
    with connect_sessions() as conn:
        rows = conn.execute(
            "SELECT id, session_id, content FROM messages WHERE id > ? ORDER BY id LIMIT 50000", (after_rowid,)
        ).fetchall()
    for r in rows:
        top = max(top, int(r["id"]))
        if r["session_id"] not in sessions and find_secrets(r["content"] or ""):
            sessions.append(r["session_id"])
    return sessions, top


def run_daily(store) -> dict:
    """The whole sweep. Returns counts; sends at most one notice."""
    masked = mask_memory(store) if store is not None else []
    if masked:
        logger.info("dream: masked secrets in %d memory file(s)", len(masked))

    since = float(db.get_snooze_state(_WS_MTIME_KEY) or 0)
    ws_hits, newest = scan_workspace(settings.workspace_dir, since)
    db.set_snooze_state(_WS_MTIME_KEY, str(newest or time.time()))

    after = int(db.get_snooze_state(_MSG_ROWID_KEY) or 0)
    sess_hits, top = scan_sessions(after)
    db.set_snooze_state(_MSG_ROWID_KEY, str(top))

    if ws_hits or sess_hits or masked:
        lines = []
        if masked:
            lines.append(f"Masked in memory ({len(masked)} file(s)): " + ", ".join(masked[:_MAX_REPORTED]))
        if ws_hits:
            lines.append(f"Workspace files with credential-shaped text ({len(ws_hits)}), not changed:")
            lines += [f"• {p}" for p in ws_hits[:_MAX_REPORTED]]
        if sess_hits:
            lines.append(f"Sessions whose messages hold credential-shaped text ({len(sess_hits)}), not changed:")
            lines += [f"• {s}" for s in sess_hits[:_MAX_REPORTED]]
        lines.append("Values are never shown here. Rotate any real credential and remove it by hand.")
        notices.notify(
            "dream.secrets_found",
            "Dream: credential-shaped text found",
            "\n".join(lines),
            link={"kind": "tab", "tab": "dream"},
        )
    return {"memory_masked": len(masked), "workspace": len(ws_hits), "sessions": len(sess_hits)}
