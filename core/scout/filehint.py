"""Pernix — large-file tip on tool results, decided by the local model.

Two stages. `observe` is the trigger: no model, no file read, only a few
stat() calls. It notices that a tool call named a large text file in the
session's workspace and records the access. When the access pattern is new
enough, `start` runs one small call on the local scout model as a background
task (`decide`): given the user's request, the file facts and how the file
was accessed, it returns no tip (the usual answer) or one tip sentence.
A tip is parked and `take_ready` attaches it to the NEXT tool result that
has no other hint, before that result is saved. Nothing touches the system
prompt, the tool list or a stored message.

A verdict belongs to one user turn: a new turn that touches the file again
gets a fresh decision. In the turn a file was written, its first accesses
are the assistant checking its own output and start no decision.

At most one delivered tip per file per session (scout_deliveries, channel
"hint", key file:<relpath>). Never a paid model, never the Backup model.
Behind scout_tool_hints_enabled.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from config import settings
from db import models as db

logger = logging.getLogger("pernix.scout.filehint")

# A cost floor, not the decision: it bounds how often the model is asked.
TRIGGER_MIN_BYTES = 64_000
_MAX_PER_FILE = 2
_MAX_PER_SESSION = 12
# A second decision on a file needs this many more accesses (or half the
# file returned) after a "none".
_RETRY_ACCESSES = 4
_READY_TTL_S = 15 * 60
_MAX_SESSIONS = 200
_DECIDE_TIMEOUT_S = 20.0
# Quality over speed: wait for a stream like the memory gate does.
_SLOT_WAIT_S = 5.0
_LINE_CHARS = 160
_REQUEST_CHARS = 600
_EXACT_COUNT_BYTES = 8 * 1024 * 1024
_MAX_BASH_TOKENS = 16
# In the turn a file was written, a decision waits for this many accesses:
# the first ones are checks of the assistant's own output.
_CREATED_TURN_ACCESSES = 3
# A heredoc body is script text, not a list of files the command reads.
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2[ \t]*(?=\n|$)", re.DOTALL)

_WRITERS = frozenset({"file_write", "file_edit", "multiedit", "rlm_process"})
_LISTINGS = frozenset({"glob"})
_BINARY_EXT = frozenset(
    ".png .jpg .jpeg .gif .webp .bmp .ico .tif .tiff .svgz .heic "
    ".zip .gz .tgz .bz2 .xz .zst .7z .rar .tar "
    ".mp3 .mp4 .m4a .wav .flac .ogg .mov .avi .mkv .webm "
    ".sqlite .sqlite3 .db .parquet .feather .arrow .npy .npz .pkl .pickle "
    ".pdf .doc .docx .xls .xlsx .ppt .pptx .odt .ods "
    ".so .o .a .dll .dylib .exe .bin .pyc .class .jar .wasm".split()
)

SYSTEM_PROMPT_HEAD = (
    "You watch an assistant work with a large file and decide whether one short tip would save it time or "
    "context. You see the user's request, facts about the file, and how the assistant has accessed it so far. "
    "The assistant is skilled with every way listed below; it does not need commands written for it.\n\n"
    "Ways to work with a large file:\n"
    "- Shell search and aggregation (grep, awk, sort, uniq, wc, jq, head, tail): right for finding specific "
    "lines, counting, filtering, extracting fields or checking a known pattern. Fast and exact.\n"
    "- A window (file_read with offset and limit): right for one known region.\n"
    "- Reading it whole: only when it fits comfortably (under about 40,000 tokens) and the whole text is needed.\n"
    "- A script (python): right for structured data (CSV, JSON, tables) that needs computing over every row.\n"
)

_RLM_BULLET = (
    "- rlm_process (the big-document reader): reads the entire file in pieces with sub-model calls and returns "
    "one answer. Right when the request needs an understanding of the WHOLE content (summarize it, explain what "
    "happened, find themes or anomalies nobody named in advance, answer questions across the document) and the "
    "file is too large to read whole. Takes minutes. Wrong for keyword lookups, counts, or data a script can "
    "parse.\n"
)

SYSTEM_PROMPT_TAIL = (
    "\nA tip exists only to move the assistant to a DIFFERENT way from this list than the one it is using or "
    'about to use. Answer "none" when:\n'
    "- the way it is using fits the request, or its first step (a size check, a head, one grep) is a sensible "
    "start toward a way that fits. Never tip to confirm, refine or speed up what it is already doing;\n"
    "- the file is incidental to the request;\n"
    "- you are unsure.\n"
    'Most of the time the right answer is "none".\n\n'
    'Reply ONLY JSON: {"action": "none"|"tip", "tip": "<one sentence, at most 35 words, naming the way to '
    'switch to and why; no commands; empty for none>", "why": "<=15 words"}'
)


def system_prompt(rlm: str) -> str:
    """rlm: "" (not reachable), "direct", or "use_tool"."""
    if not rlm:
        return SYSTEM_PROMPT_HEAD + SYSTEM_PROMPT_TAIL
    bullet = _RLM_BULLET
    if rlm == "use_tool":
        bullet = bullet.replace("rlm_process (the big-document reader)", "rlm_process (call it through use_tool)")
    return SYSTEM_PROMPT_HEAD + bullet + SYSTEM_PROMPT_TAIL


@dataclass
class FileState:
    path: Path
    rel: str
    size: int
    accesses: deque = field(default_factory=lambda: deque(maxlen=6))
    count: int = 0
    chars: int = 0
    decisions: int = 0
    verdict: str = ""
    count_at_verdict: int = 0
    chars_at_verdict: int = 0
    rlm_pointed: bool = False
    # decisions, verdict and the *_at_verdict marks are per user turn.
    turn_id: int | None = None
    turn_count: int = 0
    # The turn in which the file was seen freshly written, if any.
    written_turn: int | None = None
    written: bool = False


@dataclass
class Request:
    session_id: str
    path: Path
    rel: str
    others: int = 0


@dataclass
class _Session:
    files: dict = field(default_factory=dict)
    inflight: asyncio.Task | None = None
    ready: list = field(default_factory=list)  # (key, path, rel, line, at)
    decisions: int = 0
    delivered: set = field(default_factory=set)
    turn_id: int | None = None
    turn_started: float | None = None


_sessions: OrderedDict[str, _Session] = OrderedDict()
_lock = threading.Lock()


def _enabled() -> bool:
    return bool(getattr(settings, "scout_tool_hints_enabled", True))


def _state(session_id: str) -> _Session:
    st = _sessions.get(session_id)
    if st is None:
        st = _sessions[session_id] = _Session()
        while len(_sessions) > _MAX_SESSIONS:
            _sessions.popitem(last=False)
    else:
        _sessions.move_to_end(session_id)
    return st


def drop_session(session_id: str) -> None:
    """Forget a session's tracker (it left memory)."""
    with _lock:
        st = _sessions.pop(session_id, None)
    if st and st.inflight is not None and not st.inflight.done():
        st.inflight.cancel()


def _turn_started(turn_user_msg_id: int | None) -> float | None:
    """When the turn's user message was saved (epoch seconds), else None."""
    try:
        row = db.get_message(int(turn_user_msg_id)) if turn_user_msg_id else None
        return datetime.fromisoformat(str(row["created_at"])).timestamp() if row else None
    except Exception:
        return None


def _key(rel: str) -> str:
    return f"file:{rel}"


def _rel(path: Path, roots: list[Path]) -> str:
    for root in roots:
        try:
            base = root.resolve()
            if path.is_relative_to(base):
                return str(path.relative_to(base))
        except (OSError, ValueError, RuntimeError):
            continue
    return path.name


def _db_delivered(session_id: str, rel: str) -> bool:
    return _key(rel) in db.scout_delivered_keys(session_id, ("hint",))


def hint_delivered(session_id: str, path: Path, roots: list[Path]) -> bool:
    """Whether this file already got a tip in this session."""
    if not session_id:
        return False
    rel = _rel(path, roots)
    st = _sessions.get(session_id)
    if st is not None and _key(rel) in st.delivered:
        return True
    try:
        return _db_delivered(session_id, rel)
    except Exception:
        return False


def _candidates(tool: str, args: dict) -> list[str]:
    if tool in _WRITERS or tool in _LISTINGS:
        return []
    if tool == "bash":
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return []
        cmd = _HEREDOC_RE.sub(" ", cmd)
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        out: list[str] = []
        dirs: list[str] = []
        skip_next = False
        for i, t in enumerate(tokens):
            t = t.rstrip(";|&)")
            if skip_next:
                skip_next = False
                continue
            # `cd logs && grep x app.log`: later names are relative to logs/.
            if t == "cd" and i + 1 < len(tokens):
                d = tokens[i + 1].rstrip(";|&)")
                if d and not d.startswith("-") and d not in dirs:
                    dirs.append(d)
                skip_next = True
                continue
            if t in (">", ">>", "1>", "2>", "&>", "1>>", "2>>", "&>>"):
                skip_next = True
                continue
            if t.startswith((">", "1>", "2>", "&>")):
                continue
            if t and not t.startswith("-") and ("." in t or "/" in t):
                out.append(t)
            if len(out) >= _MAX_BASH_TOKENS:
                break
        return out + [f"{d.rstrip('/')}/{t}" for d in dirs for t in out if not t.startswith("/")]
    keys = ("path", "file") if tool in ("file_read", "grep") else ("path", "file", "source")
    return [v for v in (args.get(k) for k in keys) if isinstance(v, str) and v]


def _access_line(tool: str, args: dict, path_hint: str) -> str:
    if tool == "bash":
        line = str(args.get("command") or "")
    elif tool == "file_read":
        line = f"file_read offset={args.get('offset', 0)} limit={args.get('limit', 0)}"
    elif tool == "grep":
        line = f"grep pattern={args.get('pattern', '')}"
    else:
        line = f"{tool} {path_hint}"
    return " ".join(line.split())[:_LINE_CHARS]


def _is_text(path: Path) -> bool:
    if path.suffix.lower() in _BINARY_EXT:
        return False
    try:
        with open(path, "rb") as f:
            return b"\0" not in f.read(1024)
    except OSError:
        return False


def observe(
    session_id: str,
    tool: str,
    args: dict | None,
    content: str,
    roots: list[Path],
    *,
    failed: bool = False,
    turn_user_msg_id: int | None = None,
) -> Request | None:
    """Record a touch of a large workspace file; a Request when a decision
    should start. Stat-only, never raises."""
    if not session_id or not _enabled():
        return None
    try:
        from core.agent import _resolve_in_roots

        args = args if isinstance(args, dict) else {}
        found: dict[Path, tuple[str, int, float]] = {}
        for cand in _candidates(tool, args):
            p = _resolve_in_roots(cand, roots)
            if p is None or p in found:
                continue
            try:
                sr = p.stat()
            except OSError:
                continue
            if sr.st_size >= TRIGGER_MIN_BYTES and _is_text(p):
                found[p] = (cand, sr.st_size, sr.st_mtime)
        if not found:
            return None
        biggest = max(found, key=lambda p: found[p][1])
        chars = len(content or "")
        turn = turn_user_msg_id
        with _lock:
            new_turn = turn is not None and _state(session_id).turn_id != turn
        started = _turn_started(turn) if new_turn else None
        with _lock:
            st = _state(session_id)
            if new_turn:
                st.turn_id, st.turn_started = turn, started
            for p, (cand, size, mtime) in found.items():
                fs = st.files.get(p)
                if fs is None:
                    fs = st.files[p] = FileState(path=p, rel=_rel(p, roots), size=size)
                if turn is not None and fs.turn_id != turn:
                    # A new user turn: the earlier verdict was about another request.
                    fs.turn_id, fs.turn_count = turn, 0
                    fs.decisions, fs.verdict = 0, ""
                    fs.count_at_verdict, fs.chars_at_verdict = fs.count, fs.chars
                if turn is not None and st.turn_started is not None and mtime >= st.turn_started:
                    fs.written_turn, fs.written = turn, True
                fs.turn_count += 1
                fs.size = size
                fs.count += 1
                fs.chars += chars
                fs.accesses.append((tool, _access_line(tool, args, cand)))
                if "rlm_process" in (content or ""):
                    fs.rlm_pointed = True
            fs = st.files[biggest]
            if failed or (st.inflight is not None and not st.inflight.done()):
                return None
            if st.decisions >= _MAX_PER_SESSION or fs.decisions >= _MAX_PER_FILE:
                return None
            if _key(fs.rel) in st.delivered:
                return None
            if turn is not None and fs.written_turn == turn and fs.turn_count < _CREATED_TURN_ACCESSES:
                return None
            if fs.decisions == 1:
                if fs.verdict != "none":
                    return None
                if fs.count - fs.count_at_verdict < _RETRY_ACCESSES and (fs.chars - fs.chars_at_verdict) * 2 < fs.size:
                    return None
            rel = fs.rel
        if _db_delivered(session_id, rel):
            return None
        return Request(session_id=session_id, path=biggest, rel=rel, others=len(found) - 1)
    except Exception as e:
        logger.debug("filehint observe failed for %s: %s", session_id, e)
        return None


# ── decision ───────────────────────────────────────────────────────────


def rlm_reach(active_tools: list[str] | None) -> str:
    """ "direct", "use_tool" or "" for whether this session can call rlm_process."""
    try:
        if not getattr(settings, "rlm_enabled", False):
            return ""
        from core.tools.registry import get_registry

        reg = get_registry()
        if not reg.exists("rlm_process") or reg.is_disabled("rlm_process"):
            return ""
    except Exception:
        return ""
    tools = set(active_tools or [])
    if "rlm_process" in tools:
        return "direct"
    return "use_tool" if "use_tool" in tools else ""


def _human_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / 1024:.0f} KB"


def _tokens(size: int) -> str:
    n = size // 4
    return f"{n:,}" if n < 1000 else f"{round(n, -3):,}"


def _age(mtime: float) -> str:
    s = max(0, time.time() - mtime)
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return f"{int(s // 86400)} days ago"


def _file_facts(path: Path, size: int) -> tuple[str, list[str], float]:
    """(line count text, first 3 non-empty lines, mtime)."""
    lines_text = "? lines"
    try:
        with open(path, "rb") as f:
            if size <= _EXACT_COUNT_BYTES:
                n = 0
                while chunk := f.read(1 << 20):
                    n += chunk.count(b"\n")
                lines_text = f"{n:,} lines"
            else:
                head = f.read(65536)
                n = int(head.count(b"\n") * size / max(1, len(head)))
                lines_text = f"about {n:,} lines"
        with open(path, "rb") as f:
            head = f.read(1024).decode("utf-8", "replace")
        first = [ln.strip()[:_LINE_CHARS] for ln in head.splitlines() if ln.strip()][:3]
        mtime = path.stat().st_mtime
    except OSError:
        return lines_text, [], time.time()
    return lines_text, first, mtime


def _request_text(session_id: str, turn_user_msg_id: int | None) -> str:
    """The turn's user message, or the latest typed one when the turn was
    opened by a harness row."""
    import json

    from core.scout.runner import _HARNESS_MESSAGE_PREFIXES

    def typed(row: dict | None) -> bool:
        if not row or row.get("role") != "user" or not isinstance(row.get("content"), str):
            return False
        try:
            meta = json.loads(row.get("metadata") or "{}")
        except (TypeError, ValueError):
            meta = {}
        if isinstance(meta, dict) and (meta.get("injected") or meta.get("origin") == "harness"):
            return False
        return not row["content"].startswith(_HARNESS_MESSAGE_PREFIXES)

    row = db.get_message(int(turn_user_msg_id)) if turn_user_msg_id else None
    if not typed(row):
        row = next((m for m in reversed(db.get_messages(session_id, last=80)) if typed(m)), None)
    return " ".join(((row or {}).get("content") or "").split())[:_REQUEST_CHARS]


def build_input(req: Request, fs: FileState, request_text: str, rlm: str) -> str:
    lines_text, first, mtime = _file_facts(fs.path, fs.size)
    ext = fs.path.suffix or "(none)"
    out = [
        "USER REQUEST:",
        request_text or "(unknown)",
        "",
        f"FILE: {fs.rel}, {_human_size(fs.size)} (about {_tokens(fs.size)} tokens), {lines_text}, {ext}, "
        f"modified {_age(mtime)}",
    ]
    if req.others:
        out.append(f"(this call also named {req.others} other large file(s))")
    if first:
        out.append("First lines:")
        out += [f"  {ln}" for ln in first]
    out.append(
        f"ACCESS SO FAR ({fs.count} call{'' if fs.count == 1 else 's'}, {fs.chars:,} of {fs.size:,} chars returned):"
    )
    out += [
        f"  {i}. {tool}: {line}" if tool == "bash" else f"  {i}. {line}"
        for i, (tool, line) in enumerate(fs.accesses, 1)
    ]
    if fs.written:
        when = (
            "during this turn"
            if fs.written_turn is not None and fs.written_turn == fs.turn_id
            else "in an earlier turn"
        )
        out.append(f"This file was written {when} of this session, most likely by the assistant itself.")
    if rlm and fs.rlm_pointed:
        out.append("A truncation notice on an earlier result already named rlm_process.")
    return "\n".join(out)


def parse_reply(text: str, rlm: str) -> dict | None:
    """{action, tip, why}, or None when the reply is unusable."""
    from core.scout.gate import first_json_object

    obj = first_json_object(text)
    if obj is None:
        return None
    action = str(obj.get("action") or "").strip().lower()
    tip = " ".join(str(obj.get("tip") or "").split())[:300]
    why = " ".join(str(obj.get("why") or "").split())[:200]
    if action not in ("none", "tip") or (action == "tip" and not tip):
        return None
    if action == "none":
        tip = ""
    elif not rlm and "rlm_process" in tip:
        return {"action": "none", "tip": "", "why": "tip named an unreachable tool"}
    return {"action": action, "tip": tip, "why": why}


async def decide(req: Request, turn_user_msg_id: int | None, active_tools: list[str] | None) -> dict:
    """One decision for one file. Never raises; returns the logged row."""
    from core.llm import reasoning as reasoning_mod
    from core.llm.client import get_llm_client
    from core.llm.router import no_backup
    from core.scout.gate import _wait_for_slot

    sid = req.session_id
    row: dict = {"action": "none", "status": "error", "why": ""}
    started = time.monotonic()
    fs: FileState | None = None
    try:
        with _lock:
            fs = _state(sid).files.get(req.path)
        if fs is None:
            row["status"] = "dropped"
            return row
        model = settings.background_model or settings.llm_model
        try:
            from core.llm import pricing

            if pricing.is_paid(model):
                row["status"] = "skipped: paid model"
                return row
        except Exception:
            row["status"] = "skipped: model unknown"
            return row
        client = get_llm_client()
        if not await _wait_for_slot(client, model, _SLOT_WAIT_S):
            row["status"] = "skipped: busy"
            return row
        with _lock:
            st = _state(sid)
            st.decisions += 1
            fs.decisions += 1
        rlm = rlm_reach(active_tools)
        request_text = await asyncio.to_thread(_request_text, sid, turn_user_msg_id)
        user_content = await asyncio.to_thread(build_input, req, fs, request_text, rlm)
        with reasoning_mod.call_effort("low"), no_backup():
            response = await asyncio.wait_for(
                client.chat(
                    messages=[
                        {"role": "system", "content": system_prompt(rlm)},
                        {"role": "user", "content": user_content},
                    ],
                    model=model,
                    max_tokens=800,
                    temperature=1.0,
                    session_id=sid,
                    usage_source="scout_file_hint",
                ),
                timeout=_DECIDE_TIMEOUT_S,
            )
        parsed = parse_reply(getattr(response, "content", "") or "", rlm)
        if parsed is None:
            row["status"] = "parse_error"
        else:
            row.update(parsed, status="ok")
        if row["action"] == "tip":
            line = f"[harness hint] {fs.rel} ({_human_size(fs.size)}): {row['tip']}"
            with _lock:
                _state(sid).ready.append((_key(fs.rel), fs.path, fs.rel, line, time.monotonic(), turn_user_msg_id))
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        row["status"] = "timeout"
    except Exception as e:
        logger.debug("filehint decision failed for %s: %s", sid, e)
        row["status"] = f"error: {type(e).__name__}"
    finally:
        if fs is not None and row["status"] not in ("dropped",) and not row["status"].startswith("skipped"):
            with _lock:
                fs.verdict = row["action"]
                fs.count_at_verdict = fs.count
                fs.chars_at_verdict = fs.chars
        row["latency_ms"] = int((time.monotonic() - started) * 1000)
        logger.info(
            "scout.filehint session=%s file=%s size=%s action=%s status=%s latency_ms=%s why=%r",
            sid[:12],
            req.rel,
            fs.size if fs else "",
            row["action"],
            row["status"],
            row["latency_ms"],
            row.get("why", ""),
        )
    return row


def start(req: Request, turn_user_msg_id: int | None, active_tools: list[str] | None) -> asyncio.Task | None:
    """Start the decision in the background; the task is kept on the tracker."""
    try:
        task = asyncio.get_running_loop().create_task(decide(req, turn_user_msg_id, list(active_tools or [])))
    except RuntimeError:
        return None
    with _lock:
        _state(req.session_id).inflight = task
    return task


def take_ready(session_id: str, turn_user_msg_id: int | None = None) -> str:
    """A parked tip for this session's next tool result, logged as delivered;
    else "". Never raises."""
    if not session_id or not _enabled():
        return ""
    try:
        with _lock:
            st = _sessions.get(session_id)
            if st is None or not st.ready:
                return ""
            now = time.monotonic()
            picked = None
            while st.ready:
                key, path, rel, line, at, tip_turn = st.ready.pop(0)
                # A tip is about this turn's work: never carry it into a later
                # turn, which may be on another topic.
                stale_turn = tip_turn is not None and turn_user_msg_id is not None and tip_turn != turn_user_msg_id
                if stale_turn or now - at > _READY_TTL_S or key in st.delivered:
                    continue
                try:
                    if path.stat().st_size < TRIGGER_MIN_BYTES:
                        continue
                except OSError:
                    continue
                st.delivered.add(key)
                picked = (key, line)
                break
        if picked is None:
            return ""
        key, line = picked
        from core.scout.hints import _log

        _log(session_id, turn_user_msg_id, key, line)
        logger.info("scout.filehint delivered session=%s key=%s", session_id[:12], key)
        return line
    except Exception as e:
        logger.debug("filehint take_ready failed for %s: %s", session_id, e)
        return ""
