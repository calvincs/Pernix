"""Pernix — large-file tip on tool results, decided by the local model.

Two stages. `observe` is the trigger: no model, no file read, only a few
stat() calls. It notices that a tool call named a large text file in the
session's workspace and records the access. When the access pattern is new
enough, `start` runs one small call on the local scout model as a background
task (`decide`): given the user's request, the file facts, how the file was
accessed and the last verdicts on it, it returns no tip (the usual answer) or
one tip sentence. A tip is parked and `take_ready` attaches it to the NEXT
tool result of the same turn that has no other hint, before that result is
saved. Nothing touches the system prompt, the tool list or a stored message.

A verdict belongs to one user turn. A decision is asked again only on new
evidence: its signature (file, size, mtime, request, access way) differs from
a stored "none". A file gets at most one tip per turn, and a tip in a later
turn only when the signature changed. Model calls draw on a refilling
per-session budget, run one at a time process-wide, and only while a spare
stream is free. Every decision, skip and delivery is a scout_file_verdicts
row; the tracker is rebuilt from those rows when a session comes back into
memory. Never a paid model, never the Backup model. Behind
scout_tool_hints_enabled.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shlex
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from db import models as db

logger = logging.getLogger("pernix.scout.filehint")

# A cost floor, not the decision: it bounds how often the model is asked.
TRIGGER_MIN_BYTES = 64_000
# Decisions per file per turn; a second one needs a new pattern after "none".
_MAX_PER_FILE = 2
# A second decision on a file needs this many more accesses (or half the
# file returned) after a "none".
_RETRY_ACCESSES = 4
_READY_TTL_S = 15 * 60
_MAX_SESSIONS = 200
_MAX_FILES = 200
_DECIDE_TIMEOUT_S = 20.0
# Quality over speed: wait for a stream like the memory gate does.
_SLOT_WAIT_S = 5.0
# A decision runs only while another stream stays free for the main work.
_MIN_FREE_STREAMS = 2
# Model calls process-wide.
_MAX_GLOBAL_INFLIGHT = 1
# Per-session budget of model calls: refills by one per typed user turn or
# per _REFILL_S seconds, up to _BUDGET_MAX.
_BUDGET_MAX = 6.0
_REFILL_S = 600.0
# After a busy skip the session waits, doubling up to the max.
_COOLOFF_MIN_S = 30.0
_COOLOFF_MAX_S = 300.0
_PRIOR_VERDICTS = 3
_LINE_CHARS = 160
_REQUEST_CHARS = 600
_EXACT_COUNT_BYTES = 8 * 1024 * 1024
_MAX_BASH_TOKENS = 16
# In the turn a file was written, a decision waits for this many accesses:
# the first ones are checks of the assistant's own output.
_CREATED_TURN_ACCESSES = 3
# A heredoc body is script text, not a list of files the command reads.
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2[ \t]*(?=\n|$)", re.DOTALL)
_QUOTED_RE = re.compile(r"""(['"])([^'"\n]{1,300})\1""")
_PY_RE = re.compile(r"\bpython[0-9.]*\b")

_WRITERS = frozenset({"file_write", "file_edit", "multiedit"})
_LISTINGS = frozenset({"glob"})
# Recorded as an access way (so a followed tip shows), never a decision.
_NO_DECIDE = frozenset({"rlm_process", "repl", "python"})
# Access ways; a reply's "way" is one of these, "none" or "unknown".
WAYS = ("shell", "window", "whole", "script", "rlm")
_MODEL_CALL_STATUSES = ("ok", "parse_error", "timeout")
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
    "Earlier verdicts on this file, when listed, are context: repeat a tip that was not followed only when the "
    "new evidence makes it clearly right.\n"
    'Most of the time the right answer is "none".\n\n'
    'Reply ONLY JSON: {"action": "none"|"tip", "tip": "<one sentence, at most 35 words, naming the way to '
    'switch to and why; no commands; empty for none>", "way": WAYS_ENUM, "why": "<=15 words"}'
)


def _ways(rlm: str) -> tuple[str, ...]:
    return WAYS if rlm else WAYS[:-1]


def system_prompt(rlm: str) -> str:
    """rlm: "" (not reachable), "direct", or "use_tool"."""
    enum = "|".join(f'"{w}"' for w in (*_ways(rlm), "none"))
    tail = SYSTEM_PROMPT_TAIL.replace("WAYS_ENUM", enum + ' (the way the tip moves to; "none" for none)')
    if not rlm:
        return SYSTEM_PROMPT_HEAD + tail
    bullet = _RLM_BULLET
    if rlm == "use_tool":
        bullet = bullet.replace("rlm_process (the big-document reader)", "rlm_process (call it through use_tool)")
    return SYSTEM_PROMPT_HEAD + bullet + tail


@dataclass
class FileState:
    path: Path
    rel: str
    size: int
    mtime: float = 0.0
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
    # The latest access way, and (way, chars) of every access this turn.
    way: str = ""
    turn_log: list = field(default_factory=list)
    # This turn's verdict rows awaiting close_turn: dicts with row_id, mark
    # (turn_log index the post-accesses count from), way, decided_way,
    # delivered.
    pending: list = field(default_factory=list)
    # The last verdicts on this file: dicts with turn, action, why, followed.
    prior: deque = field(default_factory=lambda: deque(maxlen=_PRIOR_VERDICTS))
    line_count: int | None = None


@dataclass
class Request:
    session_id: str
    path: Path
    rel: str
    others: int = 0
    signature: str = ""
    way: str = ""


@dataclass
class _Session:
    files: OrderedDict = field(default_factory=OrderedDict)
    inflight: asyncio.Task | None = None
    ready: list = field(default_factory=list)  # dicts, see decide
    decisions: int = 0
    # key -> (turn, signature) of the last delivered tip for that file.
    delivered: dict = field(default_factory=dict)
    turn_id: int | None = None
    turn_started: float | None = None
    request_text: str = ""
    request_hash: str = ""
    # Signatures whose verdict was "none": the same evidence asks no model.
    none_sigs: set = field(default_factory=set)
    tokens: float = _BUDGET_MAX
    refilled_at: float = field(default_factory=time.time)
    cooloff_s: float = 0.0
    cooloff_until: float = 0.0
    # (rel, turn, status) of skip rows already written: one row each.
    skip_logged: set = field(default_factory=set)
    prior_by_rel: dict = field(default_factory=dict)
    hydrated: bool = False


_sessions: OrderedDict[str, _Session] = OrderedDict()
_lock = threading.Lock()
_global_inflight = 0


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


def _hash(text: str, n: int = 16) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()[:n]


def signature(path: Path, size: int, mtime: float, request_hash: str, way: str) -> str:
    """The evidence a verdict was made on: file, size, mtime, request, way."""
    return _hash(f"{path}|{size}|{int(mtime * 1000)}|{request_hash}|{way}")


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


def _may_log(session_id: str) -> bool:
    try:
        from core import incognito

        return not incognito.is_incognito(session_id)
    except Exception:
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _candidates(tool: str, args: dict) -> list[str]:
    if tool in _WRITERS or tool in _LISTINGS:
        return []
    if tool == "rlm_process":
        src = args.get("source")
        srcs = src if isinstance(src, list) else [src]
        return [v for v in srcs if isinstance(v, str) and v and "\n" not in v][:_MAX_BASH_TOKENS]
    if tool in ("repl", "python"):
        code = args.get("code")
        if not isinstance(code, str):
            return []
        return [m.group(2) for m in _QUOTED_RE.finditer(code) if "." in m.group(2) or "/" in m.group(2)][
            :_MAX_BASH_TOKENS
        ]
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


def access_way(tool: str, args: dict) -> str:
    """The way class of one access: shell, window, whole, script, rlm, other."""
    if tool == "bash":
        return "script" if _PY_RE.search(str(args.get("command") or "")) else "shell"
    if tool == "file_read":
        return "window" if args.get("limit") or args.get("offset") else "whole"
    if tool == "grep":
        return "shell"
    if tool == "rlm_process":
        return "rlm"
    if tool in ("repl", "python"):
        return "script"
    return "other"


def _access_line(tool: str, args: dict, path_hint: str) -> str:
    if tool == "bash":
        line = str(args.get("command") or "")
    elif tool == "file_read":
        line = f"file_read offset={args.get('offset', 0)} limit={args.get('limit', 0)}"
    elif tool == "grep":
        line = f"grep pattern={args.get('pattern', '')}"
    elif tool in ("repl", "python"):
        line = f"{tool}: {args.get('code', '')}"
    elif tool == "rlm_process":
        line = f"rlm_process task={args.get('task', '')}"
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


# ── persistence ────────────────────────────────────────────────────────


def _row_facts(st: _Session, fs: FileState, turn: int | None, sig: str, way: str) -> dict:
    return {
        "turn_user_msg_id": turn,
        "rel_path": fs.rel,
        "size_bytes": fs.size,
        "mtime": fs.mtime,
        "line_count": fs.line_count,
        "ext": fs.path.suffix or "",
        "written_this_turn": 1 if (turn is not None and fs.written_turn == turn) else 0,
        "access_count": fs.count,
        "chars_returned": fs.chars,
        "access_lines": [line for _, line in fs.accesses],
        "signature": sig,
        "way": way,
    }


def _write_row(session_id: str, row: dict) -> int | None:
    if not _may_log(session_id):
        return None
    return db.log_scout_file_verdict(session_id, row)


def _ts(text) -> float | None:
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def _load_saved(session_id: str) -> dict:
    """What the tracker keeps, rebuilt from the session's verdict rows. A tip
    still parked when the process stopped is stamped dropped (restart)."""
    out: dict = {"none_sigs": set(), "delivered": {}, "skips": set(), "prior": {}, "tokens": _BUDGET_MAX}
    try:
        rows = db.scout_file_verdict_rows(session_id)
    except Exception:
        return out
    tokens, at = _BUDGET_MAX, None
    for r in rows:
        status, action, rel = r.get("status") or "", r.get("action") or "", r.get("rel_path") or ""
        turn = r.get("turn_user_msg_id")
        if status.startswith("skipped"):
            out["skips"].add((rel, turn, status))
            continue
        if status in ("ok", "cached") and action == "none" and r.get("signature"):
            out["none_sigs"].add(r["signature"])
        if r.get("delivered_at"):
            out["delivered"][_key(rel)] = (turn, r.get("signature") or "")
        elif action == "tip" and status == "ok" and not r.get("dropped_reason"):
            db.update_scout_file_verdict(r["id"], dropped_reason="restart")
        if status in ("ok", "cached"):
            out["prior"].setdefault(rel, deque(maxlen=_PRIOR_VERDICTS)).append(
                {"turn": turn, "action": action, "why": r.get("why") or "", "followed": r.get("followed")}
            )
        if status in _MODEL_CALL_STATUSES or status.startswith("error"):
            t = _ts(r.get("created_at"))
            if t is not None:
                if at is not None:
                    tokens = min(_BUDGET_MAX, tokens + (t - at) / _REFILL_S)
                tokens, at = tokens - 1, t
    if at is not None:
        tokens = min(_BUDGET_MAX, tokens + max(0.0, time.time() - at) / _REFILL_S)
    out["tokens"] = tokens
    return out


def _apply_saved(st: _Session, saved: dict) -> None:
    st.none_sigs |= saved["none_sigs"]
    for k, v in saved["delivered"].items():
        st.delivered.setdefault(k, v)
    st.skip_logged |= saved["skips"]
    st.prior_by_rel.update(saved["prior"])
    st.tokens, st.refilled_at = min(st.tokens, saved["tokens"]), time.time()


def _refill(st: _Session, now: float) -> None:
    if now > st.refilled_at:
        st.tokens = min(_BUDGET_MAX, st.tokens + (now - st.refilled_at) / _REFILL_S)
    st.refilled_at = now


def _skip(st: _Session, fs: FileState, turn, sig: str, way: str, status: str, rows: list) -> None:
    """Queue one skip row per file, turn and status (caller holds _lock)."""
    mark = (fs.rel, turn, status)
    if mark in st.skip_logged:
        return
    st.skip_logged.add(mark)
    rows.append({**_row_facts(st, fs, turn, sig, way), "status": status, "action": "none"})


# ── trigger ────────────────────────────────────────────────────────────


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
    should start. Stat-only plus small row writes, never raises."""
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
        way = access_way(tool, args)
        with _lock:
            st0 = _sessions.get(session_id)
            missing = st0 is None or not st0.hydrated
            new_turn = turn is not None and (st0 is None or st0.turn_id != turn)
        saved = _load_saved(session_id) if missing else None
        started = _turn_started(turn) if new_turn else None
        req_text, typed = _request(session_id, turn) if new_turn else ("", False)
        rows: list[dict] = []
        settled: list[tuple[int | None, dict]] = []
        out: Request | None = None
        with _lock:
            st = _state(session_id)
            if saved is not None and not st.hydrated:
                _apply_saved(st, saved)
            st.hydrated = True
            now = time.time()
            _refill(st, now)
            if new_turn and st.turn_id != turn:
                st.turn_id, st.turn_started = turn, started
                st.request_text, st.request_hash = req_text, _hash(req_text)
                if typed:
                    st.tokens = min(_BUDGET_MAX, st.tokens + 1)
            for p, (cand, size, mtime) in found.items():
                fs = st.files.get(p)
                if fs is None:
                    fs = st.files[p] = FileState(path=p, rel=_rel(p, roots), size=size)
                    fs.prior.extend(st.prior_by_rel.get(fs.rel, ()))
                    while len(st.files) > _MAX_FILES:
                        st.files.popitem(last=False)
                else:
                    st.files.move_to_end(p)
                if turn is not None and fs.turn_id != turn:
                    # A new user turn: the earlier verdict was about another request.
                    fs.turn_id, fs.turn_count = turn, 0
                    fs.decisions, fs.verdict = 0, ""
                    fs.count_at_verdict, fs.chars_at_verdict = fs.count, fs.chars
                    settled.extend(_settle(fs))
                    fs.turn_log = []
                if turn is not None and st.turn_started is not None and mtime >= st.turn_started:
                    fs.written_turn, fs.written = turn, True
                fs.turn_count += 1
                fs.size, fs.mtime, fs.way = size, mtime, way
                fs.count += 1
                fs.chars += chars
                fs.turn_log.append((way, chars))
                fs.accesses.append((tool, _access_line(tool, args, cand)))
                if "rlm_process" in (content or ""):
                    fs.rlm_pointed = True
            fs = st.files.get(biggest)
            out = None if fs is None else _gate(st, fs, tool, failed, turn, way, now, rows)
            if out is not None:
                out.session_id, out.others = session_id, len(found) - 1
        for row in rows:
            _write_row(session_id, row)
        for row_id, fields in settled:
            db.update_scout_file_verdict(row_id, **fields)
        return out
    except Exception as e:
        logger.debug("filehint observe failed for %s: %s", session_id, e)
        return None


def _busy_globally() -> bool:
    """A decision is running or scheduled in any session (caller holds _lock)."""
    if _global_inflight >= _MAX_GLOBAL_INFLIGHT:
        return True
    return any(s.inflight is not None and not s.inflight.done() for s in _sessions.values())


def _gate(st: _Session, fs: FileState, tool, failed, turn, way, now, rows: list) -> Request | None:
    """Whether this touch starts a decision (caller holds _lock)."""
    if tool in _NO_DECIDE or failed or turn is None:
        return None
    if st.inflight is not None and not st.inflight.done():
        return None
    if fs.decisions >= _MAX_PER_FILE:
        return None
    key = _key(fs.rel)
    last = st.delivered.get(key)
    if last is not None and last[0] == turn:
        return None  # at most one tip per file per turn
    if fs.written_turn == turn and fs.turn_count < _CREATED_TURN_ACCESSES:
        return None
    if fs.decisions == 1:
        if fs.verdict != "none":
            return None
        if fs.count - fs.count_at_verdict < _RETRY_ACCESSES and (fs.chars - fs.chars_at_verdict) * 2 < fs.size:
            return None
    sig = signature(fs.path, fs.size, fs.mtime, st.request_hash, way)
    if last is not None and last[1] == sig:
        return None  # a tip on this exact evidence was already shown
    if sig in st.none_sigs:
        fs.decisions += 1
        fs.verdict = "none"
        fs.count_at_verdict, fs.chars_at_verdict = fs.count, fs.chars
        rows.append({**_row_facts(st, fs, turn, sig, way), "status": "cached", "action": "none", "latency_ms": 0})
        logger.info("scout.filehint file=%s status=cached", fs.rel)
        return None
    if now < st.cooloff_until:
        return None
    if _busy_globally():
        _skip(st, fs, turn, sig, way, "skipped: busy", rows)
        return None
    if st.tokens < 1:
        _skip(st, fs, turn, sig, way, "skipped: budget", rows)
        return None
    return Request(session_id="", path=fs.path, rel=fs.rel, signature=sig, way=way)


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


def _file_facts(path: Path, size: int) -> tuple[str, list[str], float, int | None]:
    """(line count text, first 3 non-empty lines, mtime, line count)."""
    lines_text, n = "? lines", None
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
        return lines_text, [], time.time(), n
    return lines_text, first, mtime, n


def _request(session_id: str, turn_user_msg_id: int | None) -> tuple[str, bool]:
    """(request text, whether the turn row itself was typed by the user).
    The text is the turn's user message, or the latest typed one when the
    turn was opened by a harness row."""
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

    try:
        row = db.get_message(int(turn_user_msg_id)) if turn_user_msg_id else None
        own = typed(row)
        if not own:
            row = next((m for m in reversed(db.get_messages(session_id, last=80)) if typed(m)), None)
        return " ".join(((row or {}).get("content") or "").split())[:_REQUEST_CHARS], own
    except Exception:
        return "", False


def _request_text(session_id: str, turn_user_msg_id: int | None) -> str:
    return _request(session_id, turn_user_msg_id)[0]


def _prior_lines(fs: FileState) -> list[str]:
    out = []
    for p in list(fs.prior)[-_PRIOR_VERDICTS:]:
        when = "this turn" if p.get("turn") is not None and p.get("turn") == fs.turn_id else "an earlier turn"
        line = f"  - {when}: {p.get('action') or '?'}"
        if p.get("why"):
            line += f" ({p['why']})"
        if p.get("action") == "tip":
            f = p.get("followed")
            line += ", followed: " + ("unknown" if f is None else "yes" if f else "no")
        out.append(line)
    return ["EARLIER VERDICTS ON THIS FILE:", *out] if out else []


def build_input(req: Request, fs: FileState, request_text: str, rlm: str) -> str:
    lines_text, first, mtime, n = _file_facts(fs.path, fs.size)
    fs.line_count = n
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
    out += _prior_lines(fs)
    return "\n".join(out)


def parse_reply(text: str, rlm: str) -> dict | None:
    """{action, tip, way, why}, or None when the reply is unusable. A missing
    or unknown way is "unknown", not a parse error."""
    from core.scout.gate import first_json_object

    obj = first_json_object(text)
    if obj is None:
        return None
    action = str(obj.get("action") or "").strip().lower()
    tip = " ".join(str(obj.get("tip") or "").split())[:300]
    why = " ".join(str(obj.get("why") or "").split())[:200]
    way = str(obj.get("way") or "").strip().lower()
    way = "rlm" if way == "rlm_process" else way
    if way not in (*_ways(rlm), "none"):
        way = "unknown"
    if action not in ("none", "tip") or (action == "tip" and not tip):
        return None
    if action == "none":
        tip = ""
    elif not rlm and "rlm_process" in tip:
        return {"action": "none", "tip": "", "way": "unknown", "why": "tip named an unreachable tool"}
    return {"action": action, "tip": tip, "way": way, "why": why}


def _free_streams(client, model: str) -> bool:
    slots = getattr(client, "available_slots", None)
    if callable(slots):
        return slots(model) >= _MIN_FREE_STREAMS
    return bool(client.has_capacity(model))


async def _wait_for_spare(client, model: str, wait_s: float) -> bool:
    from core.scout.gate import _SLOT_POLL_S

    deadline = time.monotonic() + wait_s
    while True:
        try:
            if _free_streams(client, model):
                return True
        except Exception:
            return False
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_SLOT_POLL_S)


async def decide(req: Request, turn_user_msg_id: int | None, active_tools: list[str] | None) -> dict:
    """One decision for one file. Never raises; returns the logged row."""
    global _global_inflight
    from core.llm import reasoning as reasoning_mod
    from core.llm.client import get_llm_client
    from core.llm.router import no_backup

    sid = req.session_id
    row: dict = {"action": "none", "status": "error", "why": "", "way": "unknown", "tip": ""}
    started = time.monotonic()
    fs: FileState | None = None
    st: _Session | None = None
    acquired = False
    rlm = ""
    model = ""
    try:
        with _lock:
            st = _state(sid)
            fs = st.files.get(req.path)
            if fs is not None and _global_inflight < _MAX_GLOBAL_INFLIGHT:
                _global_inflight += 1
                acquired = True
        if fs is None:
            row["status"] = "dropped"
            return row
        if not acquired:
            row["status"] = "skipped: busy"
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
        t0 = time.monotonic()
        spare = await _wait_for_spare(client, model, _SLOT_WAIT_S)
        row["slot_wait_ms"] = int((time.monotonic() - t0) * 1000)
        if not spare:
            row["status"] = "skipped: busy"
            with _lock:
                st.cooloff_s = _COOLOFF_MIN_S if not st.cooloff_s else min(_COOLOFF_MAX_S, st.cooloff_s * 2)
                st.cooloff_until = time.time() + st.cooloff_s
            return row
        with _lock:
            st.decisions += 1
            fs.decisions += 1
            st.tokens -= 1
            request_text = st.request_text
        rlm = rlm_reach(active_tools)
        if not request_text:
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
            with _lock:
                st.cooloff_s, st.cooloff_until = 0.0, 0.0
    except asyncio.CancelledError:
        row["status"] = "cancelled"
        raise
    except asyncio.TimeoutError:
        row["status"] = "timeout"
    except Exception as e:
        logger.debug("filehint decision failed for %s: %s", sid, e)
        row["status"] = f"error: {type(e).__name__}"
    finally:
        row["latency_ms"] = int((time.monotonic() - started) * 1000)
        try:
            _finish(req, st, fs, row, turn_user_msg_id, rlm, model, acquired)
        except Exception as e:
            logger.debug("filehint finish failed for %s: %s", sid, e)
    return row


def _finish(req, st, fs, row, turn, rlm, model, acquired) -> None:
    """Release the slot, record the verdict, write its row, park a tip."""
    global _global_inflight
    sid = req.session_id
    status = row["status"]
    write = fs is not None and status != "dropped"
    with _lock:
        if acquired:
            _global_inflight -= 1
        if fs is not None and status not in ("dropped", "cancelled") and not status.startswith("skipped"):
            fs.verdict = row["action"]
            fs.count_at_verdict = fs.count
            fs.chars_at_verdict = fs.chars
            if status == "ok" and row["action"] == "none" and req.signature:
                st.none_sigs.add(req.signature)
            if status == "ok":
                fs.prior.append({"turn": turn, "action": row["action"], "why": row.get("why", ""), "followed": None})
                st.prior_by_rel[fs.rel] = deque(fs.prior, maxlen=_PRIOR_VERDICTS)
        if write and status.startswith("skipped"):
            mark = (fs.rel, turn, status)
            write = mark not in st.skip_logged
            st.skip_logged.add(mark)
        facts = _row_facts(st, fs, turn, req.signature, req.way) if write else {}
    row_id = None
    if write:
        full = {**facts, "rlm_reach": rlm, "model": model}
        full.update({k: row.get(k) for k in ("status", "action", "way", "tip", "why", "latency_ms", "slot_wait_ms")})
        row_id = _write_row(sid, full)
    row["id"] = row_id
    if fs is not None and status == "ok":
        with _lock:
            fs.pending.append(
                {
                    "row_id": row_id,
                    "turn": turn,
                    "mark": len(fs.turn_log),
                    "action": row["action"],
                    "way": row.get("way", "unknown"),
                    "decided_way": req.way,
                    "delivered": False,
                }
            )
            if row["action"] == "tip":
                st.ready.append(
                    {
                        "key": _key(fs.rel),
                        "path": fs.path,
                        "rel": fs.rel,
                        "line": f"[harness hint] {fs.rel} ({_human_size(fs.size)}): {row['tip']}",
                        "at": time.monotonic(),
                        "turn": turn,
                        "sig": req.signature,
                        "row_id": row_id,
                    }
                )
    logger.info(
        "scout.filehint session=%s file=%s size=%s action=%s way=%s status=%s latency_ms=%s why=%r",
        sid[:12],
        req.rel,
        fs.size if fs else "",
        row["action"],
        row.get("way"),
        status,
        row["latency_ms"],
        row.get("why", ""),
    )


def start(req: Request, turn_user_msg_id: int | None, active_tools: list[str] | None) -> asyncio.Task | None:
    """Start the decision in the background; the task is kept on the tracker.
    Never starts without a turn."""
    if turn_user_msg_id is None:
        return None
    try:
        task = asyncio.get_running_loop().create_task(decide(req, turn_user_msg_id, list(active_tools or [])))
    except RuntimeError:
        return None
    with _lock:
        _state(req.session_id).inflight = task
    return task


def take_ready(session_id: str, turn_user_msg_id: int | None = None) -> str:
    """A parked tip of THIS turn for this session's next tool result, logged
    as delivered; else "". Never raises."""
    if not session_id or not _enabled() or turn_user_msg_id is None:
        return ""
    try:
        drops: list[tuple[int | None, str]] = []
        picked = None
        with _lock:
            st = _sessions.get(session_id)
            if st is None or not st.ready:
                return ""
            now = time.monotonic()
            while st.ready:
                it = st.ready.pop(0)
                # A tip is about its own turn's work: never carry it into a
                # later turn, which may be on another topic.
                if it["turn"] is None or it["turn"] != turn_user_msg_id:
                    drops.append((it["row_id"], "stale_turn"))
                    continue
                if now - it["at"] > _READY_TTL_S:
                    drops.append((it["row_id"], "expired"))
                    continue
                last = st.delivered.get(it["key"])
                if last is not None and (last[0] == turn_user_msg_id or last[1] == it["sig"]):
                    drops.append((it["row_id"], "duplicate"))
                    continue
                try:
                    small = it["path"].stat().st_size < TRIGGER_MIN_BYTES
                except OSError:
                    small = True
                if small:
                    drops.append((it["row_id"], "shrank"))
                    continue
                st.delivered[it["key"]] = (turn_user_msg_id, it["sig"])
                fs = st.files.get(it["path"])
                if fs is not None:
                    for p in fs.pending:
                        if p["row_id"] == it["row_id"] and p["action"] == "tip":
                            p["mark"], p["delivered"] = len(fs.turn_log), True
                picked = it
                break
        for row_id, reason in drops:
            db.update_scout_file_verdict(row_id, dropped_reason=reason)
        if picked is None:
            return ""
        delivery_id = None
        if _may_log(session_id):
            delivery_id = db.log_scout_delivery(session_id, turn_user_msg_id, picked["key"], "hint", picked["line"])
        db.update_scout_file_verdict(picked["row_id"], delivered_at=_now_iso(), delivery_id=delivery_id)
        logger.info("scout.filehint delivered session=%s key=%s", session_id[:12], picked["key"])
        return picked["line"]
    except Exception as e:
        logger.debug("filehint take_ready failed for %s: %s", session_id, e)
        return ""


def _settle(fs: FileState) -> list[tuple[int | None, dict]]:
    """Outcome fields for every pending verdict on this file, and clear them
    (caller holds _lock). A tip never delivered has no outcome to record."""
    updates: list[tuple[int | None, dict]] = []
    for p in fs.pending:
        if p["action"] == "tip" and not p["delivered"]:
            continue
        post = fs.turn_log[p["mark"] :]
        fields = {"post_accesses": len(post), "post_chars": sum(c for _, c in post)}
        if p["action"] == "tip":
            ways = [w for w, _ in post]
            if p["way"] in WAYS:
                hit = p["way"] if p["way"] in ways else None
            else:
                hit = next((w for w in ways if w != p["decided_way"]), None)
            fields["followed"] = 1 if hit else 0
            fields["followed_way"] = hit
            for prior in fs.prior:
                if prior.get("turn") == p["turn"] and prior.get("action") == "tip":
                    prior["followed"] = fields["followed"]
        updates.append((p["row_id"], fields))
    fs.pending = []
    return updates


def close_turn(session_id: str, turn_user_msg_id: int | None = None) -> int:
    """At turn close: how the file was accessed after each verdict (after
    delivery for a tip), and whether a delivered tip was followed. Settles
    every pending verdict in the session, not only those of the closing id:
    a turn that waited on workers closes under a later message id than the
    one its verdicts were made in. Never raises; returns rows updated."""
    try:
        updates: list[tuple[int | None, dict]] = []
        with _lock:
            st = _sessions.get(session_id)
            if st is None:
                return 0
            for fs in st.files.values():
                updates.extend(_settle(fs))
        for row_id, fields in updates:
            db.update_scout_file_verdict(row_id, **fields)
        return len(updates)
    except Exception as e:
        logger.debug("filehint close_turn failed for %s: %s", session_id, e)
        return 0
