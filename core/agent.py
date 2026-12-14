"""Pernix — Agent core loop.

Handles: context assembly, tool loop with stuck detection,
streaming response, checkpoint building, continuation.
Phase 3: no scout yet — uses fallback (direct) approach.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Callable

from config import settings
from core.context.compaction import NOTHING_TO_SUMMARIZE, CompactionOutcome, compact_with_llm
from core.context.compiler import attach_cache_breakpoints, compile_context, normalize_for_openrouter
from core.context.local_times import local_time_note
from core.context.tokens import get_estimator
from core.llm import reasoning as reasoning_mod
from core.llm.budget import derive_max_output, derive_model_budget, ensure_model_known
from core.llm.client import get_llm_client
from core.llm.providers.salvage import salvage_tool_calls
from core.llm.router import OPENAI_FORMAT_PROVIDERS
from core.llm.semaphore import PRIORITY_ORCHESTRATOR, PRIORITY_WORKER
from core.llm.stream_ladder import stream_with_failover
from core.llm.types import REJECTED_CALL_KEY, extract_tool_call_fields, is_rejected_call
from core.tools.executor import execute_tool_round, is_command_failure
from core.tools.native import frozen_surface
from core.tools.registry import get_registry
from db import models as db
from sessions.state import AgentSession, turn_state

logger = logging.getLogger("pernix.agent")


# ---------------------------------------------------------------------------
# Stuck detection
# ---------------------------------------------------------------------------

_FILE_TOOLS = {"file_edit", "file_write", "file_read", "file_append"}
# Tools whose success changes what an identical follow-up call would do.
# bash is in here because it edits too: `sed -i`, `>` redirection and any
# script it runs mutate the workspace invisibly to the file tools (field
# case, session 3dc5a307d751 — a sed-based edit between two identical runs
# read as a tool cycle and drew a false "repeating tool calls" nudge).
# bash only counts as a mutation when its output changed, though: see
# StuckDetector.mark_success.
_MUTATING_TOOLS = frozenset({"file_write", "file_edit", "multiedit", "repl", "bash"})
# Tools where the same call is the normal way to make progress, so only the
# RESULT can say whether anything happened. bash: an identical rerun after an
# edit. terminal/browser: pressing <pgdn> or <enter> again, clicking Next
# again — the arguments repeat while the screen moves on. An identical call
# counts as a change when its result differs from the last time, and as a
# cycle when it does not (first live terminal run, 2026-11-18: a model paging
# through a reference pane was told "You are repeating tool calls (terminal)"
# and abandoned a working session).
# await_workers / check_workers: a partial wait returns early by design, so
# the next identical call is the expected follow-up (live check 2026-12-05:
# the second await_workers() after "[Partial: 1/2 done]" drew a false
# "You are repeating tool calls" note).
_OUTPUT_COMPARED_TOOLS = frozenset({"bash", "terminal", "browser", "await_workers", "check_workers"})

# Empirically-verified tool-name hallucinations with compatible argument schemas.
# Rewrite silently (logged) instead of burning a round on the difflib hint path.
_TOOL_ALIASES = {
    "get_worker_output": "get_worker_result",
    "worker_get": "get_worker_result",
    "wait_for_workers": "await_workers",
}


def _prior_turn_tool_names(session_id: str, lookback: int = 40) -> set[str]:
    """Return tool names the session has invoked in recent assistant turns.

    Used for the monotonic-allowlist check at turn start — if the agent
    already used a tool successfully, scout's next recommendation should not
    silently drop it from the schema.
    """
    names: set[str] = set()
    try:
        messages = db.get_messages(session_id, last=lookback)
    except Exception:
        return names
    for m in messages[-lookback:]:
        if m.get("role") != "assistant":
            continue
        tc_raw = m.get("tool_calls")
        if not tc_raw:
            continue
        try:
            tcs = json.loads(tc_raw) if isinstance(tc_raw, str) else tc_raw
        except (json.JSONDecodeError, TypeError):
            continue
        for tc in tcs if isinstance(tcs, list) else []:
            if not isinstance(tc, dict) or is_rejected_call(tc):
                continue
            name = tc.get("name") or tc.get("function", {}).get("name", "")
            if name:
                names.add(name)
    return names


_WEB_TOOLS = frozenset({"browse_web", "http_get", "search_web"})

# Identical calls allowed since anything last changed, counting the one being
# judged. A bash command's first run counts as a change, so in practice it runs
# three times and the fourth try is refused. Advice does not stop a repeating model: a transcript showing the same call
# and result several times teaches it to continue, and the 2026-10-31 replay
# of c021aa9b0c79 kept repeating whatever the notice said.
LOOP_BREAK_AT = 3

# Hard ceiling on the rounds one turn may spend, counted across every renewed
# window (`_rounds_spent`, not the window index). `max_tool_rounds` is only a
# checkpoint: a healthy window renews for as long as `_round_renewal_refusal`
# finds nothing against it, so this is what stops a loop the stuck detector
# cannot see (calls that differ every round). Read at call time so tests can
# patch it.
MAX_ROUNDS_PER_TURN = 5000

# A bash command that waits is a poll. Its answer can stay the same for a while
# without the agent being stuck.
_BASH_WAIT_RE = re.compile(r"\b(?:sleep|wait|watch|timeout)\b")

# Tool-result substrings that indicate "no useful info came back". Matched
# case-insensitively against the tool result body. Kept narrow on purpose so
# legitimate "404 documentation page" hits don't false-positive.
_LOW_INFO_RESULT_RE = re.compile(
    r"^\s*\(no output\)\s*$"
    r"|^No results found"
    r"|^\s*404:\s*Not Found"
    r"|Page not found"
    r"|Blocked: \S+ resolves to a private/internal address",
    re.IGNORECASE | re.MULTILINE,
)


_FALSIFIED_FIT_RE = re.compile(
    r"(?:\bno (?:match|formula|fit|clean pattern|linear (?:formula|pattern|fit))\b"
    r"|\bdoes not (?:fit|match|reproduce)\b"
    r"|\binconsistent\b"
    r"|\bFAIL(?:ED)?\b"
    r"|\b0 solutions\b"
    r"|\bnone (?:fit|match(?:ed)?)\b"
    r"|\bunsolved\b)",
    re.IGNORECASE,
)


def _is_poll_call(tc: dict, registry) -> bool:
    """True for a call whose repeat is waiting, not looping."""
    name = tc.get("name", "")
    if name == "bash":
        try:
            args = json.loads(tc.get("arguments") or "{}")
        except (ValueError, TypeError):
            return False
        cmd = args.get("command") if isinstance(args, dict) else None
        return bool(_BASH_WAIT_RE.search(cmd or ""))
    tool_def = registry.get(name) if hasattr(registry, "get") else None
    return tool_def is not None and not getattr(tool_def, "idempotent", True)


# Signal 12 counts a file only from this size up: the "~100K chars" rule the
# scout gives for rlm_process. Smaller files are cheap to read whole.
_GRIND_MIN_BYTES = 200_000


def _workspace_roots(session) -> list[Path]:
    """The session's space home, then the shared (or overridden) workspace."""

    roots: list[Path] = []
    home = getattr(session, "workspace_home", None)
    if home and not getattr(session, "workspace_override", None):
        roots.append(Path(home))
    try:
        override = getattr(session, "workspace_override", None)
        roots.append(Path(override) if override else Path(settings.workspace_dir))
    except (TypeError, ValueError):
        pass
    return roots


def _resolve_in_roots(path: str, roots: list[Path]) -> Path | None:
    """`path` as an existing regular file inside one of `roots`, else None.

    Relative paths are joined to each root in order; an absolute path must
    already sit inside a root. Never raises.
    """
    try:
        if not path or not isinstance(path, str):
            return None
        raw = Path(path).expanduser()
        for root in roots:
            try:
                base = root.resolve()
                cand = (raw if raw.is_absolute() else base / raw).resolve()
                if cand.is_relative_to(base) and cand.is_file():
                    return cand
            except (OSError, ValueError, RuntimeError):
                continue
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    return None


@dataclass
class StuckDetector:
    """Multi-signal stuck state detection (10 signals).

    Signals 1-7 are exact-args / structural — they catch tight loops where
    the agent re-issues the same call. Signals 8-10 are *semantic* — they
    catch the spiral mode where the agent issues many distinct calls (e.g.
    20 differently-worded search_web queries) that all return empty or
    bot-walled content. Without them, a search-spiral looks productive
    because every args hash is unique.
    """

    content_history: deque = field(default_factory=lambda: deque(maxlen=5))
    tool_call_history: deque = field(default_factory=lambda: deque(maxlen=10))
    # Monotonic counter bumped by every successful workspace mutation
    # (file_write/file_edit/multiedit/repl). Signal 2 compares against it:
    # an identical call is only a cycle when NOTHING changed in between —
    # "edit the script, rerun the same command" is iteration, not a loop
    # (field case c93232a0521b: 4 false 'repeating tool calls' nudges on an
    # edit→rerun solver workflow with zero failed calls).
    mutation_epoch: int = 0
    # bash args hash → hash of its last output. A bash call bumps the mutation
    # epoch only when its output differs from the last run of the same command.
    bash_outputs: dict = field(default_factory=dict)
    # Per-result observations: (tool_name, host_or_query_token, low_info_bool, body_size)
    # Bounded so a long turn doesn't grow it without limit.
    web_result_history: deque = field(default_factory=lambda: deque(maxlen=12))
    domain_hits: dict = field(default_factory=dict)  # hostname → count this turn
    repeat_count: int = 0
    behavioral_flags: set = field(default_factory=set)
    has_unresolved_failure: bool = False
    unresolved_failure_rounds: int = 0
    file_failure_counts: dict = field(default_factory=dict)  # (tool_name, file_path) → int
    tool_failure_counts: dict = field(default_factory=dict)  # tool_name → consecutive-failure count
    # Signal 12 state: windowed reads/greps of the same file this turn.
    # ARC-3 field pattern: 12 sessions ground obfuscated 2,800-4,500-line
    # game sources through 50KB-truncated file_read windows and grep, while
    # rlm_process — built for exactly that — sat unused (1 use in 13
    # sessions, and it was the campaign's best single move). ≥5 windowed
    # passes over one file queues a one-time RLM pointer.
    file_read_counts: dict = field(default_factory=dict)  # path → count
    # Signal 13 state: consecutive repl/bash results that each falsified
    # another candidate fit (>=2 marker matches per result body).
    falsified_fit_streak: int = 0
    pending_hints: list = field(default_factory=list)  # one-time system hints
    # How many times this turn the stuck handler let a change of approach run
    # instead of discarding it (see _is_recovery_move). Bounded per turn.
    recovery_passes: int = 0
    # (call signature, mutation epoch) → how many times it was sent.
    cycle_counts: dict = field(default_factory=dict)
    # Highest count this round. Read by the stuck handler.
    identical_calls: int = 0
    # The next round runs without tools so the model has to answer.
    force_text: bool = False
    loop_break_used: bool = False
    # (tool name, args hash) → whether that call's latest failure was tagged
    # "[transient]", and the keys whose one free retry is already spent.
    transient_failures: dict = field(default_factory=dict)
    transient_forgiven: set = field(default_factory=set)
    # The call this round that matched an earlier one (signal 2 or 3), for
    # the notice to name. Reset by every evaluate().
    matched_call: dict | None = None
    # Signal 12 maps a model-supplied path to an existing regular file inside
    # the session's workspace roots, or None. Unset means no path resolves, so
    # the grind hint stays quiet rather than firing on directories or names.
    resolve_path: Callable[[str], Path | None] | None = None
    # Signal 12 stays quiet for a file that already got a large-file tip this
    # session (core/scout/filehint.py).
    file_hint_shown: Callable[[Path], bool] | None = None

    def _grind_signal(self, tool_calls: list[dict]) -> None:
        """Signal 12: the same LARGE file read in windows over and over.

        Windowed reads evade every exact-args check because the offset changes
        each call. Not a stuck score: the agent is making progress, just
        expensively, so it queues a one-time rlm_process pointer. Only content
        reads of one existing file of at least _GRIND_MIN_BYTES count:
        directory greps, manifests and `grep -r` used to fire it (2026-12-07).
        """
        import shlex

        resolve = self.resolve_path
        if resolve is None:
            return
        for tc in tool_calls:
            name = tc.get("name")
            if name not in ("file_read", "grep", "bash"):
                continue
            try:
                args = json.loads(tc.get("arguments") or "{}")
            except (ValueError, TypeError):
                continue
            # JSON roots may be scalars, lists or null. This signal runs
            # BEFORE admission, so leave a bad call to the gate.
            if not isinstance(args, dict):
                continue
            if name == "bash":
                # Agents read big files through bash too. Only whole-content
                # readers count; a grep through bash is a search, not a read.
                cmd = args.get("command") or ""
                if not isinstance(cmd, str) or not re.search(r"\b(?:cat|sed|head|tail|less|awk)\b", cmd):
                    continue
                try:
                    tokens = shlex.split(cmd)
                except ValueError:
                    tokens = cmd.split()
                candidates = [t for t in tokens if t and not t.startswith("-") and ("." in t or "/" in t)]
            else:
                path = args.get("path") or args.get("file") or ""
                candidates = [path] if isinstance(path, str) and path else []
            for cand in candidates:
                target = resolve(cand)
                if target is None:
                    continue
                try:
                    size = target.stat().st_size
                except OSError:
                    break
                if size < _GRIND_MIN_BYTES:
                    break
                key = str(target)
                self.file_read_counts[key] = self.file_read_counts.get(key, 0) + 1
                if self.file_read_counts[key] >= 5 and getattr(settings, "rlm_enabled", False):
                    if self.file_hint_shown is not None and self.file_hint_shown(target):
                        return
                    self.behavioral_flags.add("rlm_hint")
                    self.pending_hints.append(
                        f"[harness hint] '{cand}' is {size // 1024} KB and you have read parts of it 5+ "
                        "times this turn. For whole-file analysis (summarize, extract "
                        "structure/mechanics, answer questions across all of it), "
                        "one rlm_process call handles the entire file and returns "
                        "the digest — usually cheaper than more windowed reads."
                    )
                    return
                break

    def evaluate(
        self,
        content: str,
        tool_calls: list[dict] | None,
        tool_failures: dict,
        registry,
        *,
        allowed_tools: list[str] | None = None,
    ) -> tuple[float, int]:
        """Evaluate stuck signals. Returns (score 0-1, repeat_count).

        `allowed_tools` is the turn's tool surface; Signal 12's rlm_process
        hint is skipped when rlm_process is not on it.
        """
        score = 0.0
        self.matched_call = None

        # What THIS response actually touches. Signals 7 and 11 read counters
        # that stay sticky for the rest of the turn; charging them to a
        # response that calls neither the failing tool nor the failing file
        # made every later move score >= 0.4 — a distinct ask_user, a switch
        # to another tool, a worker's file_write deliverable — so a compliant
        # recovery round arrived at the handler already over the threshold.
        # The counters stay sticky (real repetition still accumulates across
        # interleaved work); only the scoring is scoped to the current move.
        # A round with no tool calls has nothing to compare against and keeps
        # the whole-turn reading; it leaves the loop as a completion anyway.
        called_tools = {tc.get("name", "") for tc in (tool_calls or [])}
        called_file_targets = {t for t in map(_call_file_target, tool_calls or []) if t}

        # Signal 1: Exact content repeat
        if content and content in self.content_history:
            score += 0.5
            self.behavioral_flags.add("content_repeat")

        # The first identical retry of a call whose last failure said
        # "[transient]" is what that tag asks for. Decided once here, so
        # neither signal 2 nor signal 3 scores it; the second retry does.
        forgiven_now: set = set()
        for tc in tool_calls or []:
            key = (tc.get("name", ""), _hash_args(tc.get("arguments", "")))
            if (
                self.transient_failures.get(key)
                and key not in self.transient_forgiven
                and any(key[1] in f for f in tool_failures.get(key[0], []))
            ):
                forgiven_now.add(key)
        all_forgiven = bool(tool_calls) and all(
            (tc.get("name", ""), _hash_args(tc.get("arguments", ""))) in forgiven_now for tc in tool_calls
        )

        # Signal 2: Tool call cycle — same calls with NO intervening
        # workspace mutation. A verbatim rerun after a file edit or repl
        # execution is legitimate iteration and must not count.
        if tool_calls:
            sig = tuple(sorted(f"{tc.get('name', '')}:{_hash_args(tc.get('arguments', ''))}" for tc in tool_calls))
            if not all_forgiven and any(s == sig and e == self.mutation_epoch for s, e in self.tool_call_history):
                score += 0.4
                self.behavioral_flags.add("tool_cycle")
                self.matched_call = tool_calls[0]
            self.tool_call_history.append((sig, self.mutation_epoch))
            self.identical_calls = 0
            if not any(_is_poll_call(tc, registry) for tc in tool_calls):
                key = (sig, self.mutation_epoch)
                self.cycle_counts[key] = self.cycle_counts.get(key, 0) + 1
                self.identical_calls = self.cycle_counts[key]

        # Signal 3: Error-retry without change (a forgiven transient retry,
        # above, is free; the second identical retry scores as before).
        if tool_calls:
            for tc in tool_calls:
                name = tc.get("name", "")
                args_hash = _hash_args(tc.get("arguments", ""))
                prev_fails = tool_failures.get(name, [])
                if any(args_hash in f for f in prev_fails):
                    key = (name, args_hash)
                    if key in forgiven_now:
                        self.transient_forgiven.add(key)
                        continue
                    score += 0.4
                    self.behavioral_flags.add("error_loop")
                    self.matched_call = tc

        # Signal 4: Noop (no tools, no substance)
        if not tool_calls and content and _is_meta_commentary(content):
            score += 0.2
            self.behavioral_flags.add("noop_loop")

        # Signal 5: Hallucinated tools
        if tool_calls:
            for tc in tool_calls:
                if not registry.exists(tc.get("name", "")):
                    score += 0.3
                    self.behavioral_flags.add("hallucinated_tool")

        # Signal 6: Unresolved failure drift — agent makes unrelated calls
        # without addressing a recent tool failure
        if self.has_unresolved_failure and tool_calls:
            self.unresolved_failure_rounds += 1
            if self.unresolved_failure_rounds >= 3:
                score += 0.3
                self.behavioral_flags.add("failure_drift")

        # Signal 7: Same file tool, same target file, repeated failures.
        # Catches loops where each attempt uses a different old_string/args
        # (bypassing Signal 3's exact-args check) but targets the same file.
        for key, count in self.file_failure_counts.items():
            if count >= 3 and (not tool_calls or key in called_file_targets):
                score += 0.4
                self.behavioral_flags.add("file_edit_loop")
                break

        # Signal 12: Big-file grind — the same file read/grepped over and
        # over (windowed reads evade every exact-args check because offset
        # changes each call). Not a stuck score: the agent IS making
        # progress, just expensively. Queues a one-time rlm_process pointer
        # instead of a score bump.
        if (
            tool_calls
            and "rlm_hint" not in self.behavioral_flags
            and (allowed_tools is None or "rlm_process" in allowed_tools)
        ):
            self._grind_signal(tool_calls)

        # Signal 13: Hypothesis grind — a long unbroken streak of repl/bash
        # results that each falsify another candidate fit. ARC-2 field case
        # (c00f6c4db9ff): ~30 rounds of "no match / no formula / FAIL" over
        # per-object column formulas while the answer lived in a different
        # hypothesis CLASS entirely (a chained path — each element placed
        # relative to the previous one). Signal 12 watches file re-reads and
        # never fired. Not a stuck score: the agent is working, just inside
        # the wrong class. Queue a one-time class-escalation pointer.
        if self.falsified_fit_streak >= 8 and "hypothesis_grind_hint" not in self.behavioral_flags:
            self.behavioral_flags.add("hypothesis_grind_hint")
            self.pending_hints.append(
                "[harness hint] Your last several computational checks each falsified "
                "another candidate fit. Before more parameter search inside the same "
                "family, consider changing the CLASS of hypothesis: per-element rules "
                "-> relational rules (pairs/neighbors) -> sequential/recursive rules "
                "(each element depends on the previous output state) -> global "
                "constraint rules. Cheap structure probes often reveal the class in "
                "one pass: adjacency/chaining between output elements, symmetry, "
                "count conservation. Rendering the data another way (transpose, "
                "side-by-side panels) beats re-fitting."
            )

        # Signal 11: Same NON-file tool failing repeatedly with varied args.
        # Generalises Signal 7 beyond file tools — catches loops like call_model
        # 404-ing on a series of guessed model ids, where each call has a unique
        # args hash (evading Signal 3), the tool is real (evading Signal 5), and
        # a fresh failure each round keeps resetting Signal 6's drift counter.
        for tool_name, count in self.tool_failure_counts.items():
            if tool_name not in _FILE_TOOLS and count >= 3 and (not tool_calls or tool_name in called_tools):
                score += 0.4
                self.behavioral_flags.add("tool_failure_loop")
                break

        # Signal 8: Empty-result streak. ≥3 consecutive web/search results that
        # matched the low-info pattern (No results / 404 / SSRF block).
        # Catches the search-spiral mode that signals 1-3 miss because each
        # query has a unique args hash.
        recent_web = list(self.web_result_history)
        if len(recent_web) >= 3:
            tail = recent_web[-3:]
            if all(entry[2] for entry in tail):  # entry[2] = low_info bool
                score += 0.3
                self.behavioral_flags.add("empty_result_streak")

        # Signal 9: Bot-wall streak. ≥3 of the last browse_web/http_get
        # responses whose body was implausibly small for a real page (<800 b).
        # Filter to browse/http first so interleaved search_web calls don't
        # break the streak (the motivating spiral had 20 search_web + 18
        # browse_web interspersed — the original [-3:] slice over all web
        # types would have silently missed this).
        browse_http = [e for e in recent_web if e[0] in {"browse_web", "http_get"}]
        if len(browse_http) >= 3 and all(e[3] is not None and e[3] < 800 for e in browse_http[-3:]):
            score += 0.3
            self.behavioral_flags.add("bot_wall_streak")

        # Signal 10: Same-domain repetition. Same hostname hit >5 times in a
        # turn — indicates the agent is grinding on one source instead of
        # pivoting (rate-limited, blocked, or genuinely the wrong source).
        for host, count in self.domain_hits.items():
            if count > 5:
                score += 0.2
                self.behavioral_flags.add("same_domain_repetition")
                break

        # Update
        if content:
            self.content_history.append(content)

        if score > 0.3:
            self.repeat_count += 1
        elif not self.has_unresolved_failure:
            self.repeat_count = max(0, self.repeat_count - 1)

        return score, self.repeat_count

    def observe_result(self, tool_name: str, args: dict | None, content: str, was_error: bool) -> None:
        """Record a tool result for semantic-streak signals (8-10).

        Called per tool result, not per LLM round. Cheap — just bookkeeping.
        """
        # Signal 13 bookkeeping: falsified-fit streak over compute results.
        # Errors neither extend nor reset the streak — a traceback mid-grind
        # is not evidence the hypothesis class changed.
        if tool_name in ("repl", "bash") and not was_error:
            if len(_FALSIFIED_FIT_RE.findall(content or "")) >= 2:
                self.falsified_fit_streak += 1
            else:
                self.falsified_fit_streak = 0

        if tool_name not in _WEB_TOOLS:
            return
        body = content or ""
        low_info = was_error or len(body.strip()) == 0 or bool(_LOW_INFO_RESULT_RE.search(body))
        body_size = len(body) if body else 0
        # Pull a cheap host token out of args for domain_hits.
        host_token = ""
        if isinstance(args, dict):
            url = args.get("url") or args.get("href") or ""
            if isinstance(url, str) and "://" in url:
                try:
                    from urllib.parse import urlparse

                    host_token = (urlparse(url).hostname or "").lower()
                except Exception:
                    host_token = ""
        if host_token:
            self.domain_hits[host_token] = self.domain_hits.get(host_token, 0) + 1
        self.web_result_history.append((tool_name, host_token, low_info, body_size))

    def note_failure_text(self, tool_name: str, raw_args, content: str) -> None:
        """Remember whether this call's latest failure was tagged transient."""
        self.transient_failures[(tool_name, _hash_args(raw_args))] = "[transient]" in (content or "")

    def mark_failure(self, tool_name: str = "", args: dict | None = None) -> None:
        """Record that a tool failure occurred this round.

        If tool_name is a file-targeting tool and args contains a file path,
        increments the per-file failure counter (Signal 7).
        """
        self.has_unresolved_failure = True
        self.unresolved_failure_rounds = 0
        if tool_name:
            # Per-tool consecutive-failure counter (Signal 11). Reset by a
            # success of the SAME tool in mark_success, so failures interleaved
            # with unrelated successful calls still accumulate.
            self.tool_failure_counts[tool_name] = self.tool_failure_counts.get(tool_name, 0) + 1
        if tool_name in _FILE_TOOLS and args:
            file_path = args.get("path") or args.get("file_path") or args.get("file", "")
            if file_path:
                key = (tool_name, str(file_path))
                self.file_failure_counts[key] = self.file_failure_counts.get(key, 0) + 1

    def mark_success(self, tool_name: str = "", args: dict | None = None, content: str | None = None) -> None:
        """Record that a tool succeeded, clearing unresolved failure state.

        If tool_name is a file-targeting tool, resets its per-file failure counter.

        A bash call counts as a workspace mutation only when its output differs
        from the last run of the same command. Counting every successful bash
        call (98207808) hid pure bash loops from Signal 2: session
        c021aa9b0c79 ran one identical command 16 times, same output each
        time, and no signal fired. A rerun after a `sed -i` edit still differs
        in output, so it is still not a cycle.
        """
        self.has_unresolved_failure = False
        self.unresolved_failure_rounds = 0
        if tool_name in _OUTPUT_COMPARED_TOOLS and content is not None:
            key = _hash_args(args or {})
            digest = hashlib.sha256(content.encode()).hexdigest()[:12]
            if self.bash_outputs.get(key) != digest:
                self.mutation_epoch += 1
            self.bash_outputs[key] = digest
        elif tool_name in _MUTATING_TOOLS:
            self.mutation_epoch += 1
        if tool_name:
            self.tool_failure_counts.pop(tool_name, None)
        if tool_name in _FILE_TOOLS and args:
            file_path = args.get("path") or args.get("file_path") or args.get("file", "")
            if file_path:
                key = (tool_name, str(file_path))
                self.file_failure_counts.pop(key, None)


# The goal states a budget check still governs. A completed or errored goal
# is settled, so its budgets no longer stop anything; the same three states
# db.get_active_goal() treats as live.
_LIVE_GOAL_STATUSES = ("active", "paused", "budget_limited")


def _goal_budget_exceeded(goal_id: int) -> str | None:
    """Synchronous mid-turn budget check (runs in a thread). Returns a short
    reason string when the goal's token or time budget is spent.

    Resolved by goal id, not by owning session. A worker inherits its parent's
    active_goal_id at spawn and stamps it on every token_usage row it writes,
    so goal_token_usage() already counts the worker's spend — but the check
    used to look the goal up by the RUNNING session, and a worker owns no
    goal. Every worker in a fan-out therefore read "no goal, nothing to
    enforce" and kept spending against a budget the parent would have been
    stopped by. Enforcement now resolves the same goal identity the spend is
    attributed to.
    """
    from datetime import datetime, timezone

    goal = db.get_goal(goal_id)
    if not goal or goal.get("status") not in _LIVE_GOAL_STATUSES:
        return None
    if goal.get("token_budget"):
        used = db.goal_token_usage(goal["id"])
        if used >= int(goal["token_budget"]):
            return f"token budget spent ({used:,}/{int(goal['token_budget']):,})"
    if goal.get("time_budget_s") and goal.get("started_at"):
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(goal["started_at"])).total_seconds()
        if elapsed >= int(goal["time_budget_s"]):
            return f"time budget spent ({int(elapsed)}s/{int(goal['time_budget_s'])}s)"
    return None


def _hash_args(args) -> str:
    if isinstance(args, dict):
        args = json.dumps(args, sort_keys=True)
    return hashlib.sha256(str(args).encode()).hexdigest()[:12]


def _call_file_target(tc: dict) -> tuple[str, str] | None:
    """The (tool, path) key a file-tool call targets, or None.

    Same shape as the key `StuckDetector.mark_failure` files under, so a
    response can be compared against the per-file failure counters.
    """
    name = tc.get("name", "")
    if name not in _FILE_TOOLS:
        return None
    args = tc.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except (ValueError, TypeError):
            return None
    if not isinstance(args, dict):
        return None
    path = args.get("path") or args.get("file_path") or args.get("file", "")
    return (name, str(path)) if path else None


def _summarize_args(args: dict, max_value_len: int = 200) -> dict:
    """Summarize tool arguments for event emission, truncating long values."""
    summary = {}
    for k, v in args.items():
        s = str(v)
        summary[k] = s[:max_value_len] + "..." if len(s) > max_value_len else s
    return summary


# A refused call's raw argument text is echoed back to the model verbatim up to
# this many characters — long enough to recognise the mistake, short enough that
# a megabyte of malformed JSON can't ride into every later request.
_REJECTED_ARGS_CAP = 1000


def _rejected_call_args(raw) -> str:
    """A refused call's arguments as a JSON *object* string.

    The refused call is persisted on the assistant row so its rejection has a
    parent (see `_ToolCallGate`), and every provider adapter expects an object
    there — Ollama json.loads() it and OpenAI-format backends render it into
    the chat template. `42`, `[]` and `{not json` all have to become one, so
    anything that isn't already an object travels as `_raw_arguments`.
    """
    if isinstance(raw, dict):
        return json.dumps(raw)
    if isinstance(raw, str):
        if not raw.strip():
            return "{}"
        try:
            if isinstance(json.loads(raw), dict):
                return raw
        except (json.JSONDecodeError, ValueError):
            pass
        text = raw
    else:
        text = "" if raw is None else str(raw)
    return json.dumps({"_raw_arguments": text[:_REJECTED_ARGS_CAP]})


# Tools where semantic dedup is applied (expensive/LLM-wrapping tools)
_SEMANTIC_DEDUP_TOOLS = {"call_model"}

# Tools excluded from cross-round hard dedup — cheap reads where fresh state matters.
# bash is absent from this set but registers idempotent=False, which _dedup
# honors ahead of it: command text equality never proved the environment was
# unchanged, and the invalidators below could only ever catch the changes that
# arrived through a file tool in an EARLIER round. They stay because they are
# still correct for any caller that does cache a shell result, and because the
# mutation-epoch bump they pair with is what keeps edit-then-rerun from
# reading as a tool cycle.
# view_image: a picture stays visible for one round only, so a second look at
# the same file is a real request. The cached "Image queued" answer left the
# agent without the picture and with a warning that it was repeating itself.
_CROSS_ROUND_DEDUP_EXCLUDED = {"file_read", "glob", "view_image"}

# Tools that mutate workspace files. When one of these succeeds, any cached bash
# result may no longer reflect reality (the agent just changed a file that a
# later identical bash command reads/uploads/runs), so we invalidate the bash
# dedup cache. Scoped to the agent's file editors — not bash itself, since we
# can't reliably tell which bash commands mutate state.
_STATE_MUTATING_TOOLS = {"file_write", "file_edit", "multiedit"}


def _invalidate_bash_dedup(cross_round_calls: dict) -> int:
    """Drop cached bash results from the cross-round dedup map.

    Called when a state-mutating tool (file_write/file_edit/multiedit) succeeds.
    bash output is a function of workspace file contents, so once the agent edits
    a file, an identical bash command (e.g. re-uploading and running a script it
    just fixed) can produce a different result. Leaving the stale entry cached
    makes the next identical call short-circuit to the pre-edit output, trapping
    the agent in an "edit → re-run → stale failure" loop (observed in session
    9b075def0076). Returns the number of entries removed (for logging).
    """
    stale = [k for k in cross_round_calls if k.startswith("bash:")]
    for k in stale:
        del cross_round_calls[k]
    return len(stale)


def _parse_args_dict(tc: dict) -> dict:
    """Parse tool call arguments into a dict."""
    raw = tc.get("arguments", "")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            pass
    return {}


_PROMPT_WS_RE = re.compile(r"\s+")


def _normalized_prompt(args: dict) -> str:
    """Prompt text reduced to what actually distinguishes two questions.

    Capitalisation and the run-length of whitespace do not; anything else does.
    """
    return _PROMPT_WS_RE.sub(" ", str(args.get("prompt") or "")).strip().casefold()


def _is_near_duplicate_call(a: dict, b: dict, tool_name: str) -> bool:
    """Check if two tool calls are near-duplicates based on structural args.

    For call_model: the same question, to the same model, about the same
    image. A different prompt or a different image is different work.
    """
    a_args = _parse_args_dict(a)
    b_args = _parse_args_dict(b)

    if tool_name == "call_model":
        # The live schema is model/prompt/system/image_path/fallback_model
        # (core/extensions/model_mgmt). This used to compare an `images` key
        # that the tool has never had, so every pair matched on the default
        # empty list, and the prompt was ignored "regardless of wording" — two
        # descriptions of two different screenshots, or two unrelated questions
        # to one model, were one call and only the first was answered. Dedup
        # here suppresses work the user asked for, so it has to be sure.
        # `files` and `save_to` count too: the same question about another
        # file, or the same call with its reply kept in another file, is
        # different work.
        return (
            a_args.get("model", "") == b_args.get("model", "")
            and a_args.get("image_path", "") == b_args.get("image_path", "")
            and a_args.get("system", "") == b_args.get("system", "")
            and (a_args.get("files") or []) == (b_args.get("files") or [])
            and (a_args.get("save_to") or "") == (b_args.get("save_to") or "")
            and _normalized_prompt(a_args) == _normalized_prompt(b_args)
        )

    # Generic fallback: compare all args except the largest string value
    # (assumed to be the "prompt" or main content)
    a_structural = {k: v for k, v in a_args.items() if not isinstance(v, str) or len(v) < 100}
    b_structural = {k: v for k, v in b_args.items() if not isinstance(v, str) or len(v) < 100}
    return a_structural == b_structural and len(a_structural) > 0


def _is_meta_commentary(text: str) -> bool:
    """Check if text is purely meta-commentary without substance."""
    stalling = ["i'll now", "let me try", "i need to", "i should", "i will", "let me ", "i'm going to", "next i"]
    lower = text.lower().strip()
    return any(lower.startswith(s) for s in stalling) and len(lower) < 200


# ---------------------------------------------------------------------------
# Forced follow-up (spec Feature 9): keep an under-ambitious agent working
# ---------------------------------------------------------------------------

_FUTURE_INTENT_RE = re.compile(
    r"\b(?:i(?:'ll| will)|let me|i'?m going to|i am going to|next,? i|now i(?:'ll| will)"
    r"|proceed(?:ing)? to|going to (?:start|run|write|create|implement|check|fix|update))\b",
    re.IGNORECASE,
)
# A reply that ends by offering help — or by asking permission — is a finished
# answer, not abandoned work. The consent phrasings ("say the word", "want me
# to", "your call") come from session 3dc5a307d751: the agent offered the next
# move and waited, and the forced follow-up answered for the user.
_COURTESY_CLOSER_RE = re.compile(
    r"let me know|feel free|if you (?:need|want|have|would like)|happy to help"
    r"|any (?:other )?questions|say the word|just say|want me to|shall i|should i"
    r"|your call|give me the (?:go|word|green light)|if you(?:'d| would) (?:like|prefer)"
    r"|tell me (?:if|when|and)"
    # A closer that hands the next pick to the user ("just tell me which part
    # to change") is an offer, not abandoned work.
    r"|just tell me|tell me (?:which|what)|if (?:anything|something) (?:needs|should)",
    re.IGNORECASE,
)
# An "I'll" that waits on the user is a hand-off, not abandoned work: "Run the
# migration and I'll verify the counts", "Once you restart it, I'll re-check".
# Read per sentence, on the same sentence that holds the intent.
_USER_GATED_INTENT_RE = re.compile(
    r"\b(?:if|once|when|after|as soon as)\s+you\b"
    r"|^\s*(?:please\s+)?(?:run|send|paste|share|upload|confirm|check|try|restart|install|grant|approve"
    r"|point|give|tell|let)\b[^.!?]*\b(?:and|then)\s*,?\s*i(?:'ll| will)\b"
    r"|\byou\s+\w+\b[^.!?]*\b(?:and|then)\s*,?\s*i(?:'ll| will)\b",
    re.IGNORECASE,
)


def _goal_completed(results) -> bool:
    """True when a goal_complete call this round closed a goal.

    The gate unwraps use_tool before execution, so a call made through
    use_tool reports the real tool name here too. Only a success counts: the
    tool answers "Goal #<id> completed." and anything else is a refusal.
    """
    for result in results or ():
        if getattr(result, "tool_name", "") != "goal_complete" or getattr(result, "was_error", False):
            continue
        if str(getattr(result, "content", "") or "").lstrip().startswith("Goal #"):
            return True
    return False


# Tools a reminder-only turn may call besides set_reminder: reads that change
# nothing. cancel_reminder is left out on purpose (a turn that cancels and
# re-sets is still reminder work, but keep the exemption narrow).
_REMINDER_ONLY_TOOLS = frozenset({"set_reminder", "list_reminders"})


def _only_set_reminders(tool_names) -> bool:
    """True when every tool this turn ran was set_reminder or a reminder read,
    and at least one set_reminder succeeded.

    Such a turn hands the waiting to the reminder system, which alerts the
    person itself; "I'll let you know when it's done" is then true, not
    abandoned work. PernixTab 2026-12-13: the forced follow-up after a voice
    timer made the model say "The task is complete: the timer is set…" aloud.
    `tool_names` is a list of (name, succeeded) pairs.
    """
    pairs = list(tool_names or ())
    if not pairs or any(name not in _REMINDER_ONLY_TOOLS for name, _ok in pairs):
        return False
    return any(name == "set_reminder" and ok for name, ok in pairs)


# A promise the reminder itself keeps: the alert, not the model, does the work.
_ALERT_PROMISE_RE = re.compile(
    r"\b(?:let you know|remind you|alert you|notify you|ping you|tell you when|give you a (?:shout|heads[- ]?up)"
    r"|(?:it|the (?:timer|alarm|reminder|alert))(?:'ll| will) (?:ring|go off|beep|chime|sound|alert|remind|notify|let you know)"
    r"|(?:ring|go off|beep|chime) (?:when|at|in)\b)",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"[,;:\u2014]|\s(?:and|then|but|also|plus)\s", re.IGNORECASE)


def _promises_only_the_alert(text: str) -> bool:
    """True when every promise of future work in the reply's tail is the alert
    itself ("I'll let you know when it's done", "it will ring at 7").

    Read per clause, on the same last two sentences _announces_future_work
    reads, so "Timer set. Next, I'll look up the recipe" and "I'll check the
    deploy when it fires" (a reminder only notifies; no model runs then) keep
    the forced follow-up, and so does "I'll let you know, and I'll find a recipe".
    """
    sentences = re.split(r"(?<=[.!\n])\s+", (text or "").strip())
    clauses = [c for s in sentences[-2:] for c in _CLAUSE_SPLIT_RE.split(s)]
    promises = [c for c in clauses if _FUTURE_INTENT_RE.search(c)]
    return all(_ALERT_PROMISE_RE.search(c) for c in promises)


def _has_active_goal(session_id: str) -> bool:
    """Runs in a thread (DB read)."""
    try:
        goal = db.get_active_goal(session_id)
    except Exception:
        return False
    return bool(goal and goal.get("status") == "active")


# A reply saying the work was done. Only read on a turn where no tool ran.
_CLAIMED_ACTION_RE = re.compile(
    r"\bi(?:'ve| have)? (?:just |now |also )?(?:re-?ran|ran|fixed|updated|saved|wrote|edited|verified|confirmed"
    r"|deleted|created|added|tested)\b"
    r"|(?:^|[\n.!] ?)\s*(?:re-?ran|ran|fixed|updated|saved|verified|confirmed)\b",
    re.IGNORECASE,
)


def _claims_unbacked_action(text: str, did_tool_calls: bool) -> bool:
    """True when a turn with no tool call says it did something."""
    return not did_tool_calls and bool(_CLAIMED_ACTION_RE.search(text or ""))


# A link, PubMed id or DOI cited in a reply. Graded live: invented sources were
# the most common serious failure, and a string match catches them for free.
_SOURCE_REF_RE = re.compile(
    r"https?://[^\s)\]>\"'`]+|\b(?:PMID|PubMed)(?: ID)?:?\s*\d{6,9}\b|\b10\.\d{4,9}/[^\s)\]>\"'`]+",
    re.IGNORECASE,
)


def _normalize_source_ref(ref: str) -> str:
    ref = ref.lower().split("#", 1)[0].rstrip(".,;:/*_")
    ref = re.sub(r"^https?://(?:www\.)?", "", ref)
    digits = re.fullmatch(r"(?:pmid|pubmed)(?: id)?:?\s*(\d+)", ref)
    return digits.group(1) if digits else ref


def _unsourced_refs(text: str, messages: list[dict]) -> list[str]:
    """Sources cited in `text` that appear in nothing the model was shown.
    Its own earlier replies do not count as a source."""
    refs = _SOURCE_REF_RE.findall(text or "")
    if not refs:
        return []
    shown = []
    for m in messages:
        if m.get("role") == "assistant":
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        shown.append(str(content or ""))
    corpus = "\n".join(shown).lower()
    return list(dict.fromkeys(r for r in refs if _normalize_source_ref(r) not in corpus))[:6]


def _announces_future_work(text: str) -> bool:
    """True when the reply's TAIL promises more work instead of doing it.

    Scoped to the last two sentences on purpose: an "I'll" three paragraphs
    up followed by a completed deliverable must not trigger. A trailing
    question or a courtesy closer means the model handed the turn back
    deliberately.
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    # A question in the closing stretch means the agent handed the turn back
    # for a decision. Field case (session 3dc5a307d751): "Want me to actually
    # go do it now — the side-condition solve? … Say the word and I'll start."
    # ended on a statement, so the old endswith("?") test missed it and the
    # nudge answered the consent question on the user's behalf.
    closing = [s for s in re.split(r"(?<=[.!?\n])\s+", stripped) if s.strip()]
    if any(s.rstrip().endswith("?") for s in closing[-3:]):
        return False
    sentences = re.split(r"(?<=[.!\n])\s+", stripped)
    tail = " ".join(sentences[-2:])[-300:]
    if _COURTESY_CLOSER_RE.search(tail):
        return False
    intents = [s for s in sentences[-2:] if _FUTURE_INTENT_RE.search(s)]
    if intents and all(_USER_GATED_INTENT_RE.search(s) for s in intents):
        return False
    return bool(_FUTURE_INTENT_RE.search(tail))


def _round_answers_a_mid_turn_message(payload) -> bool:
    """True when this round's request carried a message sent mid-turn.

    The compiler lists such rows in delivered_message_ids (rows still pending
    delivery; the turn's own opening message is already settled). The reply
    is then an answer to someone who is present, and a forced follow-up must
    not talk over it.
    """
    return bool(getattr(payload, "delivered_message_ids", ()))


def _build_followup_nudge(session_id: str, content: str, attempt: int, cap: int) -> str:
    """Data-driven nudge: name the unfinished thing, never a generic 'continue'.

    Runs in a thread (DB read)."""
    target = ""
    try:
        goal = db.get_active_goal(session_id)
        if goal and goal.get("status") == "active":
            target = f"The active goal is still open: {(goal.get('objective') or '')[:200]}"
    except Exception:
        pass
    if not target:
        window = content[-400:]
        m = _FUTURE_INTENT_RE.search(window)
        quoted = window[m.start() :][:160].strip() if m else content.strip()[-160:]
        target = f'You announced: "{quoted}"'
    return (
        f"[forced follow-up {attempt}/{cap}] You stopped calling tools but the turn "
        f"looks unfinished. {target}. Do that work NOW with concrete tool calls — or, "
        "if the task genuinely is complete, state that plainly and why no further "
        "action is needed."
    )


# ---------------------------------------------------------------------------
# Finished-job notice: a job_start job that ended since the last round
# ---------------------------------------------------------------------------

_JOB_NOTICE_TAIL_LINES = 5
_JOB_NOTICE_LINE_CHARS = 200


def _job_elapsed(job: dict) -> str:
    """Wall time from start to finish, "?" when either end is unknown."""
    from datetime import datetime

    try:
        start = job.get("started_at") or job.get("created_at")
        end = job.get("finished_at")
        if not start or not end:
            return "?"
        s = int((datetime.fromisoformat(str(end)) - datetime.fromisoformat(str(start))).total_seconds())
    except (TypeError, ValueError):
        return "?"
    if s < 0:
        return "?"
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def _job_log_tail(log_path: str | None, n: int = _JOB_NOTICE_TAIL_LINES) -> list[str]:
    """The last `n` non-empty lines of a job's log, each cut to a sane width."""
    if not log_path:
        return []
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 16_000))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = [ln.rstrip() for ln in chunk.splitlines() if ln.strip()]
    return [ln if len(ln) <= _JOB_NOTICE_LINE_CHARS else ln[:_JOB_NOTICE_LINE_CHARS] + "…" for ln in lines[-n:]]


def _format_job_notice(job: dict) -> str:
    """One line per finished job: what ended, how, when, and its last output."""
    jid = job.get("id", "?")
    name = (job.get("name") or str(job.get("command") or "")[:40] or "").strip()
    state = str(job.get("state") or "finished")
    code = job.get("exit_code")
    if code is not None:
        how = f"exit {code}" if state in ("done", "failed") else f"{state}, exit {code}"
    else:
        how = state
    tail = _job_log_tail(job.get("log_path"))
    last = " | ".join(tail) if tail else "(no output)"
    label = f"job {jid} {name}" if name else f"job {jid}"
    return f"[{label} finished: {how} after {_job_elapsed(job)}; last lines: {last}; job_tail for more]"


def _finished_job_notice(session_id: str) -> str | None:
    """The notice for this session's jobs that ended since the last check.

    Runs in a thread (DB + log reads). The jobs tool owns the bookkeeping:
    take_finished_unnotified refreshes the session's running jobs and returns
    the finished ones not yet reported, marking them, so each job is reported
    once. A build without that helper reports nothing.
    """
    if not getattr(settings, "jobs_enabled", True):
        return None
    try:
        from core.tools.builtin import jobs_tool

        take = jobs_tool.take_finished_unnotified
    except (ImportError, AttributeError):
        return None
    try:
        jobs = take(session_id) or []
    except Exception:
        logger.debug("finished-job check failed for %s", session_id, exc_info=True)
        return None
    lines = [_format_job_notice(job) for job in jobs if isinstance(job, dict)]
    return "\n".join(lines) if lines else None


def _record_followup_outcome(session: AgentSession, session_id: str, acted: bool) -> None:
    """One aggregate ledger row: did the nudge produce tool calls?

    scout_signals (signal_type="forced_followup", subject="global") —
    successes = the agent acted, failures = it re-idled anyway. A week of
    live traffic answers "is this feature earning its keep" with one query,
    and a rising failure share is the cue to narrow the trigger. Runs in a thread (DB write); never blocks the turn.
    """
    try:
        db.upsert_signal(
            "forced_followup",
            "global",
            delta_successes=1 if acted else 0,
            delta_failures=0 if acted else 1,
        )
    except Exception as e:
        logger.debug("forced_followup outcome record failed: %s", e)
    session.emit_event(
        {
            "type": "turn.forced_followup_outcome",
            "outcome": "acted" if acted else "re_idled",
        }
    )
    logger.info(
        "Session %s: forced follow-up outcome=%s",
        session_id,
        "acted" if acted else "re_idled",
    )


# ---------------------------------------------------------------------------
# Tool-call admission
# ---------------------------------------------------------------------------

# JSON-schema scalar type → accepted Python types. bool is checked before int
# everywhere below because bool subclasses int.
_JSON_TYPE_CHECKS: dict[str, tuple] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _coerce_json_type(value, expected: str):
    """Try to convert `value` to the schema type. Returns (ok, new_value).

    Only the benign, unambiguous conversions models actually produce: numeric
    strings for number/integer, "true"/"false" for booleans, scalars for
    string parameters. Anything else fails and the caller rejects the call.
    """
    try:
        if expected == "integer" and isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            return True, int(value.strip())
        if expected == "integer" and isinstance(value, float) and value.is_integer():
            return True, int(value)
        if expected == "number" and isinstance(value, str):
            return True, float(value.strip())
        if expected == "boolean" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return True, value.strip().lower() == "true"
        if expected == "string" and isinstance(value, (int, float, bool)):
            return True, json.dumps(value) if isinstance(value, bool) else str(value)
    except (ValueError, TypeError):
        pass
    return False, value


def _validate_arg_types(tool_def, parsed_args: dict, notes) -> str | None:
    """Validate provided args against the tool's JSON schema, in place.

    Three outcomes per argument: passes as-is; coerced (noted via `notes`);
    or uncoercible — the whole call is rejected by returning an error string.
    Unknown parameters are dropped with a note instead of reaching the tool,
    where they would either TypeError or be silently swallowed.
    """
    props = (tool_def.parameters or {}).get("properties") or {}
    if not props:
        return None

    unknown = [k for k in parsed_args if k not in props]
    if unknown and (tool_def.parameters or {}).get("additionalProperties") is not True:
        for k in unknown:
            parsed_args.pop(k, None)
        notes(f"[note: ignored unknown parameter(s): {', '.join(sorted(unknown))}]")

    coerced: list[str] = []
    for key, value in list(parsed_args.items()):
        spec = props.get(key, {})
        expected = spec.get("type")
        # Union types ({"type": ["string","null"]}) and typeless properties:
        # accept as-is — precision there isn't worth false rejections.
        if not isinstance(expected, str) or expected not in _JSON_TYPE_CHECKS:
            continue
        if value is None:
            continue  # let the tool's own default/None handling decide
        accepted = _JSON_TYPE_CHECKS[expected]
        if isinstance(value, bool) and expected not in ("boolean", "string"):
            ok, new_value = False, value
        elif isinstance(value, accepted):
            ok, new_value = True, value
        else:
            ok, new_value = _coerce_json_type(value, expected)
            if ok:
                coerced.append(f"{key} ({type(value).__name__}→{expected})")
        if not ok:
            return f"parameter '{key}' expects {expected}, got {type(value).__name__} ({str(value)[:80]!r})"
        parsed_args[key] = new_value

        # Enum membership — a wrong enum string used to reach the tool and
        # burn a round on its "invalid value" error. Checked after coercion
        # so a numeric-string enum member still matches.
        enum_vals = spec.get("enum")
        if isinstance(enum_vals, list) and enum_vals and new_value not in enum_vals:
            allowed = ", ".join(repr(v) for v in enum_vals[:12])
            return f"parameter '{key}' must be one of [{allowed}], got {str(new_value)[:80]!r}"

        # Array item types — one wrong-typed element ([\"5\"] for integers)
        # otherwise TypeErrors inside the tool. Scalar item schemas only;
        # nested objects/arrays stay the tool's own concern.
        if expected == "array":
            item_type = (spec.get("items") or {}).get("type")
            if isinstance(item_type, str) and item_type in _JSON_TYPE_CHECKS:
                item_accepted = _JSON_TYPE_CHECKS[item_type]
                new_items: list = []
                items_coerced = False
                for i, item in enumerate(new_value):
                    if isinstance(item, bool) and item_type not in ("boolean", "string"):
                        item_ok = False
                    elif isinstance(item, item_accepted):
                        new_items.append(item)
                        continue
                    else:
                        item_ok, item = _coerce_json_type(item, item_type)
                        items_coerced = items_coerced or item_ok
                        if item_ok:
                            new_items.append(item)
                            continue
                    return (
                        f"parameter '{key}' expects an array of {item_type}; "
                        f"element {i} is {type(new_value[i]).__name__} ({str(new_value[i])[:60]!r})"
                    )
                if items_coerced:
                    parsed_args[key] = new_items
                    coerced.append(f"{key}[] (items→{item_type})")
    if coerced:
        notes(f"[note: coerced parameter type(s): {', '.join(coerced)}]")
    return None


class _ToolCallGate:
    """Everything that stands between a model's tool calls and the executor.

    One turn, one gate. Four filters run in order, and the order matters:

      1. intra-round exact dedup — the same call twice in one response
      2. cross-round exact dedup — a call this turn already answered
      3. semantic dedup — near-identical args on expensive tools
      4. correction + validation — alias known hallucinations, reject unknown
         names, parse the JSON arguments, check required parameters

    Dedup precedes validation because a duplicate of a *bad* call should be
    answered by the dedup stub, not produce two identical error messages.

    Every rejection answers the model with a tool-role message (its only
    channel back — a role=system note gets stripped by normalize_for_openrouter
    and by Ollama's one-system rule), emits the matching tool.call event so the
    UI shows what the agent was told, records the failure for stuck detection,
    and drops the call. Nothing reaches the executor unvalidated.

    Those tool-role rows are queued rather than written, because they need a
    parent. The caller persists the assistant row with EVERY proposed call —
    admitted and refused alike — and then calls `flush_rejections()`. Listing
    only the survivors left each rejection an orphan, and `exclude_orphans`
    duly deleted the model's own corrective feedback from the next request:
    the agent re-made the same invalid call having never been told why the
    last one failed. A refused call carries `REJECTED_CALL_KEY` so no reader
    downstream counts it as work that ran.
    """

    def __init__(self, *, registry, session: AgentSession, save_turn_msg, stuck, tool_failures: dict[str, list[str]]):
        self._registry = registry
        self._session = session
        self._save = save_turn_msg
        self._stuck = stuck
        self._tool_failures = tool_failures
        # hash → (round_num, truncated_result) for the cross-round hard dedup.
        self._cross_round: dict[str, tuple[int, str]] = {}
        # call id → correction notes (alias rewrites, coercions, dropped
        # params). Reset per admit(); read back by _record_round_results.
        self._notes: dict[str, list[str]] = {}
        # This round's calls in the model's own order, and the refusals waiting
        # for the assistant row to be written. Both reset per admit().
        self._proposed: list[dict] = []
        self._rejected: list[dict] = []
        self._wrapped: dict[str, dict] = {}  # call id -> original use_tool call

    async def admit(
        self,
        calls: list[dict],
        active_tools: list[str],
        *,
        finish_reason: str | None = None,
        model: str = "",
    ) -> tuple[list[dict], dict[str, list[str]]]:
        """Return (executable calls, correction notes keyed by tool_call id).

        Each executable entry is {"tc": <raw call>, "parsed_args": <dict>}.
        Notes record what the gate rewrote (aliased name, coerced argument
        types, stripped unknown parameters); the caller prefixes them onto the
        eventual tool result so the model sees its call was corrected — a
        mid-conversation role=system note would be stripped by provider
        normalization, tool-role messages survive.

        Refusals are queued, not written: the caller persists the assistant row
        (`proposed_calls`) first, then calls `flush_rejections()`.

        `finish_reason` is the stream's: "length" means the output cap cut the
        reply, so an unparseable argument string is a truncated call, not bad
        JSON, and the model is told to write smaller parts instead of retrying.
        """
        self._notes: dict[str, list[str]] = {}
        self._proposed = list(calls)
        self._rejected = []
        self._wrapped: dict[str, dict] = {}
        calls = await self._unwrap_use_tool(calls)
        unique = await self._dedup(calls)
        unique = await self._semantic_dedup(unique)
        valid = await self._correct_names(unique, active_tools)
        return await self._parse_and_validate(valid, finish_reason=finish_reason, model=model), self._notes

    @property
    def proposed_calls(self) -> list[dict]:
        """Every call this round proposed, in the model's order.

        Admitted and refused alike — the assistant row persists all of them so
        each refusal's tool-role answer has a parent and reaches the next
        request instead of being filtered out as an orphan.
        """
        return list(self._proposed)

    @property
    def refused_names(self) -> list[str]:
        """Tool names of this round's refused calls (read before flush_rejections)."""
        return [extract_tool_call_fields(e["tc"])[1] for e in self._rejected]

    async def flush_rejections(self) -> None:
        """Write one tool-role row per refused call. Call AFTER the assistant row.

        Order is the point. These rows used to be written inside admit(), which
        put them *ahead* of the assistant row that names their call ids, and
        `normalize_for_openrouter` drops a tool message it has not yet seen an
        assistant tool_call for — so even a paired rejection would have been
        stripped on the way out.
        """
        for entry in self._rejected:
            await self._save("tool", entry["message"], tool_call_id=entry["tc"]["id"])
        self._rejected = []

    def _refuse(self, tc: dict, message: str) -> None:
        """Queue the model's answer for a call that will not execute.

        Stamps the call so downstream readers can tell it never ran, gives it
        an id if the provider sent none (an unanswerable tool_call breaks the
        next request), and normalises its arguments to an object.
        """
        if not tc.get("id"):
            tc["id"] = f"rejected_{len(self._rejected)}_{_hash_args(tc.get('arguments', ''))}"
        tc[REJECTED_CALL_KEY] = True
        tc["arguments"] = _rejected_call_args(tc.get("arguments", ""))
        # The assistant row holds the original use_tool call, not this copy.
        wrapper = self._wrapped.get(tc["id"])
        if wrapper is not None:
            wrapper[REJECTED_CALL_KEY] = True
        self._rejected.append({"tc": tc, "message": message})

    def _note(self, tc: dict, text: str) -> None:
        self._notes.setdefault(tc.get("id", ""), []).append(text)

    def _emit_intercepted(self, name: str, action: str, reason: str) -> None:
        """tool.call.intercepted: the gate acted on a call before execution.

        action ∈ aliased | coerced | stripped_params | rejected. Rejections
        also emit the usual tool.call error event (via _reject); this event is
        the gate-level signal the UI can aggregate."""
        self._session.emit_event(
            {
                "type": "tool.call.intercepted",
                "name": name,
                "action": action,
                "reason": reason[:300],
            }
        )

    def remember_success(self, tool_name: str, raw_args, round_num: int, content: str) -> None:
        """Cache a successful call so an identical one next round short-circuits.

        Only successes are cached — a failed call stays eligible for retry.
        """
        if tool_name not in _CROSS_ROUND_DEDUP_EXCLUDED:
            self._cross_round[f"{tool_name}:{_hash_args(raw_args)}"] = (round_num, content[:200])
        # A successful file mutation invalidates cached bash results: the same
        # command can now yield a different outcome (e.g. re-running a script
        # the agent just fixed). Without this, "edit → re-run same command"
        # loops short-circuit to the stale pre-edit failure.
        # call_model writes a file when it is given save_to.
        saved_reply = tool_name == "call_model" and bool(_parse_args_dict({"arguments": raw_args}).get("save_to"))
        if tool_name in _STATE_MUTATING_TOOLS or saved_reply:
            purged = _invalidate_bash_dedup(self._cross_round)
            if purged:
                logger.info("Cross-round dedup: cleared %d cached bash result(s) after %s", purged, tool_name)
        elif tool_name == "bash":
            # bash mutates too — `sed -i`, redirection, any script it runs —
            # and none of that reaches _STATE_MUTATING_TOOLS. Field case
            # (session 3dc5a307d751): the agent fixed a script with sed, re-ran
            # the identical command, and got the pre-edit failure back from the
            # cache. A successful bash call therefore retires every OTHER
            # cached bash result; only an exact back-to-back repeat with
            # nothing in between still short-circuits.
            self_key = f"bash:{_hash_args(raw_args)}"
            stale = [k for k in self._cross_round if k.startswith("bash:") and k != self_key]
            for key in stale:
                del self._cross_round[key]
            if stale:
                logger.info("Cross-round dedup: cleared %d cached bash result(s) after bash", len(stale))

    # -- filters ------------------------------------------------------------

    async def _dedup(self, calls: list[dict]) -> list[dict]:
        seen: set[str] = set()
        kept: list[dict] = []
        for tc in calls:
            key = f"{tc['name']}:{_hash_args(tc.get('arguments', ''))}"
            if key in seen:
                self._refuse(tc, "(duplicate call — see previous result)")
                continue
            seen.add(key)
            # Non-idempotent tools (repl — a repeated `next(pages)` MUST run
            # twice; the mutated state lives in the kernel namespace, invisible
            # to the file-based invalidators) always re-execute.
            tool_def = self._registry.get(tc["name"])
            idempotent = getattr(tool_def, "idempotent", True) if tool_def else True
            if key in self._cross_round and tc["name"] not in _CROSS_ROUND_DEDUP_EXCLUDED and idempotent:
                prior_round, prior_result = self._cross_round[key]
                self._refuse(
                    tc,
                    (
                        f"(already executed in round {prior_round} with identical arguments — "
                        f"prior result: {prior_result}. "
                        "Use this result and do not call again. "
                        "If you believe the state has changed, verify with file_read or glob instead.)"
                    ),
                )
                continue
            kept.append(tc)
        return kept

    async def _semantic_dedup(self, calls: list[dict]) -> list[dict]:
        """Drop calls to expensive tools that ask the same thing twice."""
        if len(calls) <= 1:
            return calls
        by_name: dict[str, list[dict]] = {}
        for tc in calls:
            by_name.setdefault(tc["name"], []).append(tc)
        out: list[dict] = []
        for name, group in by_name.items():
            if name not in _SEMANTIC_DEDUP_TOOLS or len(group) <= 1:
                out.extend(group)
                continue
            kept = [group[0]]
            for tc in group[1:]:
                if any(_is_near_duplicate_call(tc, k, name) for k in kept):
                    logger.info("Semantic dedup: skipping near-duplicate %s call", name)
                    self._refuse(tc, "(near-duplicate call — see previous result)")
                else:
                    kept.append(tc)
            out.extend(kept)
        return out

    async def _unwrap_use_tool(self, calls: list[dict]) -> list[dict]:
        """Turn use_tool(name, arguments) into a call to the named tool.

        This runs first, so dedup, validation, stuck detection, the executor's
        policy checks and reflect all see the real tool. The assistant row
        keeps the original use_tool call: that is what the model sent, and
        showing it a direct call would teach it to skip use_tool.
        """
        out: list[dict] = []
        for tc in calls:
            if (tc.get("name") or "").strip() != "use_tool":
                out.append(tc)
                continue
            if not tc.get("id"):
                tc["id"] = f"use_tool_{len(self._wrapped)}_{_hash_args(tc.get('arguments', ''))}"
            raw = tc.get("arguments")
            try:
                outer = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
            except (AttributeError, json.JSONDecodeError, ValueError):
                outer = {}
            name = outer.get("name") if isinstance(outer, dict) else None
            # Peel every wrapping layer a model adds (JSON string in a string,
            # or the use_tool call repeated inside its own arguments).
            from core.tools.builtin.lookup_tools import unwrap_arguments

            inner = unwrap_arguments(name or "", outer.get("arguments") if isinstance(outer, dict) else None)
            if not isinstance(name, str) or not name.strip() or name.strip() == "use_tool":
                problem = 'use_tool needs name="<tool>" and arguments={...}. Call lookup to find the tool.'
            elif not isinstance(inner, dict):
                problem = "use_tool arguments must be a JSON object of the tool's parameters."
            else:
                unwrapped = {**tc, "name": name.strip(), "arguments": json.dumps(inner or {})}
                self._wrapped[tc["id"]] = tc
                out.append(unwrapped)
                continue
            await self._reject(tc, transcript_msg=f"Error: {problem}", event_msg=f"Error: {problem}", event_args={})
        return out

    async def _correct_names(self, calls: list[dict], active_tools: list[str]) -> list[dict]:
        """H1: rewrite known hallucinated names, reject unknown ones.

        Aliases are recorded as notes keyed by call id so the caller can prefix
        the correction onto the eventual tool result — a role=system
        mid-conversation note is stripped by normalize_for_openrouter (and
        Ollama's one-system rule), so the correction has to travel back on the
        tool-role message that the provider keeps verbatim.
        """
        valid: list[dict] = []
        for tc in calls:
            tc["name"] = tc["name"].strip()
            aliased = _TOOL_ALIASES.get(tc["name"])
            # Only apply the alias if the target is registered, NOT disabled,
            # AND in the session's active_tools. Without the active-tools check,
            # an alias silently promotes a tool past the active-set gate (e.g.
            # scout didn't pick it, but the model hallucinated a matching name).
            # The is_disabled gate is defense-in-depth: the monotonic allowlist
            # already filters disabled, but an alias is exactly the kind of
            # back-channel that could resurrect one if a future refactor forgets.
            if (
                aliased
                and self._registry.exists(aliased)
                and not self._registry.is_disabled(aliased)
                and aliased in active_tools
            ):
                original_name = tc["name"]
                logger.info("tool.aliased: %s -> %s", original_name, aliased)
                tc["name"] = aliased
                self._note(tc, f"[note: tool name aliased {original_name} → {aliased}]")
                self._emit_intercepted(aliased, "aliased", f"model called '{original_name}'")
            if not self._registry.exists(tc["name"]):
                logger.warning("Hallucinated tool '%s' — not in registry", tc["name"])
                hint = _build_hallucinated_tool_hint(tc["name"], self._registry)
                full_error = f"Error: Tool '{tc['name']}' does not exist. {hint}"
                # The user benefits from seeing the full hint the agent was
                # given, not just "does not exist" — so the event carries it too.
                self._emit_intercepted(tc["name"], "rejected", "unknown tool name")
                await self._reject(tc, transcript_msg=full_error, event_msg=full_error, event_args={})
                continue
            valid.append(tc)
        return valid

    async def _parse_and_validate(
        self, calls: list[dict], *, finish_reason: str | None = None, model: str = ""
    ) -> list[dict]:
        """C3 (JSON arguments parse) + H4 (required parameters present)."""
        parsed_calls: list[dict] = []
        for tc in calls:
            raw_args = tc["arguments"]
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args) if raw_args else {}
                except (json.JSONDecodeError, ValueError) as e:
                    if finish_reason == "length":
                        logger.warning(
                            "output_limit_tool_call: tool=%s model=%s arg_len=%d", tc["name"], model, len(raw_args)
                        )
                        await self._reject(
                            tc,
                            transcript_msg=(
                                "Error: the model's output limit was reached while it was writing the "
                                f"arguments for '{tc['name']}', so the call was cut off and did not run. "
                                "Do not retry the same call. Write the content in smaller parts: several "
                                "smaller file_write or file_edit calls, or a shorter argument."
                            ),
                            event_msg="Error: output limit reached mid tool call",
                            event_args={},
                        )
                        continue
                    logger.warning("Malformed tool arguments for '%s': %s", tc["name"], e)
                    await self._reject(
                        tc,
                        transcript_msg=(
                            f"Error: Could not parse arguments for tool '{tc['name']}'. "
                            f"JSON decode error: {e}. Please provide valid JSON arguments."
                        ),
                        event_msg=f"Error: Malformed JSON arguments: {e}",
                        event_args={},
                    )
                    continue
            else:
                parsed_args = raw_args if raw_args else {}

            # JSON parses `null`, `42`, `true`, `"path"` and `[]` happily; a
            # tool argument schema accepts none of them. Everything below —
            # the required-parameter membership test, _summarize_args, the
            # type coercion pass — assumes a dict, and outside any try, so a
            # scalar root ended the whole turn with a TypeError instead of a
            # repairable tool error. Refuse it the ordinary way.
            if not isinstance(parsed_args, dict):
                received = json.dumps(parsed_args, default=str)
                logger.warning("Tool '%s' arguments are not a JSON object: %s", tc["name"], received[:100])
                await self._reject(
                    tc,
                    transcript_msg=(
                        f"Error: Tool '{tc['name']}' arguments must be a JSON object; "
                        f"received: {received[:200]}. Retry with an object mapping "
                        f"parameter names to values."
                    ),
                    event_msg=f"Error: Arguments must be a JSON object; received: {received[:200]}",
                    event_args={},
                )
                continue

            tool_def = self._registry.get(tc["name"])
            if tool_def and tool_def.parameters:
                missing = [p for p in tool_def.parameters.get("required", []) if p not in parsed_args]
                if missing:
                    logger.warning("Tool '%s' missing required params: %s", tc["name"], missing)
                    schema_props = tool_def.parameters.get("properties", {})
                    param_hints = {
                        p: schema_props[p].get("description", schema_props[p].get("type", "unknown"))
                        for p in missing
                        if p in schema_props
                    }
                    await self._reject(
                        tc,
                        transcript_msg=(
                            f"Error: Tool '{tc['name']}' is missing required parameters: "
                            f"{', '.join(missing)}. "
                            f"Parameter details: {json.dumps(param_hints)}. "
                            f"You MUST retry this tool call with all required parameters included."
                        ),
                        event_msg=f"Error: Missing required parameters: {', '.join(missing)}",
                        event_args=_summarize_args(parsed_args),
                    )
                    continue

                # Argument type validation against the LIVE schema (spec
                # Feature 3, stage 1). Wrong-typed args used to reach the tool
                # and fail there — one whole round burned on a TypeError-shaped
                # error. Coerce the benign cases (numeric strings, "true");
                # reject the uncoercible with the expected type spelled out so
                # the model can fix the call in the same round.
                _notes_before = len(self._notes.get(tc.get("id", ""), []))
                type_error = _validate_arg_types(tool_def, parsed_args, notes=lambda t: self._note(tc, t))
                if type_error:
                    self._emit_intercepted(tc["name"], "rejected", type_error)
                    await self._reject(
                        tc,
                        transcript_msg=(
                            f"Error: Tool '{tc['name']}' argument type mismatch — {type_error}. "
                            "Retry with correctly typed arguments."
                        ),
                        event_msg=f"Error: Argument type mismatch: {type_error}",
                        event_args=_summarize_args(parsed_args),
                    )
                    continue
                for _new_note in self._notes.get(tc.get("id", ""), [])[_notes_before:]:
                    action = "stripped_params" if "unknown parameter" in _new_note else "coerced"
                    self._emit_intercepted(tc["name"], action, _new_note)

            parsed_calls.append({"tc": tc, "parsed_args": parsed_args})
        return parsed_calls

    def _count_rejection(self, name: str, event_msg: str) -> None:
        """Book a refused call in the turn record as `rejected`.

        The call never ran, so `calls` and `failures` stay put (`failures`
        means the tool is unreliable). Without this an unparseable or unknown
        call left no trace in the turn record at all (2026-12-07). Readers
        must accept an entry whose `calls` is 0.
        """
        turn = getattr(self._session, "turn", None)
        if turn is None:
            return
        preview = (event_msg or "rejected")[:300]
        entry = turn.tool_summary.setdefault(
            name, {"calls": 0, "failures": 0, "refusals": 0, "errors": [], "total_latency_ms": 0}
        )
        entry["rejected"] = int(entry.get("rejected") or 0) + 1
        previews = entry.setdefault("rejected_errors", [])
        if preview not in previews:
            previews.append(preview)
        attempts = turn.tool_summary_attempts
        while len(attempts) <= turn.retry_count:
            attempts.append({})
        a_entry = attempts[turn.retry_count].setdefault(name, {"calls": 0, "failures": 0, "refusals": 0})
        a_entry["rejected"] = int(a_entry.get("rejected") or 0) + 1

    async def _reject(self, tc: dict, *, transcript_msg: str, event_msg: str, event_args: dict) -> None:
        """Refuse one call: tell the model, tell the UI, count it as a failure.

        The failure hash is taken before `_refuse` normalises the arguments, so
        stuck detection still keys on what the model actually sent.
        """
        self._tool_failures.setdefault(tc["name"], []).append(_hash_args(tc.get("arguments", "")))
        self._stuck.mark_failure()
        self._count_rejection(tc["name"], event_msg)
        self._session.emit_event(
            {
                "type": "tool.call",
                "name": tc["name"],
                "arguments": event_args,
                "result": event_msg,
                "full_result": event_msg,
                "truncated": False,
                "was_error": True,
                "latency_ms": 0,
            }
        )
        self._refuse(tc, transcript_msg)


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------


class _CompactionController:
    """One turn's compaction budget, and the three ways a turn spends it.

    The state machine explicitly models repeated PROCESSING↔COMPACTING
    round-trips per turn (compaction_count in the state log); the old
    single-shot boolean meant a long turn that needed a second compaction died
    with compaction_failed even when the deliverable was one round away. Allow
    up to ATTEMPT_LIMIT, but require each compaction to actually shrink the
    context — `stalled()` — so a no-op compactor can't burn all attempts in a
    tight loop.

    The three callers differ only in why they fired and whether a failed
    compaction should leave the session parked in COMPACTING:

      critical   — utilization over the critical threshold before the call.
                   Stays in COMPACTING on failure; the caller breaks the turn
                   with compaction_failed and _finalize_turn reads the state.
      proactive  — the compiler's needs_compaction flag, fired once per turn
                   before anything is wrong. Always returns to PROCESSING: no
                   one downstream is going to classify this as a failure.
      overflow   — the provider itself rejected the request as too long.
                   Same parking rule as critical.
    """

    ATTEMPT_LIMIT = 3
    # Rounds between proactive compactions in one long turn. A turn that
    # works through a batch grows by one item every few rounds; compacting
    # every round would re-summarize constantly and spoil the prompt cache.
    PROACTIVE_GAP_ROUNDS = 8
    # New rows after a "nothing to summarize" refusal before the compactor
    # may be asked again. A fold of the live turn needs about four rows; eight
    # keeps a long turn from paying a refusal (a full transcript read) every
    # round.
    REFUSAL_RETRY_ROWS = 8

    def __init__(self, session: AgentSession, session_id: str):
        self._session = session
        self._session_id = session_id
        self.attempts = 0
        self._tokens_before_last: int | None = None
        self._awaiting_measure = False
        self._stalled = False
        self._refused = False
        # A refusal of a failed in-turn fold stays for the turn; a plain
        # "nothing to summarize" lapses once enough new rows exist.
        self._refused_sticky = False
        self._refused_at_rows: int | None = None
        self._floor_announced = False
        self._last_productive = False
        self._last_round: int | None = None
        # The live turn's root user row, set by run_agent once known, so the
        # compactor clamps to the real ask rather than guessing it.
        self.turn_user_msg_id: int | None = None

    def proactive_due(self, tool_round: int) -> bool:
        """Whether the compiler's needs_compaction flag should compact now.

        The first time in a turn, always. After that only when the last
        compaction worked — it ran, and the next compile measured it as
        having shrunk the context — and PROACTIVE_GAP_ROUNDS have passed.
        It used to be once per turn, so a long batch turn compacted once and
        then rode a ~140k-token window for two hours on view pruning alone.
        A compactor that failed or stalled hands over to the critical path,
        which keeps its attempt limit and stalled() guard.
        """
        if self._refused:
            return False
        if self.attempts == 0:
            return True
        if not self._last_productive or self._stalled or self._awaiting_measure or self._last_round is None:
            return False
        # A renewed round window restarts tool_round at 0; count that as due.
        return tool_round < self._last_round or tool_round - self._last_round >= self.PROACTIVE_GAP_ROUNDS

    @property
    def exhausted(self) -> bool:
        return self.attempts >= self.ATTEMPT_LIMIT

    @property
    def cannot_help(self) -> bool:
        """True once the compactor has said there is nothing it may summarize.

        A first turn is the whole of this case: the boundary clamps to the
        turn's root user row, nothing sits before it, and `compact_with_llm`
        returns without calling a summarizer at all. That is a refusal, not a
        failure — the compactor did not try and lose, it correctly declined —
        and the caller must not end the turn over it. Relief for a single
        long turn comes from the compiler's trim, which works.

        No longer sticky for the whole turn: the compactor can now fold the
        live turn's own finished rounds, so a turn that had nothing to fold
        may have plenty a few rounds later. `recheck_refusal()` voids the
        refusal once REFUSAL_RETRY_ROWS new rows exist. A failed fold of the
        live turn (`outcome.in_turn`) stays sticky as before.
        """
        return self._refused

    async def recheck_refusal(self) -> None:
        """Void a lapsed refusal. One COUNT query per round, only while a
        non-sticky refusal stands."""
        if not self._refused or self._refused_sticky or self._refused_at_rows is None:
            return
        try:
            rows = await asyncio.to_thread(db.count_messages, self._session_id)
        except Exception:
            logger.debug("refusal recheck failed for %s", self._session_id, exc_info=True)
            return
        if rows - self._refused_at_rows >= self.REFUSAL_RETRY_ROWS:
            logger.info(
                "Session %s: %d new rows since the compactor declined — it may be asked again",
                self._session_id,
                rows - self._refused_at_rows,
            )
            self._refused = False
            self._refused_at_rows = None

    def announce_floor(self) -> bool:
        """True the first time per turn — so a turn riding the trim floor
        logs and emits once instead of on every remaining round."""
        if self._floor_announced:
            return False
        self._floor_announced = True
        return True

    @property
    def can_help_with_overflow(self) -> bool:
        """Whether a provider overflow should come back to the loop for a
        compact-and-retry, or stay in the ladder as a fatal stream error.
        Once the compactor is spent or provably a no-op, re-sending the same
        oversized request can only fail the same way.

        Falling over is not a second rescue: the documented topology is a
        large cloud primary in front of a local fallback, so the ladder's
        next model usually has the *smaller* window. Trimming the request to
        the model that will receive it — which the loop now does from the
        moment it goes sticky — is the only thing that helps here."""
        return not (self.exhausted or self._stalled)

    @property
    def stalled(self) -> bool:
        """True when the last compaction failed to shrink the context.

        Retrying the compactor after it moved nothing is wishful; the caller
        bails to compaction_failed rather than burning the remaining attempts.

        Judged by `observe()` on the first compile *after* a compaction, not
        at the next trigger. Comparing the next trigger's size to the last
        pre-compaction size looked like the same test but never passed: both
        triggers sit at fixed thresholds, so the second is always at or above
        the first, and every long turn got exactly one compaction before
        dying with compaction_failed at attempt 1 of 3.
        """
        return self._stalled

    def observe(self, token_count: int) -> None:
        """Record a compile's size; the first one after a compaction is the
        measurement of whether that compaction did anything."""
        if not self._awaiting_measure or self._tokens_before_last is None:
            return
        self._awaiting_measure = False
        self._stalled = token_count >= self._tokens_before_last * 0.95

    async def run(
        self,
        payload,
        *,
        transition_reason: str,
        event_reason: str | None = None,
        restore_state_on_failure: bool = False,
        tool_round: int | None = None,
        count_success: bool = True,
    ) -> bool:
        """Compact once. Returns whether the compactor actually ran.

        count_success=False is for a repeat proactive compaction: a success
        then spends none of the attempt budget the critical and overflow
        paths depend on, while a failure still does."""
        from sessions import state_v2 as _sv2

        event: dict = {"type": "context.compacting"}
        if event_reason:
            event["reason"] = event_reason
        self._session.emit_event(event)
        try:
            _sv2.transition(self._session, _sv2.SessionStateV2.COMPACTING, transition_reason)
        except Exception as _e:
            logger.error("%s transition failed: %s", transition_reason, _e)

        self._tokens_before_last = payload.token_count
        self._awaiting_measure = True
        self._stalled = False
        # history_budget is what the compiler actually reserved for history
        # after the fixed prefix and the output reservation. Without it the
        # compactor falls back to a fraction-of-budget heuristic and keeps a
        # different amount than the compiler will accept on the next compile.
        outcome = CompactionOutcome()
        compacted = await compact_with_llm(
            self._session_id,
            payload.messages,
            history_budget=payload.history_budget,
            turn_user_msg_id=self.turn_user_msg_id,
            outcome=outcome,
        )
        # A refusal is not an attempt. No summarizer ran, nothing was spent,
        # and burning the attempt budget on it only walked a long first turn
        # to compaction_failed three rounds sooner.
        self._refused = not compacted and outcome.reason == NOTHING_TO_SUMMARIZE
        self._refused_sticky = False
        self._refused_at_rows = None
        if not compacted and outcome.in_turn:
            # A failed fold of the live turn's own rounds is the old refusal
            # case: keep the turn on the compiler's trim, stop compacting.
            # "Too few foldable rows" also reports in_turn, with the
            # NOTHING_TO_SUMMARIZE reason; that one lapses like any refusal.
            self._refused = True
            self._refused_sticky = outcome.reason != NOTHING_TO_SUMMARIZE
        if self._refused and not self._refused_sticky:
            try:
                self._refused_at_rows = await asyncio.to_thread(db.count_messages, self._session_id)
            except Exception:
                # Unknown baseline: keep the old sticky behaviour.
                logger.debug("row count at refusal failed for %s", self._session_id, exc_info=True)
        if not self._refused and (count_success or not compacted):
            self.attempts += 1
        self._last_productive = bool(compacted)
        if tool_round is not None:
            self._last_round = tool_round
        self._session.touch()  # keep the reaper honest — COMPACTING can take seconds
        if compacted or self._refused or restore_state_on_failure:
            try:
                pause_pending = not self._session.pause_event.is_set()
                _sv2.transition(
                    self._session,
                    _sv2.SessionStateV2.PAUSE_REQUESTED if pause_pending else _sv2.SessionStateV2.PROCESSING,
                    "compact-done-paused" if pause_pending else "compact-done",
                )
            except Exception as _e:
                logger.error("compact-done (%s) transition failed: %s", transition_reason, _e)
        return compacted


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------


async def run_agent(
    session_id: str,
    message: str,
    session: AgentSession,
    is_retry: bool = False,
    pre_saved: bool = False,
) -> None:
    """Main agent execution loop.

    Per turn: persist the user message, resolve the tool surface, then drive
    the tool loop — compile context, stream, salvage/validate/execute tool
    calls, repeat — until the model answers, suspends, or runs out of rounds.
    A loop that ended on tool results gets one final tools=None call so the
    turn closes with text addressed to the user.

    The loop body stays readable by delegating each concern to a collaborator
    that owns its own rules: `_ToolCallGate` (what may execute),
    `_CompactionController` (the turn's compaction budget), `StuckDetector`
    (are we going in circles), and `core.llm.stream_ladder` (retry/fallback,
    shared with the final-answer call). What remains here is the control flow
    those pieces hang off, and the exit classification —
    session.termination_reason — that every downstream hook reads.
    """
    registry = get_registry()
    client = get_llm_client()
    estimator = get_estimator()

    # The session's reasoning effort is fixed for the whole turn. The model's
    # chat template writes the effort at the start of the prompt, so a change
    # makes the server read the full conversation again; once per turn at most.
    reasoning_mod.set_session_effort(getattr(session, "reasoning_effort", None))
    # reasoning_effort_tool_rounds steps the effort down once, after round 1,
    # and never back up within the turn (same reason). Round 1 starts normal.
    reasoning_mod.reset_tool_rounds()

    # The incognito mark, for the whole turn and every task it starts. The
    # sinks that hold long-term data read it and refuse to write.
    from core import incognito as _incognito

    _incognito.set_turn(getattr(session, "incognito_root", None))
    # The file root too, for the reads a turn makes outside a tool call
    # (attachments in the context). Set on EVERY turn, not only incognito
    # ones: a turn can be started from another session's tool thread and
    # inherit that session's values, and the turn must carry its own.
    from core.tools import paths as _turn_paths

    _turn_paths.WORKSPACE_OVERRIDE.set(getattr(session, "workspace_override", None))

    _sched_priority, _sched_created_at = await _scheduling_identity(session, session_id)
    await _resolve_active_goal(session, session_id)

    # Save user message (skip on retry or when already persisted by the caller).
    # The manager locks current_turn_user_msg_id in at pre-save time so it
    # stays stable even if a queued message overwrites session.last_user_msg_id
    # mid-turn. compile_context and reflect read this to scope to this turn.
    if not is_retry and not pre_saved:
        _new_id = await asyncio.to_thread(db.add_message, session_id, "user", message)
        session.last_user_msg_id = _new_id
        session.current_turn_user_msg_id = _new_id
    _turn_user_msg_id = session.current_turn_user_msg_id
    session.touch()
    # Clear any prior turn's termination_reason — set freshly below at each exit path.
    session.termination_reason = None

    # The model that actually answered the round being saved — reassigned per
    # round from the stream outcome. Seeded here so the closure below can
    # never read it before the first round has landed.
    _stream_current_model = ""

    # Helper: save assistant/tool messages tagged with this turn's user msg id
    # so compile_context can render messages in logical-turn order even when
    # raw id ordering is jumbled by queued user messages arriving mid-turn.
    async def _save_turn_msg(role: str, content: str, **kwargs) -> int:
        # Off-loop: add_message also FTS-indexes the content inline — for a
        # 100KB tool result that's porter tokenization plus a write that can
        # block behind busy_timeout, all of which froze every session's SSE
        # when run on the event loop.
        meta = kwargs.pop("metadata", None)
        reasoning_model = kwargs.pop("reasoning_model", None)
        try:
            base = json.loads(meta) if meta else {}
        except Exception:
            base = {}
        if not isinstance(base, dict):
            base = {}
        if role == "assistant":
            # Which model produced this answer, and how long it took. Both
            # already exist at this point and both used to be thrown away on
            # replay: a reopened transcript could not say whether a reply came
            # from the primary model or a failover, or what it cost in time.
            # Metadata, not a column — no schema change.
            if _stream_current_model:
                base.setdefault("model", _stream_current_model)
            latency = kwargs.get("latency_ms")
            if latency is not None:
                base.setdefault("latency_ms", int(latency))
            # Which model thought it: the compiler echoes stored reasoning
            # only back to that same model. Usually equal to `model`, but the
            # final-answer path names its own.
            if kwargs.get("reasoning"):
                base.setdefault("reasoning_model", reasoning_model or _stream_current_model)
        else:
            kwargs.pop("reasoning", None)
        if _turn_user_msg_id is not None:
            base.setdefault("parent_user_msg_id", _turn_user_msg_id)
        if base:
            meta = json.dumps(base)
        return await asyncio.to_thread(db.add_message, session_id, role, content, metadata=meta, **kwargs)

    # Tool surface for this turn: scout's picks, widened and then narrowed by
    # rules the scout does not get to overrule.
    _prior_names = await asyncio.to_thread(_prior_turn_tool_names, session_id)
    scout_text, active_tools = _resolve_tool_surface(session, session_id, registry, prior_tool_names=_prior_names)

    # Effective model: per-session override (for workers) or global default.
    # Resolved per-round inside the loop so an in-turn switch_model call
    # actually takes effect on subsequent rounds (the override is a string
    # field on `session`, mutated by the model_mgmt extension).
    _baseline_model = settings.llm_model

    def _resolve_effective_model(on_fallback: bool = False) -> tuple[str, bool, bool]:
        """The model the next request will actually reach, and its modalities.

        `on_fallback` is the turn's sticky failover flag. Once the ladder has
        fallen over, every remaining request in the turn is dispatched to
        settings.fallback_model, so the context budget, the output cap, the
        vision/audio capabilities and the compiler's model_name all have to
        come from that model and not from the primary we stopped calling.
        session.model_override is deliberately left alone: a failover is a
        per-turn detour, not the session-level switch the override means.
        """
        raw = session.model_override or settings.llm_model
        if on_fallback and settings.fallback_model:
            raw = settings.fallback_model
        resolved_id = client.router.registry.resolve_model_id(raw)
        if resolved_id != raw:
            logger.info("Session %s: resolved model '%s' -> '%s'", session_id, raw, resolved_id)
        info = client.router.registry.get_model_info(resolved_id)
        return (
            resolved_id,
            (info.supports_vision if info else False),
            (info.supports_audio if info else False),
        )

    effective_model, model_supports_vision, model_supports_audio = _resolve_effective_model()
    _last_effective_model = effective_model

    # Model-derived context budget (audit P2) and output cap: settings values
    # are fallbacks, not global truths — a 1M-context model should not
    # silently run at the fallback size. Derivation lives in
    # core/llm/budget.py (shared with the context introspection endpoint so
    # the status bar and the agent agree). Registry catalog lookup, no
    # network; both honor settings.context_auto.
    #
    # A model pulled onto the host after startup isn't in the registry yet,
    # which silently drops the budget to the manual fallback — small enough
    # to make every turn die in the compiler. Refresh once before deriving.
    if await ensure_model_known(effective_model):
        effective_model, model_supports_vision, model_supports_audio = _resolve_effective_model()
        _last_effective_model = effective_model
    _model_budget: int | None = derive_model_budget(effective_model)
    _max_output: int = derive_max_output(effective_model)

    # Tool loop state
    _roots = _workspace_roots(session)
    from core.scout import filehint as _filehint_mod

    stuck = StuckDetector(
        resolve_path=lambda p: _resolve_in_roots(p, _roots),
        file_hint_shown=lambda p: _filehint_mod.hint_delivered(session_id, p, _roots),
    )
    tool_failures: dict[str, list[str]] = {}
    nudges_fired: set[str] = set()  # one harness nudge per pattern per turn
    gate = _ToolCallGate(
        registry=registry,
        session=session,
        save_turn_msg=_save_turn_msg,
        stuck=stuck,
        tool_failures=tool_failures,
    )
    did_tool_calls = False
    _action_claim_checked = False
    _turn_root_from_user: bool | None = None  # read once, on first need
    _sources_checked = False
    compaction = _CompactionController(session, session_id)
    compaction.turn_user_msg_id = _turn_user_msg_id
    _routing_requested_model = effective_model
    _routing_failure_reason = None
    _tried_fallback = False  # sticky per-turn: once we fail over, stay on fallback for all remaining rounds
    _last_usage = None  # local tracker — avoids reading shared client.last_usage across sessions
    # Counter for "stuck + told to call ask_user but did not" consecutive rounds.
    # Without a cap, an LLM that ignores the ask_user nudge keeps the loop
    # spinning indefinitely (observed: 16 nudges in a row before the agent
    # self-corrected). After STUCK_ASK_USER_LIMIT consecutive nudge-and-continue
    # rounds, fall through to the same "summarize and stop" break path used
    # when ask_user isn't available.
    _stuck_ask_user_continues = 0
    STUCK_ASK_USER_LIMIT = 3

    # Counter for max_tokens-truncation continuations. When the LLM reports
    # finish_reason="length" (Ollama: done_reason="length") with no tool calls
    # and visible content, we save the partial assistant message, inject a
    # system reminder, and let the loop iterate so the model can finish its
    # thought. Capped to prevent a runaway "model wants to write forever"
    # case from spinning the loop indefinitely.
    _length_continuation_count = 0
    LENGTH_CONTINUATION_LIMIT = 2

    # A reply that spent the whole output budget on reasoning (finish_reason
    # "length", no answer, no tool call) gets one retry per turn at low
    # effort. Token counts of the failed tries feed the closing row.
    _reasoning_cap_tokens: list[int] = []
    _reasoning_low_next = False

    # Round checkpoint (ARC-3 sweep finding #2, then the 2026-12-08 limits
    # pass): `max_tool_rounds` is a checkpoint, not a ceiling. A window that
    # ran tools renews whenever `_round_renewal_refusal` passes (no stop, no
    # error, no stuck spiral, no queued user message, goal budget left). There
    # is no count of renewals; MAX_ROUNDS_PER_TURN bounds the turn instead.
    _round_cap_continues = 0
    # True only for the round the harness itself took the tools away on. The
    # model answering in prose there is obeying an instruction, not reporting
    # that the task is finished, so that round's tool-less reply must never be
    # filed as "complete".
    _forced_synthesis = False
    # The current window has executed at least one tool round. A renewal is
    # payment for observed progress: an empty or tool-less response must not
    # buy one.
    _window_did_tool_calls = False

    # Forced follow-ups used this turn (spec Feature 9). Bounded by
    # settings.forced_followup_max_per_turn so a genuinely finished task is
    # never looped. _followup_pending tracks a fired nudge whose outcome
    # (acted / re-idled) hasn't been recorded yet.
    _forced_followups = 0
    _followup_pending = False
    # Set once a goal_complete call closes a goal this turn. The agent has
    # said the work is done; a closing offer after that is not abandoned
    # work, and a forced follow-up would answer it on the user's behalf.
    _goal_completed_this_turn = False
    # (tool name, succeeded) for every call this turn; read by the
    # set_reminder-only exemption from the forced follow-up.
    _turn_tool_results: list[tuple[str, bool]] = []

    # One extra pass for a correction that landed after the last compile. The
    # rapid-fire combiner rewrites the running turn's user row in place and
    # queues nothing; mid-loop that is free (the next round re-compiles), but a
    # text-only final answer ends the turn without re-reading, and the combined
    # row then has an assistant message after it, so the orphan sweep never
    # flags it either. Bounded to one: the pass exists to let the model address
    # the amendment, not to chase a user who keeps typing.
    _final_answer_rereads = 0
    FINAL_ANSWER_REREAD_LIMIT = 1
    _compiled_user_row_version = turn_state(session).user_row_version

    # Last compiled prompt size (F13, field case 17683100ecf8): the only
    # token number the window actually constrains. One round stale by
    # construction — the status is built before this round's compile.
    _last_context_tokens: int | None = None
    _round_prompt_tokens = 0
    _round_cache_read = 0
    # One agent.turn_cold line per turn, on its first answered call.
    _turn_cold_logged = False

    # Surface RLM runs that ended after their turn died. A cancel or budget
    # teardown abandons the in-flight rlm_process dispatch, so the engine's
    # result — partial answer, iteration count, continue_from pointer — lands
    # nowhere (field case 2ccb9af9: 88 iterations visible only as a sidebar
    # "failed" chip). One compact system note per orphaned depth-0 run.
    if getattr(settings, "rlm_enabled", False):
        try:
            for _orphan in await asyncio.to_thread(db.get_unsurfaced_rlm_runs, session_id):
                _preview = (_orphan.get("answer_preview") or "").strip()
                _note = (
                    f"[background note] rlm_process run {_orphan['run_id']} ended after a "
                    f"previous turn was torn down: status={_orphan['status']}, "
                    f"{_orphan['iterations']} iterations, {_orphan['subcalls']} sub-calls."
                )
                if _preview:
                    _note += f" Partial answer preview: {_preview[:400]}"
                _note += (
                    f" (full trace: {_orphan['run_dir']}/trace.jsonl; to build on the partial "
                    f'work call rlm_process with continue_from="{_orphan["run_id"]}")'
                )
                await asyncio.to_thread(db.add_message, session_id, "system", _note)
                await asyncio.to_thread(db.mark_rlm_run_surfaced, _orphan["run_id"])
        except Exception:
            logger.debug("orphaned-RLM surfacing failed", exc_info=True)

    # Two numbers, not one. `tool_round` indexes the CURRENT window
    # (0..max_tool_rounds-1) and is what decides the tools-disabled terminal
    # round; `_rounds_spent` counts every round this turn has actually
    # consumed, across every window, and is what the periodic in-turn checks
    # key on. They used to be the same variable, so a renewal reset the goal
    # budget checkpoint cadence along with the window.
    tool_round = 0
    _rounds_spent = 0
    while tool_round < settings.max_tool_rounds and _rounds_spent < MAX_ROUNDS_PER_TURN:
        # --- Pre-round checks ---
        _gate_action = await _pre_round_gate(session, session_id, _rounds_spent)
        if _gate_action == "return":
            return
        if _gate_action == "break":
            break

        # A scout plan that missed the turn's start (plan mode, core/scout/
        # plan.py) joins here, at a round boundary, as an injected harness
        # row: never a turn root, never a user turn.
        try:
            from core.scout import plan as _scout_plan

            await asyncio.to_thread(_scout_plan.deliver_late_plan, session_id, _turn_user_msg_id)
        except Exception:
            logger.debug("late scout plan delivery failed", exc_info=True)

        # --- Round-budget renewal, decided BEFORE the terminal round ---
        # The next round is this window's tools-disabled synthesis round. If
        # an authorized renewal is still available, spend it here. The branch
        # that used to do this sat AFTER tool execution, so reaching it needed
        # the round that just executed tools to be the round tools had been
        # taken away on: a provider that honours tools=None answers in prose
        # instead, the loop reads "no tool calls" as done, and a 50-round turn
        # ended at 50 with round_cap_auto_continue untouched (measured: 6 LLM
        # calls, 0 renewals, termination_reason="complete").
        if tool_round >= settings.max_tool_rounds - 1 and _window_did_tool_calls:
            # The hard ceiling is counted against every round the turn has
            # spent; the round at MAX_ROUNDS_PER_TURN - 1 is the turn's own
            # tools-disabled synthesis round, so no window opens past it.
            if _rounds_spent >= MAX_ROUNDS_PER_TURN - 1:
                _refusal = f"per-turn round ceiling reached ({MAX_ROUNDS_PER_TURN})"
            else:
                _refusal = await _round_renewal_refusal(session, session_id, stuck)
            if _refusal is None:
                _round_cap_continues += 1
                await _grant_round_renewal(
                    session,
                    session_id,
                    granted=_round_cap_continues,
                    rounds_spent=_rounds_spent,
                )
                tool_round = 0
                _window_did_tool_calls = False
                continue
            logger.info(
                "Session %s: round window spent at round %d (%d total) — no renewal: %s",
                session_id,
                tool_round,
                _rounds_spent,
                _refusal,
            )

        # Re-resolve the effective model each round so an in-turn switch_model
        # call (which writes session.model_override) actually moves the next
        # round's LLM call to the new provider/model — and so a turn that has
        # already failed over compiles for the fallback it is now talking to.
        effective_model, model_supports_vision, model_supports_audio = _resolve_effective_model(_tried_fallback)
        if effective_model != _last_effective_model:
            # Same registry-miss guard as at turn start: an in-turn switch to
            # a freshly pulled model must not land on the manual fallback.
            if await ensure_model_known(effective_model):
                effective_model, model_supports_vision, model_supports_audio = _resolve_effective_model(_tried_fallback)
            _model_budget = derive_model_budget(effective_model)
            _max_output = derive_max_output(effective_model)
            # A failover is not a model switch the user made: the ladder has
            # already emitted stream.fallback, and a model_divider row reads
            # from session.model_override, which a failover never touches.
            if not _tried_fallback:
                await _announce_model_switch(
                    session, session_id, _last_effective_model, effective_model, _baseline_model
                )
            _last_effective_model = effective_model

        # A background job (job_start) that ended since the last round gets one
        # system row, so the agent learns about it without polling. Kept like
        # any other row: the result is part of the record, not a one-round hint.
        _job_notice = await asyncio.to_thread(_finished_job_notice, session_id)
        if _job_notice:
            await asyncio.to_thread(db.add_message, session_id, "system", _job_notice)
            logger.info("Session %s: finished-job notice at round %d", session_id, tool_round)

        # Build context (resource status is dynamic — includes remaining tool rounds).
        # Both run off-loop: resource status aggregates token_usage, and
        # compile_context loads the full message history + tokenizes — per
        # round, this was the single heaviest synchronous block on the loop.
        effective_budget = session.context_budget_override or _model_budget or settings.context_budget
        resource_status = await asyncio.to_thread(
            _build_resource_status,
            session_id,
            estimator,
            tool_round,
            context_budget=effective_budget,
            context_tokens=_last_context_tokens,
            rounds_spent=_rounds_spent,
            renewable=True,
        )
        # Read before the compile, not after: a combine landing while the
        # compiler is reading rows may or may not make it into this payload, and
        # an extra pass is recoverable where a dropped correction is not.
        _compiled_user_row_version = turn_state(session).user_row_version
        # Same reasoning for a mid-turn correction: one that lands after this
        # read is not in the payload, so it may interrupt the call below.
        _compiled_steer_seq = getattr(session, "user_steer_seq", 0)
        payload = await asyncio.to_thread(
            compile_context,
            session_id=session_id,
            tool_schemas=registry.get_schemas(active_tools),
            scout_report_text=scout_text,
            resource_status=resource_status,
            supports_vision=model_supports_vision,
            supports_audio=model_supports_audio,
            context_budget=effective_budget,
            max_output_tokens=_max_output,
            model_name=effective_model,
            turn_user_msg_id=_turn_user_msg_id,
        )

        _last_context_tokens = payload.token_count
        compaction.observe(payload.token_count)
        await compaction.recheck_refusal()

        # Context health check
        utilization = payload.token_count / max(effective_budget, 1)
        if utilization > settings.context_critical_threshold:
            if not compaction.exhausted and not compaction.stalled and not compaction.cannot_help:
                logger.warning(
                    "Context critical (%.0f%%), attempting compaction-retry %d/%d",
                    utilization * 100,
                    compaction.attempts + 1,
                    compaction.ATTEMPT_LIMIT,
                )
                if await compaction.run(
                    payload, transition_reason="compact-critical", event_reason="critical_threshold"
                ):
                    continue  # re-compile context, retry same round
            if compaction.cannot_help:
                # The compactor refused, it did not fail: on a single long
                # turn there is nothing older than the root ask that it is
                # allowed to fold. Killing the turn here killed work
                # compaction was never going to save — and the compiler has
                # already fitted history into its own budget and pinned an
                # id-addressable trim notice, so this request is sendable.
                # Utilization sits above the threshold because the output
                # reservation is what is left, not because history overflows:
                # on a 192k window any max_output under ~26.8k trips it, and
                # a full first turn at 8,192 measured 0.936 with nothing
                # wrong. Send it.
                if compaction.announce_floor():
                    logger.warning(
                        "Context at %.0f%% on a turn compaction cannot help (nothing older than the "
                        "live turn to summarize) — continuing on the compiler's trim",
                        utilization * 100,
                    )
                    session.emit_event(
                        {
                            "type": "context.trim_floor",
                            "utilization": round(utilization, 3),
                            "trimmed": payload.metadata.messages_trimmed,
                        }
                    )
            else:
                # Compaction failed, made no progress, or attempts exhausted — break with error
                logger.warning("Context critical (%.0f%%) after compaction, breaking", utilization * 100)
                session.emit_event({"type": "context.reset"})
                session.emit_event(
                    {
                        "type": "stream.error",
                        "error": f"Context full ({utilization:.0%}). Compaction insufficient.",
                    }
                )
                session.termination_reason = "compaction_failed"
                break

        # Proactive compaction stays single-shot relative to the critical/
        # overflow paths: once a forced compaction has run this turn, the
        # critical path above owns further attempts.
        #
        # It still counts against the per-turn attempt budget and still records
        # the pre-compaction size. Without that, a compactor that fails to
        # shrink the context (e.g. the historical compacted_up_to=0 bug)
        # re-fires every tool round for the whole turn; counting it hands any
        # further attempts to the critical path above, which enforces the
        # stalled() guard and the attempt limit.
        #
        # A refusal costs no attempt, so `attempts == 0` alone would re-run
        # the compactor — a full transcript read — on every round of a turn
        # it has already said it cannot help with.
        #
        # A compaction that ran re-compiles this same round: `payload` was
        # built before the fold, and sending it anyway paid for the summary
        # and then shipped the full pre-fold history one more time. The
        # recompiled round is not due again (attempts counted, _last_round is
        # this round), so this cannot loop; a refusal or failure falls through
        # and sends the payload it has.
        if payload.needs_compaction and compaction.proactive_due(tool_round):
            if await compaction.run(
                payload,
                transition_reason="compact-proactive",
                restore_state_on_failure=True,
                tool_round=tool_round,
                count_success=compaction.attempts == 0,
            ):
                continue

        # Normalize for provider
        messages = payload.messages
        model = effective_model
        _provider = client.resolve_provider(model)
        if _provider in OPENAI_FORMAT_PROVIDERS:
            messages = normalize_for_openrouter(messages)
            messages = attach_cache_breakpoints(messages, model, _provider, payload.static_prefix_chars)

        # --- LLM call ---
        # Keep tools available throughout the loop so the model can chain
        # (e.g. discover_tools → search_web → answer). Only force tools=None
        # on the absolute last round to guarantee a text response. The
        # "LAST ROUND (tools disabled)" copy in resource_status (tier at
        # remaining==1) already tells the model what to do — no second
        # compile needed.
        #
        # Reaching here with the window spent means the renewal check above
        # declined, so this really is forced synthesis: remember it, because
        # the prose it produces is an instruction being obeyed, not a report
        # that the work is done.
        stream_tools = payload.tools
        _forced_synthesis = tool_round == settings.max_tool_rounds - 1 or _rounds_spent >= MAX_ROUNDS_PER_TURN - 1
        _loop_break_round = stuck.force_text
        stuck.force_text = False
        if _forced_synthesis or _loop_break_round:
            stream_tools = None

        # --- Stream with retry/fallback ---
        # _tried_fallback is declared before the outer loop (per-turn sticky).
        # If we already fell back this turn, skip straight to the fallback model
        # rather than re-attempting the rate-limited primary on every round.
        # Past round 1 the turn runs at reasoning_effort_tool_rounds (when
        # set), one-way: the flag is never cleared before the next turn.
        if _rounds_spent >= 1:
            reasoning_mod.enter_tool_rounds()
        # The retry after a reasoning-cap reply runs this one call at low
        # effort, then the round's own effort comes back (the session's
        # choice, the tool-round effort or the Primary one). Same model.
        _low_effort_call = _reasoning_low_next
        _reasoning_low_next = False
        _call_effort = reasoning_mod.call_effort("low") if _low_effort_call else contextlib.nullcontext()
        _round_effort = "low" if _low_effort_call else reasoning_mod.effort_for(model)
        _main_started = getattr(session, "main_call_started", None)
        if isinstance(_main_started, asyncio.Event) and not _main_started.is_set():
            _main_started.set()
        with _call_effort:
            outcome = await _stream_unless_corrected(
                session,
                since_seq=_compiled_steer_seq,
                after_s=float(getattr(settings, "steer_interrupt_stream_after_s", 10) or 0),
                call=lambda: stream_with_failover(
                    client=client,
                    session_id=session_id,
                    emit=session.emit_event,
                    on_activity=session.touch,
                    messages=messages,
                    base_messages=payload.messages,
                    static_prefix_chars=payload.static_prefix_chars,
                    tools=stream_tools,
                    model=settings.fallback_model if _tried_fallback else model,
                    max_output_cap=payload.effective_max_output,
                    goal_id=session.active_goal_id,
                    sched_created_at=_sched_created_at,
                    sched_priority=_sched_priority,
                    tried_fallback=_tried_fallback,
                    requested_model=_routing_requested_model if _tried_fallback else effective_model,
                    failure_reason=_routing_failure_reason,
                    # Only worth surfacing while we can still act on it; once the
                    # budget is spent an overflow is just another fatal stream error.
                    surface_context_overflow=compaction.can_help_with_overflow,
                ),
            )
        if outcome is None:
            # The user sent a correction while the model was still writing an
            # answer to the old ask. The whole reply is dropped, tool calls
            # included (never a partial list), nothing is saved, and the round
            # re-compiles with the correction in it. Not counted as a round.
            logger.info(
                "Session %s round %d: user correction arrived mid-generation — call cancelled, re-compiling",
                session_id,
                tool_round,
            )
            session.emit_event({"type": "stream.reset", "discard_partial": True, "reason": "user_correction"})
            # One-shot round settings were spent on a call that did not
            # finish; the re-run round still owes them.
            stuck.force_text = stuck.force_text or _loop_break_round
            _reasoning_low_next = _reasoning_low_next or _low_effort_call
            session.touch()
            continue
        _routing_requested_model = outcome.requested_model
        _routing_failure_reason = outcome.failure_reason
        # A round that failed over was compiled for another model than the
        # one that answered; its usage says nothing about the compile model.
        _failed_over_this_round = bool(outcome.tried_fallback and not _tried_fallback)
        _tried_fallback = outcome.tried_fallback
        _stream_current_model = outcome.model
        collected_content = outcome.content
        collected_tool_calls = outcome.tool_calls
        # Stored with whichever assistant row this round produces, and sent
        # back to the same model on later rounds (core/llm/reasoning.py).
        collected_reasoning = outcome.reasoning
        _stream_finish_reason = outcome.finish_reason
        # Per-round assistant latency measured from the attempt that actually
        # answered, not the cumulative time across retries.
        _round_started_at = outcome.started_at
        _last_usage = outcome.usage or _last_usage
        # This round's provider count, logged beside our own compiled count:
        # a gap between them is tokens the provider added, not Pernix
        # (session 7fdaf04b6918: 17k compiled, 77k billed on a paid model).
        _round_prompt_tokens = outcome.usage.prompt_tokens if outcome.usage else 0
        # Learn how far the cl100k estimate runs under this model's real count
        # (core/context/tokens.observe_ratio); the compiler reads it back
        # through model_factor, keyed by the same model it compiled for.
        if outcome.usage and not _failed_over_this_round:
            from core.context import tokens as _tokens_mod

            _tokens_mod.observe_ratio(effective_model, _last_context_tokens or 0, _round_prompt_tokens)
        _round_cache_read = outcome.usage.cache_read_tokens if outcome.usage else 0
        if not _turn_cold_logged and outcome.usage:
            # The prompt tokens the provider could not serve from its cache
            # on the turn's first answered call: the cost of the turn
            # boundary (thinking dropped, prior tool rows stubbed).
            _turn_cold_logged = True
            logger.info(
                "agent.turn_cold session=%s cold_tokens=%d prompt_tokens=%d cache_read=%d cause=%s",
                session_id,
                max(0, _round_prompt_tokens - _round_cache_read),
                _round_prompt_tokens,
                _round_cache_read,
                "failover" if _failed_over_this_round else "turn_boundary",
            )

        if outcome.context_overflow is not None:
            # The provider rejected the request as too long. Compact and
            # restart this tool round against a re-compiled context.
            #
            # restore_state_on_failure: a compactor that declined (summary
            # rejected by the compression gate) must hand the session back to
            # PROCESSING. Leaving it parked in COMPACTING meant a turn that
            # went on to succeed on the fallback model was still finalized
            # as COMPACTION_FAILED — workers got "# INCOMPLETE" and reflect
            # saw a false ceiling. The next compile measures the attempt
            # (stalled), and once the controller cannot help the ladder
            # keeps the overflow as a fatal stream error instead.
            #
            # When the ladder fell over inside THIS round, `payload` was
            # compiled for the primary and its history_budget is the wrong
            # target: the model that just rejected the request is the
            # fallback, usually the smaller window of the two. Re-compile
            # first — the loop head above now resolves to the fallback and
            # the compiler trims history to fit it — and spend a compaction
            # attempt only if that still overflows.
            if _resolve_effective_model(_tried_fallback)[0] != effective_model:
                logger.warning(
                    "API context overflow in session %s right after failover; "
                    "re-compiling for the fallback model before compacting",
                    session_id,
                )
                continue
            logger.warning(
                "API context overflow in session %s, attempting compaction-retry %d/%d",
                session_id,
                compaction.attempts + 1,
                compaction.ATTEMPT_LIMIT,
            )
            await compaction.run(
                payload,
                transition_reason="compact-overflow",
                event_reason="api_overflow",
                restore_state_on_failure=True,
            )
            continue  # restart tool_round loop with compacted context

        if outcome.error:
            await _end_turn_on_stream_error(
                session=session,
                session_id=session_id,
                error=outcome.error,
                partial_content=collected_content,
                save_turn_msg=_save_turn_msg,
            )
            return

        # Only a successful provider response acknowledges the rows in this
        # request. A failed/overflowed call leaves delivery pending for recovery.
        await _acknowledge_delivery(session, payload)

        if _stream_finish_reason == "length" and not collected_content and not collected_tool_calls:
            # Not an empty answer: the output budget ran out while the model
            # was still thinking. Named here so the turn's log says why it
            # ended with nothing to show.
            logger.warning(
                "Session %s round %d: %s hit max_tokens with no answer and no tool call "
                "(%d reasoning chars) — reasoning consumed the output budget",
                session_id,
                tool_round,
                _stream_current_model,
                len(collected_reasoning or ""),
            )
            if getattr(settings, "reasoning_cap_retry", True):
                _reasoning_cap_tokens.append(
                    int(outcome.usage.completion_tokens) if outcome.usage else int(payload.effective_max_output or 0)
                )
                if len(_reasoning_cap_tokens) == 1:
                    # One retry: a one-round note and low effort for the next
                    # call only. Nothing of this round is saved; the note is
                    # the only trace the model sees.
                    _note_meta = {"ephemeral_rounds": 1}
                    if _turn_user_msg_id is not None:
                        _note_meta["ephemeral_turn"] = int(_turn_user_msg_id)
                    await asyncio.to_thread(
                        db.add_message,
                        session_id,
                        "system",
                        "Harness note (not from the user): your last reply spent the whole output budget on "
                        "reasoning and produced no answer and no tool call. Reason briefly now, then make one "
                        "tool call or write the answer.",
                        metadata=json.dumps(_note_meta),
                    )
                    _reasoning_low_next = True
                    # A cap on a tools-off round retries with tools still off.
                    if _loop_break_round:
                        stuck.force_text = True
                    session.touch()
                    tool_round += 1
                    _rounds_spent += 1
                    continue
                # Two in a row: the retry ended the same way. Leave a row so a
                # parent or the worker stamp has text to read, and end the turn with its own
                # reason instead of a silent "complete".
                _n = max(_reasoning_cap_tokens)
                _cap_text = (
                    f"(no answer: the output budget was used up by reasoning on two calls in a row, {_n} tokens each)"
                )
                await _save_turn_msg("assistant", _cap_text)
                session.emit_event(
                    {
                        "type": "stream.done",
                        "usage": _last_usage.__dict__ if _last_usage else {},
                        "model": _stream_current_model,
                    }
                )
                session.termination_reason = "reasoning_cap"
                return
        elif collected_content or collected_tool_calls:
            # The limit is two caps in a row, not two per turn: a reply with
            # something in it resets the count for a later cap.
            _reasoning_cap_tokens.clear()

        # --- Length-truncation continuation ---
        if (
            _stream_finish_reason == "length"
            and not collected_tool_calls
            and collected_content
            and _length_continuation_count < LENGTH_CONTINUATION_LIMIT
        ):
            _length_continuation_count += 1
            await _continue_after_length_truncation(
                session=session,
                session_id=session_id,
                content=collected_content,
                reasoning=collected_reasoning,
                tool_round=tool_round,
                attempt=_length_continuation_count,
                limit=LENGTH_CONTINUATION_LIMIT,
                save_turn_msg=_save_turn_msg,
            )
            tool_round += 1  # this counts as a round consumed
            _rounds_spent += 1
            continue  # back to top of tool_round loop

        # --- Native-format tool-call salvage ---
        # A model that wrote its tool call into the text stream instead of the
        # structured field still made the call; the provider layer knows the
        # wire formats and turns it back into one. Only consulted when the
        # structured field came back empty — a correctly framed call wins.
        if not collected_tool_calls and collected_content and stream_tools is not None:
            salvaged = salvage_tool_calls(collected_content, registry.exists)
            if salvaged:
                logger.warning("Session %s: %s", session_id, salvaged.summary)
                collected_content = salvaged.content
                collected_tool_calls = salvaged.tool_calls

        # --- Response analysis ---
        if not collected_tool_calls:
            # A pending nudge answered with another tool-less reply = the
            # agent re-idled. Record before deciding whether to nudge again.
            if _followup_pending:
                _followup_pending = False
                await asyncio.to_thread(_record_followup_outcome, session, session_id, False)

            # A reply claiming work on a turn with no tool call. Graded live as
            # "Reran" with nothing run: the most trust-breaking failure left.
            # A turn opened by a worker notification or a schedule restates
            # work an earlier turn did; "no tool ran" is true and irrelevant.
            if _turn_root_from_user is None:
                _turn_root_from_user = await asyncio.to_thread(_turn_root_is_from_user, _turn_user_msg_id)
            if (
                not _action_claim_checked
                and _turn_root_from_user
                and collected_content
                and tool_round < settings.max_tool_rounds - 2
                and not session.cancel_requested
                and _claims_unbacked_action(collected_content, did_tool_calls)
            ):
                _action_claim_checked = True
                await _save_turn_msg("assistant", collected_content, reasoning=collected_reasoning)
                await asyncio.to_thread(
                    db.add_message,
                    session_id,
                    "system",
                    "No tool ran this turn, but your reply says something was done. If you meant this turn, do it "
                    "now with a tool and report the real result. If it happened in an earlier turn, say so in one "
                    "line. Do not repeat your reply.",
                )
                session.touch()
                collected_content = ""
                tool_round += 1
                _rounds_spent += 1
                continue

            # A cited source that no tool returned gets one chance to be fetched
            # or removed. Bounded per turn, and never on a tool-less round.
            _bad_refs = (
                _unsourced_refs(collected_content, payload.messages)
                if (
                    not _sources_checked
                    and collected_content
                    and stream_tools
                    and tool_round < settings.max_tool_rounds - 2
                    and not session.cancel_requested
                )
                else []
            )
            if _bad_refs:
                _sources_checked = True
                await _save_turn_msg("assistant", collected_content, reasoning=collected_reasoning)
                await asyncio.to_thread(
                    db.add_message,
                    session_id,
                    "system",
                    "Your reply cites sources that appear in no tool result or message: "
                    + ", ".join(_bad_refs)
                    + ". Fetch each one now with a tool and check that it says what you claim, or remove it. "
                    "If a tool cannot reach one, say so plainly. Then give the full corrected reply.",
                )
                session.touch()
                collected_content = ""
                tool_round += 1
                _rounds_spent += 1
                continue

            # Forced follow-up (spec Feature 9): the model narrated future work
            # ("Next, I'll…") and then went quiet. Ending the turn here means
            # paying for a full reflect retry to recover; one in-turn nudge is
            # strictly cheaper. The trigger is deliberately narrow — see
            # _announces_future_work — and bounded per turn.
            _followup_cap = max(0, int(getattr(settings, "forced_followup_max_per_turn", 1) or 0))
            # A turn whose only action was set_reminder, and whose only promise
            # is the alert, has handed the waiting to the reminder system,
            # which alerts the person. Not while a goal is open.
            _reminder_handoff = (
                _only_set_reminders(_turn_tool_results)
                and _promises_only_the_alert(collected_content)
                and not await asyncio.to_thread(_has_active_goal, session_id)
            )
            if (
                getattr(settings, "forced_followup_enabled", False)
                and not _goal_completed_this_turn
                and not _reminder_handoff
                and _forced_followups < _followup_cap
                and tool_round < settings.max_tool_rounds - 2
                and not session.cancel_requested
                and collected_content
                # A round that carried a mid-turn user message is the model
                # answering that person, and the person is right there. A nudge
                # here talks over them: 2026-11-07 (937fd96364ba) the user said
                # to pause, the agent agreed, and the goal-worded nudge read as an
                # override of that request — so it kept working.
                and not _round_answers_a_mid_turn_message(payload)
                and _announces_future_work(collected_content)
            ):
                _forced_followups += 1
                await _save_turn_msg("assistant", collected_content, reasoning=collected_reasoning)
                _nudge_text = await asyncio.to_thread(
                    _build_followup_nudge, session_id, collected_content, _forced_followups, _followup_cap
                )
                await asyncio.to_thread(db.add_message, session_id, "system", _nudge_text)
                session.emit_event(
                    {
                        "type": "turn.forced_followup",
                        "attempt": _forced_followups,
                        "max": _followup_cap,
                    }
                )
                logger.info(
                    "Session %s: forced follow-up %d/%d at round %d (model idled with future-intent tail)",
                    session_id,
                    _forced_followups,
                    _followup_cap,
                    tool_round,
                )
                _followup_pending = True
                session.touch()
                collected_content = ""
                tool_round += 1
                _rounds_spent += 1
                continue

            # No tool calls — model has responded. Save and finish.
            # Measured BEFORE the save: this is the row the reader sees the
            # answer in, so it is the row that has to carry what the answer
            # cost. The tool-round save below already did this.
            _round_latency_ms = int((time.monotonic() - _round_started_at) * 1000)
            if collected_content:
                await _save_turn_msg(
                    "assistant", collected_content, latency_ms=_round_latency_ms, reasoning=collected_reasoning
                )
            logger.info(
                "agent.round session=%s round=%d model=%s effort=%s latency_ms=%d tool_calls=0 content_chars=%d "
                "compiled_tokens=%d prompt_tokens=%d cache_read=%d (final)",
                session_id,
                tool_round,
                _stream_current_model,
                _round_effort or "default",
                _round_latency_ms,
                len(collected_content or ""),
                _last_context_tokens or 0,
                _round_prompt_tokens,
                _round_cache_read,
            )
            session.emit_event(
                {
                    "type": "stream.done",
                    "usage": _last_usage.__dict__ if _last_usage else {},
                    "model": _stream_current_model,
                }
            )
            session.touch()

            # The user amended this turn's message while the answer above was
            # streaming. Nothing else will ever read that amendment, so take one
            # more round: the next compile carries the combined row and this
            # answer, and the model gets to address what it missed.
            if (
                turn_state(session).user_row_version != _compiled_user_row_version
                and _final_answer_rereads < FINAL_ANSWER_REREAD_LIMIT
                and not session.cancel_requested
            ):
                _final_answer_rereads += 1
                logger.info(
                    "Session %s: user row %s changed after the last compile — re-reading before ending the turn",
                    session_id,
                    _turn_user_msg_id,
                )
                await asyncio.to_thread(
                    db.add_message,
                    session_id,
                    "system",
                    "[the user edited the message you were answering while you were "
                    "answering it — the current text is in the user turn above. Re-read "
                    "it and handle anything your answer missed. If the answer already "
                    "covers it, say so in one line.]",
                )
                session.emit_event({"type": "turn.late_correction", "message_id": _turn_user_msg_id})
                collected_content = ""
                collected_tool_calls = []
                # Deliberately not tool_round += 1: the harness asked for this
                # pass, so it must not spend the turn's round budget.
                continue

            # A tool-less reply on a round the harness disarmed is not evidence
            # the task finished — the resource status literally instructed the
            # model to stop calling tools and summarize. Keep the allowance
            # exhaustion typed so reflect's ceiling-loop guard and the worker
            # INCOMPLETE header both see the wall this turn hit.
            if _loop_break_round:
                session.termination_reason = "stuck_loop"
            else:
                session.termination_reason = "round_ceiling" if _forced_synthesis else "complete"
            return

        # --- Tool execution ---
        did_tool_calls = True
        _window_did_tool_calls = True

        # A pending nudge answered with tool calls = the nudge worked.
        if _followup_pending:
            _followup_pending = False
            await asyncio.to_thread(_record_followup_outcome, session, session_id, True)

        # NOTE: We save the assistant message AFTER admission below, so the
        # row can list every call the model proposed — the refused ones
        # included, because each refusal's tool-role answer needs a parent.

        # Stuck detection
        score, repeats = stuck.evaluate(
            collected_content, collected_tool_calls, tool_failures, registry, allowed_tools=active_tools
        )
        # One-time capability pointers queued by the detector (Signal 12's
        # rlm_process hint). Informational, not stuck-flow: they must not
        # touch score/repeats or the nudge budget.
        for _hint in stuck.pending_hints:
            await asyncio.to_thread(db.add_message, session_id, "system", _hint)
        stuck.pending_hints.clear()
        _stuck_action, _stuck_ask_user_continues = await _handle_stuck_signals(
            session_id=session_id,
            score=score,
            repeats=repeats,
            tool_calls=collected_tool_calls,
            active_tools=active_tools,
            nudges_used=_stuck_ask_user_continues,
            nudge_limit=STUCK_ASK_USER_LIMIT,
            turn_user_msg_id=_turn_user_msg_id,
            stuck=stuck,
        )
        if _stuck_action == "nudge-and-retry":
            # Don't break — let one more round run so the agent can ask.
            collected_content = ""
            collected_tool_calls = []
            continue
        if _stuck_action == "stop":
            # Its own wall, not the round budget: the stuck detector fires on
            # repetition, which happens at any round number. Reporting
            # round_ceiling here sent reflect chasing max_tool_rounds — one
            # worker was told to "split the task or raise the limit" after
            # dying at round 4 of a 500-round budget.
            session.termination_reason = "stuck_loop"
            break

        # Filter, correct and validate before anything executes.
        parsed_calls, notes_by_id = await gate.admit(
            collected_tool_calls, active_tools, finish_reason=_stream_finish_reason, model=_stream_current_model
        )
        # A refused call still shows the model meant other work this turn: it
        # counts against the set_reminder-only exemption as a failed call.
        _turn_tool_results.extend((name or "?", False) for name in gate.refused_names)

        # Save the assistant message with EVERY proposed call — admitted and
        # refused. Listing only the admitted ones orphaned each rejection's
        # tool-role row, and the compiler's `exclude_orphans` then deleted the
        # gate's corrective feedback from the next request; the model never
        # learned why its call was thrown away. Refused calls carry
        # `_rejected` so no reader counts them as executed.
        # Persist round latency so post-hoc diagnosis (which model is slow,
        # which round burned the budget) can read it from the DB without
        # re-deriving from event logs.
        validated_tool_calls = [item["tc"] for item in parsed_calls]
        proposed_tool_calls = gate.proposed_calls
        _round_latency_ms = int((time.monotonic() - _round_started_at) * 1000)
        await _save_turn_msg(
            "assistant",
            collected_content or "",
            tool_calls=json.dumps(proposed_tool_calls) if proposed_tool_calls else None,
            latency_ms=_round_latency_ms,
            reasoning=collected_reasoning,
        )
        # Now that the parent row exists, answer the calls it will never run.
        await gate.flush_rejections()
        logger.info(
            "agent.round session=%s round=%d model=%s effort=%s latency_ms=%d tool_calls=%d content_chars=%d "
            "compiled_tokens=%d prompt_tokens=%d cache_read=%d",
            session_id,
            tool_round,
            _stream_current_model,
            _round_effort or "default",
            _round_latency_ms,
            len(validated_tool_calls),
            len(collected_content or ""),
            _last_context_tokens or 0,
            _round_prompt_tokens,
            _round_cache_read,
        )

        # Execute the surviving calls, then persist, emit and account for
        # every result in one pass.
        _exec_started_at = time.monotonic()
        try:
            results = await _execute_round(parsed_calls, session=session, session_id=session_id, registry=registry)
        except BaseException as exc:
            # The assistant row above is already on disk. Answer its calls
            # before unwinding so the transcript never carries a tool_use
            # with no result (the compiler also repairs the view, but the
            # persisted row is what every later compile starts from).
            await _stub_unanswered_calls(
                parsed_calls,
                save_turn_msg=_save_turn_msg,
                exc=exc,
                session_cancel=_is_session_cancel(session),
                elapsed_s=int(time.monotonic() - _exec_started_at),
            )
            raise
        await _record_round_results(
            parsed_calls,
            results,
            session=session,
            notes_by_id=notes_by_id,
            save_turn_msg=_save_turn_msg,
            nudges_fired=nudges_fired,
            tool_failures=tool_failures,
            stuck=stuck,
            gate=gate,
            tool_round=tool_round,
            active_tools=active_tools,
        )
        if not _goal_completed_this_turn and _goal_completed(results):
            _goal_completed_this_turn = True
        _turn_tool_results.extend(
            (getattr(r, "tool_name", ""), not getattr(r, "was_error", False)) for r in results or ()
        )

        session.touch()

        # A round can end the turn without the loop deciding to: cancelled,
        # or suspended on ask_user / await_workers.
        if await _post_round_gate(
            session,
            session_id,
            tool_round=tool_round,
            model=effective_model,
            usage=_last_usage,
            save_turn_msg=_save_turn_msg,
        ):
            return

        collected_content = ""
        collected_tool_calls = []
        tool_round += 1
        _rounds_spent += 1
        # No renewal here any more: by the time a round has executed tools and
        # incremented past the cap, the window's terminal round is behind us —
        # which is exactly why this branch was unreachable for any provider
        # that honours tools=None. The decision now happens at the top of the
        # loop, before the terminal round is entered.

    # If we exit the tool loop without returning (max rounds hit, or stuck break),
    # make one final response call with tools=None to get a clean text answer.
    # Natural while-loop exhaustion wasn't tagged by an in-loop branch above —
    # classify it now so downstream hooks can tell "round ceiling" from "complete".
    if session.termination_reason is None:
        session.termination_reason = "round_ceiling"
    # The loop can exit in the very round the ladder fell over (round ceiling,
    # stuck break), which leaves effective_model on the primary while the
    # final answer is dispatched to the fallback. Resolve once more so the
    # compile below is sized for the model that will receive it.
    _final_model, model_supports_vision, model_supports_audio = _resolve_effective_model(_tried_fallback)
    if _final_model != effective_model:
        if await ensure_model_known(_final_model):
            _final_model, model_supports_vision, model_supports_audio = _resolve_effective_model(_tried_fallback)
        _model_budget = derive_model_budget(_final_model)
        _max_output = derive_max_output(_final_model)
        effective_model = _final_model
    if did_tool_calls and session.termination_reason != "compaction_failed":
        # A turn that broke on compaction_failed already emitted its error;
        # streaming a final answer against a context that is still over the
        # critical threshold either overflows again or raises
        # ContextBudgetError on the recompile, which overwrote the honest
        # termination reason with a generic agent-error.
        _last_usage = await _stream_final_answer(
            session=session,
            session_id=session_id,
            client=client,
            scout_text=scout_text,
            resource_status=resource_status,
            supports_vision=model_supports_vision,
            supports_audio=model_supports_audio,
            context_budget=session.context_budget_override or _model_budget or settings.context_budget,
            max_output=_max_output,
            model=effective_model,
            turn_user_msg_id=_turn_user_msg_id,
            save_turn_msg=_save_turn_msg,
            sched_created_at=_sched_created_at,
            sched_priority=_sched_priority,
            tried_fallback=_tried_fallback,
            requested_model=_routing_requested_model if _tried_fallback else effective_model,
            failure_reason=_routing_failure_reason,
            last_usage=_last_usage,
        )
        return

    session.emit_event(
        {
            "type": "stream.done",
            "usage": _last_usage.__dict__ if _last_usage else {},
            "model": effective_model,
        }
    )


async def _scheduling_identity(session: AgentSession, session_id: str) -> tuple[int, float]:
    """(priority, created_at) for the LLM semaphore's fairness ordering.

    Workers rank below their orchestrating parent. created_at lives on the DB
    row, not the in-memory AgentSession — the old `session.created_at` raised
    AttributeError on every turn, was swallowed, and age-based scheduling
    fairness never worked (every session ranked float("inf")).
    """
    priority = PRIORITY_WORKER if session.session_type == "worker" else PRIORITY_ORCHESTRATOR
    try:
        from datetime import datetime as _dt

        row = await asyncio.to_thread(db.get_session, session_id)
        created_at = _dt.fromisoformat((row or {}).get("created_at", "").replace("Z", "+00:00")).timestamp()
    except Exception:
        created_at = float("inf")
    return priority, created_at


async def _resolve_active_goal(session: AgentSession, session_id: str) -> None:
    """Stamp the live goal id on the session for token_usage attribution.

    Once per turn (plan 3b). Workers keep the id they inherited at spawn so a
    fan-out's spend lands on the parent's goal; everyone else re-resolves, so a
    goal created or completed between turns is respected.
    """
    if not settings.goals_enabled:
        return
    if session.session_type == "worker":
        # A worker owns no goal row, so re-resolving by owner would clear the
        # inherited id. But a rehydrated worker arrives with nothing to keep:
        # restore the attribution from the rows its own spend was billed to,
        # or the budget check in _pre_round_gate has nothing to guard on.
        if session.active_goal_id is None:
            try:
                from sessions.manager import _restore_worker_goal

                row = await asyncio.to_thread(db.get_session, session_id)
                session.active_goal_id = _restore_worker_goal(session_id, row or {})
            except Exception:
                session.active_goal_id = None
        return
    try:
        goal_row = await asyncio.to_thread(db.get_active_goal, session_id)
        session.active_goal_id = (goal_row or {}).get("id")
    except Exception:
        session.active_goal_id = None


async def _round_renewal_refusal(session: AgentSession, session_id: str, stuck) -> str | None:
    """None when the round window may be renewed, else why it may not.

    Everything here is a reason a fresh window would be wasted or unwanted,
    checked in the order that matters: an explicit stop first, then a human
    with something to say, then the goal's own ceiling. A renewal is authority
    to keep spending, so it is granted only when nothing objects.
    """
    if session.cancel_requested:
        return "cancel requested"
    if session.error is not None:
        return f"turn already errored ({session.error})"
    if getattr(stuck, "repeat_count", 0) >= 3:
        return "no progress — the stuck detector is repeating"
    # The user's words outrank the machine's, the same rule
    # _maybe_enqueue_goal_continuation follows: a queued message is direction
    # this turn cannot read, so end the turn and let it be read.
    if getattr(session, "pending_messages", None):
        return "a user message is queued for the next turn"
    if settings.goals_enabled and session.active_goal_id:
        try:
            exceeded = await asyncio.to_thread(_goal_budget_exceeded, session.active_goal_id)
        except Exception as _e:
            logger.debug("Round-renewal goal budget check failed: %s", _e)
            exceeded = None
        if exceeded:
            return f"goal budget spent ({exceeded})"
    return None


async def _grant_round_renewal(
    session: AgentSession,
    session_id: str,
    *,
    granted: int,
    rounds_spent: int,
) -> None:
    """Open a fresh round window and tell the model what it actually has left."""
    # A window holds max_tool_rounds - 1 tool rounds: its last slot is the
    # tools-off wrap-up, and the renewal fires just before it.
    fresh = max(1, settings.max_tool_rounds - 1)
    logger.info(
        "Session %s: round checkpoint after %d completed round(s) — renewal %d (%d fresh rounds)",
        session_id,
        rounds_spent,
        granted,
        fresh,
    )
    # No renewal count any more: the window renews at every checkpoint while
    # tool work progresses, up to the per-turn ceiling.
    total_left = max(0, MAX_ROUNDS_PER_TURN - rounds_spent)
    tail = (
        f"The window renews again at the next checkpoint while tool work keeps progressing; "
        f"{rounds_spent} rounds spent this turn, {total_left} left before the per-turn "
        f"limit of {MAX_ROUNDS_PER_TURN}."
    )
    # The budget-cut notice names goal_create too, but only after the turn
    # has ended, when no tool call can follow it. A renewal is the one point
    # where a long job is visibly outgrowing its turn AND the agent can still
    # act (2026-11-06: a 319-item ingest renewed, stopped, and waited).
    goal_hint = ""
    if settings.goals_enabled and not getattr(session, "active_goal_id", None):
        goal_hint = (
            " If the user handed you a long batch that will not fit in this turn, "
            "call goal_create(objective=..., continuation_budget=N) now so the "
            "harness carries it across turns instead of parking it."
        )
    await asyncio.to_thread(
        db.add_message,
        session_id,
        "system",
        f"[round budget renewed (checkpoint {granted}) — {fresh} "
        f"fresh tool rounds, granted because tool work is still progressing. Keep "
        f"working toward a finished task with verified state. {tail}{goal_hint}]",
    )
    session.emit_event(
        {
            "type": "turn.round_renewal",
            "granted": granted,
            "authorized": granted,
            "rounds": fresh,
            "rounds_spent": rounds_spent,
        }
    )
    session.touch()


async def _pre_round_gate(session: AgentSession, session_id: str, rounds_spent: int) -> str:
    """Decide whether the next tool round may start. "run" | "break" | "return".

    "break" leaves the loop through the final-answer path (the turn has work
    worth summarizing); "return" abandons it outright.

    `rounds_spent` is the turn's TOTAL rounds consumed, not the current
    window's index: the periodic goal-budget checkpoint below has to keep its
    cadence across a round-budget renewal, which resets the window index to 0.
    """
    # Cooperative cancellation checkpoint
    if session.cancel_requested:
        logger.info("Session %s: cancel requested, exiting agent loop", session_id)
        session.termination_reason = "cancelled"
        return "return"

    # In-turn goal budget checkpoint (audit P5): budgets used to be checked
    # only BETWEEN turns, so a single turn could overshoot token/time budgets
    # without bound. Every third round is enough — the between-turns check
    # remains the authoritative settlement.
    if settings.goals_enabled and session.active_goal_id and rounds_spent > 0 and rounds_spent % 3 == 0:
        try:
            exceeded = await asyncio.to_thread(_goal_budget_exceeded, session.active_goal_id)
        except Exception as _e:
            logger.debug("In-turn goal budget check failed: %s", _e)
            exceeded = None
        if exceeded:
            logger.info("Session %s: goal budget exceeded mid-turn (%s), ending turn", session_id, exceeded)
            session.emit_event({"type": "goal.budget_exceeded", "reason": exceeded})
            session.termination_reason = "budget_exhausted"
            return "break"

    # Pause checkpoint (for workers). The pause/resume round-trip is modelled
    # explicitly in the state machine: PROCESSING→PAUSE_REQUESTED (set by
    # pause_worker HTTP/tool) → PAUSED (observed here) → PROCESSING (on
    # resume). A cancel during pause wakes the loop and triggers the
    # CancelledError → CANCELLING path in _run_agent_safe.
    if not session.pause_event.is_set():
        from sessions import state_v2 as _sv2

        if _sv2._current_state(session) is _sv2.SessionStateV2.PAUSE_REQUESTED:
            try:
                _sv2.transition(session, _sv2.SessionStateV2.PAUSED, "pause-observed")
            except Exception as _e:
                logger.error("pause-observed transition failed: %s", _e)
        await session.pause_event.wait()
        if _sv2._current_state(session) is _sv2.SessionStateV2.PAUSED:
            try:
                _sv2.transition(session, _sv2.SessionStateV2.PROCESSING, "resume")
            except Exception as _e:
                logger.error("resume transition failed: %s", _e)
        # Re-check cancel after resume (cancel_worker may have fired while we
        # were paused).
        if session.cancel_requested:
            logger.info("Session %s: cancel observed after resume", session_id)
            session.termination_reason = "cancelled"
            return "return"

    return "run"


async def _post_round_gate(
    session: AgentSession,
    session_id: str,
    *,
    tool_round: int,
    model: str,
    usage,
    save_turn_msg,
) -> bool:
    """True when this round ended the turn. The caller returns immediately.

    Suspension (ask_user / await_workers) terminates as "complete", not as an
    error: the work is paused, not failed, and something outside the agent
    loop resumes it — a fresh prompt() for an answer, _resume_from_workers for
    workers.
    """
    if session.cancel_requested:
        logger.info("Session %s: cancel requested after tool round %d", session_id, tool_round)
        session.termination_reason = "cancelled"
        return True

    # ask_user pause: the user's answer arrives as a new manager.prompt() call
    # which continues this turn.
    if session.waiting_for_input:
        logger.info("Session %s: ask_user posted — suspending agent loop", session_id)
        await save_turn_msg("assistant", "I've asked you a question and am waiting for your response.")
    elif session.waiting_for_workers:
        # await_workers(suspend=True): the parent suspends until the watched
        # workers complete; resume is automatic via _resume_from_workers().
        logger.info("Session %s: workers-dispatched — suspending agent loop", session_id)
    else:
        return False

    session.emit_event({"type": "stream.done", "usage": usage.__dict__ if usage else {}, "model": model})
    session.termination_reason = "complete"
    return True


async def _announce_model_switch(
    session: AgentSession,
    session_id: str,
    previous: str,
    current: str,
    baseline: str,
) -> None:
    """Record a mid-turn model change everywhere the UI reads from.

    The SSE event drives a live "<orig> ⇄ <override>" indicator; the persisted
    model_divider row is what makes the switch still visible after a page
    reload, since live events are never replayed from the DB.
    """
    override_active = session.model_override is not None
    session.emit_event(
        {
            "type": "model.override",
            "from": baseline,
            "to": current if override_active else None,
            "active": override_active,
        }
    )
    logger.info(
        "Session %s: effective model changed mid-turn '%s' -> '%s' (override_active=%s)",
        session_id,
        previous,
        current,
        override_active,
    )
    try:
        await asyncio.to_thread(
            db.add_message,
            session_id,
            "model_divider",
            "",
            metadata=json.dumps({"from": previous, "to": current, "active": override_active, "baseline": baseline}),
        )
    except Exception as _e:
        logger.debug("model_divider persist failed: %s", _e)
    session.emit_event(
        {
            "type": "model.divider",
            "from": previous,
            "to": current,
            "active": override_active,
            "baseline": baseline,
        }
    )


def _resolve_tool_surface(
    session: AgentSession, session_id: str, registry, *, prior_tool_names: set[str] | None = None
) -> tuple[str, list[str]]:
    """Decide which tools this turn may call, and the scout text to prepend.

    Scout proposes; five rules dispose, in order: builtins are always present,
    the monotonic allowlist re-adds anything this session already used
    successfully, co-occurrence pulls in siblings, a scheduled job's
    allowed_tools (when set) intersects the result, and reflect's retry
    exclusions are subtracted last so they beat all four.
    """
    if settings.scout_first_turn_only:
        report = session.last_scout_report
        tools = frozen_surface(
            registry,
            allowlist=getattr(session, "tool_allowlist", None),
            excluded=session.turn.retry_excluded_tools,
        )
        if report and report.extra_tools:
            # A tool already on this session's list (a job's allow-list can
            # hold non-native tools) is not "outside" it.
            report = dc_replace(report, extra_tools=[t for t in report.extra_tools if t not in tools])
        return (report.to_system_prompt_section() if report else ""), tools
    # The prior-turn lookup is a transcript read; run_agent prefetches it
    # off-loop and hands it in so turn start does not block the event loop.
    if prior_tool_names is None:
        prior_tool_names = _prior_turn_tool_names(session_id)
    scout_report = session.last_scout_report
    if not scout_report:
        # No scout report available. Nothing to substitute: SOUL/RULES/SESSIONS
        # arrive via the compiler's fixed-prefix directives block on every
        # turn, so there is no identity to recover here — only the per-task
        # curation is missing, and no deterministic text can stand in for that.
        # A scheduled job's allow-list still applies — this path must not be
        # the one that hands a constrained cron run the full tool surface.
        names = set(t.name for t in registry.enabled_tools())
        # MCP tools are scout-curated by design (source="mcp" is not in the
        # builtin force-add): without a scout report they would ALL land in
        # the schema here, and a couple of connected servers can dwarf the
        # native surface. Keep only the ones this session has already used
        # successfully — proven need, deterministic set.
        _mcp_names = {t.name for t in registry.enabled_tools() if t.source == "mcp"}
        if _mcp_names:
            _used: set[str] = set()
            try:
                _used = {n for n in prior_tool_names if n in _mcp_names}
            except Exception as _e:
                logger.debug("MCP fallback allowlist lookup failed for %s: %s", session_id, _e)
            names -= _mcp_names - _used
        _allow = getattr(session, "tool_allowlist", None)
        if _allow:
            names &= set(_allow)
        return "", sorted(names)

    active: set[str] = set(scout_report.get_tool_names())
    # Always ensure core tools are available
    for t in registry.enabled_tools():
        if t.source == "builtin":
            active.add(t.name)
    # Monotonic allowlist: if the agent successfully used an extension tool in
    # a prior turn of this session, keep it in the schema. Prevents scout from
    # silently narrowing the surface between turns (e.g. dropping
    # install_package after a successful pip install), forcing the agent to
    # re-discover tools it has already proven it needs.
    try:
        for tname in prior_tool_names:
            # Skip disabled — a tool the user toggled off between turns must
            # NOT be re-promoted by the monotonic allowlist; otherwise
            # disabling a previously-used tool has no effect on the next turn.
            if registry.exists(tname) and not registry.is_disabled(tname):
                active.add(tname)
    except Exception as _e:
        logger.debug("Monotonic allowlist lookup failed for %s: %s", session_id, _e)
    # Pull in co-occurring siblings so e.g. spawn_worker brings
    # get_worker_result / check_workers / await_workers into the schema.
    active = registry.expand_cooccurrence(active)
    # Scheduled-job tool allow-list (E1, field case 0ba19fdbc823): when the
    # dispatching cron job declares allowed_tools, the schema is
    # intersected with it AFTER the builtin force-add, the monotonic allowlist
    # and cooccurrence expansion — a job's charter outranks all three. A tool
    # the model can't see is a tool it can't drift onto; the executor enforces
    # the same set as a backstop.
    allowlist = getattr(session, "tool_allowlist", None)
    if allowlist:
        dropped = active - set(allowlist)
        if dropped:
            logger.debug("Job allow-list dropped %d tools from schema: %s", len(dropped), sorted(dropped))
        active &= set(allowlist)
    # Retry effector (audit P1f): tools reflect disabled for this retry attempt
    # are removed from the schema entirely — overriding builtins and the
    # monotonic allowlist. The executor enforces this too.
    excluded = session.turn.retry_excluded_tools or set()
    if excluded:
        active -= excluded
    # Deterministic order for prompt cache
    return scout_report.to_system_prompt_section(), sorted(active)


async def _execute_round(parsed_calls: list[dict], *, session: AgentSession, session_id: str, registry) -> list:
    """Run one round's validated tool calls."""
    if not parsed_calls:
        return []
    # Announce before execution — tool.call is emitted only AFTER a tool
    # returns (it carries the result), so without this the user stares at a
    # static badge for the entire runtime of a slow bash/search call
    # wondering if it's stuck.
    for item in parsed_calls:
        session.emit_event(
            {
                "type": "tool.start",
                "name": item["tc"]["name"],
                "arguments": _summarize_args(item["parsed_args"]),
            }
        )
    return await execute_tool_round(
        [{"name": item["tc"]["name"], "arguments": item["parsed_args"]} for item in parsed_calls],
        context={"session_id": session_id},
        registry=registry,
    )


def record_tool_outcome(turn, result) -> None:
    """Fold one tool result into the turn's cumulative and per-attempt summaries.

    `failures` means the tool ran and failed. A policy refusal — the harness
    declining the call (job allow-list, retry exclusion, disabled tool,
    approval gate; see core.tools.executor.is_policy_refusal) — is counted as
    `refusals` with its own `refusal_errors` previews and never as a failure:
    synthesis and the reflect summary both read `failures` as "the tool is unreliable", which a refusal is not.
    The stuck detector still sees refusals (a model that keeps calling a
    forbidden tool IS stuck) — that is handled by the caller.

    By-design unavailability (core.tools.executor.is_unavailable — ask_user in
    an unattended session) is counted as `unavailable` for the same reason and
    is additionally netted out of the denominator by synthesis: a
    refusal at least means the model tried something it should not have, while
    an unavailable tool simply cannot apply here and says so.
    """
    from core.tools.executor import is_command_failure, is_miss, is_policy_refusal, is_unavailable

    refused = is_policy_refusal(result)
    unavailable = (not refused) and is_unavailable(result)
    # A negative lookup (core.tools.executor.is_miss) is the agent asking for
    # something that does not exist: counted as `misses`, previewed so reflect
    # can see the wrong ask, never a failure of the tool.
    miss = (not refused) and (not unavailable) and is_miss(result)
    # A shell command that ran and exited non-zero is counted as itself
    # (core.tools.executor.is_command_failure). It is an error the agent must
    # see, but `failures` means the TOOL is unreliable, and a reproduction
    # test that fails on purpose is no evidence of that.
    command_failed = (not refused) and (not unavailable) and (not miss) and is_command_failure(result)
    entry = turn.tool_summary.setdefault(
        result.tool_name,
        {"calls": 0, "failures": 0, "refusals": 0, "errors": [], "total_latency_ms": 0},
    )
    entry.setdefault("refusals", 0)  # summaries restored from before this key existed
    entry["calls"] += 1
    entry["total_latency_ms"] += result.latency_ms
    if refused:
        entry["refusals"] += 1
        preview = result.content[:300] if result.content else "refused"
        previews = entry.setdefault("refusal_errors", [])
        if preview not in previews:
            previews.append(preview)
    elif unavailable:
        entry["unavailable"] = int(entry.get("unavailable") or 0) + 1
    elif miss:
        entry["misses"] = int(entry.get("misses") or 0) + 1
        preview = result.content[:300] if result.content else "miss"
        previews = entry.setdefault("miss_errors", [])
        if preview not in previews:
            previews.append(preview)
    elif command_failed:
        entry["command_failures"] = int(entry.get("command_failures") or 0) + 1
        preview = result.content[:300] if result.content else "non-zero exit"
        previews = entry.setdefault("command_errors", [])
        if preview not in previews:
            previews.append(preview)
    elif result.was_error:
        entry["failures"] += 1
        err_preview = result.content[:500] if result.content else "unknown"
        if err_preview not in entry["errors"]:
            entry["errors"].append(err_preview)

    # Per-attempt view (C2): retry_count is the number of retries granted
    # so far, so it doubles as this attempt's zero-based index — it is
    # incremented by the gate retry (sessions/hooks.py) BEFORE the retry attempt re-enters here.
    attempt_idx = turn.retry_count
    attempts = turn.tool_summary_attempts
    while len(attempts) <= attempt_idx:
        attempts.append({})
    a_entry = attempts[attempt_idx].setdefault(result.tool_name, {"calls": 0, "failures": 0, "refusals": 0})
    a_entry.setdefault("refusals", 0)
    a_entry["calls"] += 1
    if refused:
        a_entry["refusals"] += 1
    elif unavailable:
        a_entry["unavailable"] = int(a_entry.get("unavailable") or 0) + 1
    elif command_failed:
        a_entry["command_failures"] = int(a_entry.get("command_failures") or 0) + 1
    elif result.was_error:
        a_entry["failures"] += 1


# Neutral on who cancelled: the session flag is also set by job
# timeouts, the parent-to-worker cascade and cancel_worker, not only the user.
CANCEL_STUB = "[cancelled before it finished. The call was stopped. Do not run it again unless asked.]"
CANCEL_STUB_TIMED = (
    "[cancelled after {elapsed}s, before it finished. The call was stopped. Do not run it again unless asked.]"
)


def _is_session_cancel(session) -> bool:
    """A deliberate cancel of this session's turn, as opposed to a shutdown drain."""
    if not getattr(session, "cancel_requested", False):
        return False
    try:
        from sessions.manager import get_manager

        return not getattr(get_manager(), "shutting_down", False)
    except Exception:
        return True


async def _stub_unanswered_calls(
    parsed_calls: list[dict],
    *,
    save_turn_msg,
    exc: BaseException,
    session_cancel: bool = False,
    elapsed_s: int | None = None,
) -> None:
    """Persist a tool row for every call in a round that died before
    `_record_round_results` ran, so the already-saved assistant `tool_calls`
    row is never left unanswered.

    A deliberate cancel gets its own wording and is not an error: the model
    only sees this row (cancel notices are filtered from its context), and an
    "Error: ... cancelled" row read like a flaky tool, so it re-ran the very
    command that had been stopped."""
    meta = {"was_error": True, "aborted": True}
    if session_cancel and isinstance(exc, asyncio.CancelledError):
        # Say how long the call ran: "cancelled after 700s" tells the model
        # (and a reader) the command was long, not broken.
        why = CANCEL_STUB_TIMED.format(elapsed=elapsed_s) if elapsed_s is not None else CANCEL_STUB
        meta = {"was_error": False, "aborted": True, "cancelled": True}
        if elapsed_s is not None:
            meta["elapsed_s"] = elapsed_s
    elif isinstance(exc, asyncio.CancelledError):
        why = "Error: tool call cancelled before it returned."
    elif isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        why = "Error: tool round timed out before this call returned."
    else:
        why = f"Error: tool round aborted before this call returned ({type(exc).__name__})."
    for item in parsed_calls:
        tcid = item["tc"].get("id", "")
        if not tcid:
            continue
        try:
            await save_turn_msg(
                "tool",
                why,
                tool_call_id=tcid,
                latency_ms=elapsed_s * 1000 if elapsed_s is not None else 0,
                metadata=json.dumps(meta),
            )
        except Exception as e:  # never mask the original unwind
            logger.warning("Could not stub aborted tool call %s: %s", tcid, e)


async def _record_round_results(
    parsed_calls: list[dict],
    results: list,
    *,
    session: AgentSession,
    notes_by_id: dict[str, list[str]],
    save_turn_msg,
    nudges_fired: set[str],
    tool_failures: dict[str, list[str]],
    stuck: StuckDetector,
    gate: _ToolCallGate,
    tool_round: int,
    active_tools: list[str],
) -> None:
    """Persist, emit and account for one round's tool results.

    Five consumers read from the same pass: the transcript (what the model
    sees next round), the UI event stream, the stuck detector, the cross-round
    dedup cache, and the turn's tool summary that reflect grades against.
    discover_tools also feeds back into the schema — it widens active_tools
    in place so a newly found tool is callable on the very next round.
    """
    from core.harness.nudges import evaluate as _nudge_eval

    _fh_roots = _workspace_roots(session)
    for item, result in zip(parsed_calls, results):
        tc = item["tc"]
        # The tool name and the miss/unavailable flags ride along so a recent
        # window of results can be read back per tool without joining the
        # assistant's tool_calls (db.recent_tool_outcomes).
        from core.tools.executor import is_command_failure as _is_cmd_fail
        from core.tools.executor import is_miss as _is_miss
        from core.tools.executor import is_unavailable as _is_unavail

        _tm = {"was_error": result.was_error, "latency_ms": result.latency_ms, "tool": result.tool_name}
        if _is_miss(result):
            _tm["miss"] = True
        if _is_unavail(result):
            _tm["unavailable"] = True
        if _is_cmd_fail(result):
            _tm["command_failed"] = True
        tool_meta = json.dumps(_tm)

        # If the gate corrected this call (aliased name, coerced argument
        # types, dropped unknown params), prefix the notes onto the tool
        # result so the model sees the rewrite on its next turn. (A separate
        # role=system note would be stripped by normalize_for_openrouter;
        # tool-role messages are preserved.)
        stored_content = local_time_note(result.content) if not result.was_error else result.content
        gate_notes = notes_by_id.get(tc.get("id", ""))
        if gate_notes:
            stored_content = "\n".join(gate_notes) + "\n" + stored_content

        # Harness-side mid-turn nudge: if this tool result matches a known
        # failure signature (bot detection, 4xx/5xx from public web, SSRF block
        # on a public-looking domain), append a one-shot hint pointing at the
        # skill that solves it. The hint piggybacks on the tool-role message
        # because role=system mid-conversation gets stripped by provider
        # normalization.
        nudge = _nudge_eval(result.tool_name, stored_content, nudges_fired)
        if nudge:
            stored_content = stored_content + "\n\n" + nudge
            logger.info("harness.nudge fired tool=%s pattern hint appended", result.tool_name)

        # Lessons at the moment of need (core/lessons.py): a failed result
        # gets at most one past lesson naming this error's distinctive token,
        # and every result feeds the capability map. Both append-only to the
        # tool message — the prompt prefix and tool list are untouched.
        from core import lessons as _lessons

        _failed = _lessons.is_failure(
            result.content,
            was_error=result.was_error,
            command_failed=bool(_tm.get("command_failed")),
            tool=result.tool_name,
        )
        _args = item.get("parsed_args") if isinstance(item.get("parsed_args"), dict) else {}
        await asyncio.to_thread(_lessons.record_outcome, result.tool_name, _args, result.content, failed=_failed)
        if _failed:
            _hint = await asyncio.to_thread(
                _lessons.error_hint,
                result.tool_name,
                result.content,
                nudges_fired,
                session_id=getattr(session, "session_id", ""),
            )
            if _hint:
                stored_content = stored_content + "\n\n" + _hint
        else:
            _hint = ""
        # Mid-turn scout hints (core/scout/hints.py): a lesson on the host or
        # command this call names, rlm_process for a large read, a skill for
        # an install/build. One per result, once per session per entry.
        if not _hint:
            from core.scout import hints as _scout_hints

            _hint = await asyncio.to_thread(
                _scout_hints.tool_hint,
                getattr(session, "session_id", ""),
                result.tool_name,
                _args,
                result.content,
                failed=_failed,
                turn_user_msg_id=getattr(session, "current_turn_user_msg_id", None),
            )
            if _hint:
                stored_content = stored_content + "\n\n" + _hint

        # Large-file tip (core/scout/filehint.py): a stat-only trigger records
        # touches of a large workspace file and may start a background
        # decision on the local model; a tip it produced rides on the next
        # result with no other hint. Never waits on the model.
        try:
            from core.scout import filehint as _filehint

            _sid = getattr(session, "session_id", "")
            _fh_req = await asyncio.to_thread(
                _filehint.observe,
                _sid,
                result.tool_name,
                _args,
                result.content,
                _fh_roots,
                failed=_failed,
                turn_user_msg_id=getattr(session, "current_turn_user_msg_id", None),
            )
            if not _hint and not _failed:
                _fh_line = await asyncio.to_thread(
                    _filehint.take_ready, _sid, getattr(session, "current_turn_user_msg_id", None)
                )
                if _fh_line:
                    _hint = _fh_line
                    stored_content = stored_content + "\n\n" + _fh_line
            if _fh_req is not None:
                _filehint.start(_fh_req, getattr(session, "current_turn_user_msg_id", None), active_tools)
        except Exception:
            logger.debug("file hint failed", exc_info=True)

        # Source stamp (core/source_stamp.py): a read (file_read or a shell
        # cat/head/tail/sed -n) of a dated document or
        # a memory recall gets one line saying it describes the past. Same
        # append-only channel as the lesson hint.
        if not result.was_error:
            from core.source_stamp import resolve_mtime as _resolve_mtime
            from core.source_stamp import source_path as _source_path
            from core.source_stamp import stamp as _source_stamp

            _mtime = None
            if result.tool_name in ("file_read", "bash"):
                _mtime = _resolve_mtime(_source_path(result.tool_name, _args), _workspace_roots(session))
            _note = _source_stamp(result.tool_name, _args, result.content, mtime=_mtime)
            if _note:
                stored_content = stored_content + "\n\n" + _note

        await save_turn_msg(
            "tool",
            stored_content,
            tool_call_id=tc.get("id", ""),
            latency_ms=result.latency_ms,
            metadata=tool_meta,
        )
        # rlm_process results carry their run id in the header; a result that
        # reached save_turn_msg IS surfaced — mark the row so the orphan
        # sweep above never re-announces a run the agent already saw.
        if result.tool_name == "rlm_process":
            import re as _re_rlm

            _rm = _re_rlm.search(r"RLM run ([0-9a-f]{6,})", stored_content or "")
            if _rm:
                try:
                    await asyncio.to_thread(db.mark_rlm_run_surfaced, _rm.group(1))
                except Exception:
                    logger.debug("mark_rlm_run_surfaced failed", exc_info=True)

        event_data = {
            "type": "tool.call",
            "name": result.tool_name,
            "arguments": _summarize_args(item["parsed_args"]),
            "result": result.content[:500],
            "full_result": result.content[:5000],
            "truncated": len(result.content) > 500 or result.metadata.get("truncated", False),
            "was_error": result.was_error,
            "latency_ms": result.latency_ms,
        }
        if result.metadata:
            event_data["metadata"] = result.metadata
        session.emit_event(event_data)

        # Track failures and update stuck detector. A command that ran and
        # exited non-zero is deliberately NOT a tool failure here: the tool
        # worked, and signals 3/6/11 all watch for a tool that does not. A
        # reproduction test is meant to fail and a `grep` exits 1 on no match,
        # so charging those would score the very rerun the agent is supposed
        # to make — the second half of edit-then-rerun — as an error loop.
        # The result is still an error the model sees, and still not cached.
        if result.was_error and not is_command_failure(result):
            tool_failures.setdefault(result.tool_name, []).append(_hash_args(tc.get("arguments", "")))
            stuck.note_failure_text(result.tool_name, tc.get("arguments", ""), result.content)
            stuck.mark_failure(tool_name=result.tool_name, args=item["parsed_args"])
        else:
            stuck.mark_success(tool_name=result.tool_name, args=item["parsed_args"], content=result.content)
            if not result.was_error:
                gate.remember_success(result.tool_name, tc.get("arguments", ""), tool_round, result.content)
        # Semantic-streak observation (signals 8-10): records the result body's
        # "low info" status and hostname for the search-spiral / bot-wall /
        # same-domain-grind signals. Cheap bookkeeping only.
        stuck.observe_result(
            tool_name=result.tool_name,
            args=item["parsed_args"],
            content=result.content,
            was_error=result.was_error,
        )

        # Cumulative + per-attempt tool execution summary for reflect and
        # synthesis.
        record_tool_outcome(session.turn, result)

        # Dynamic tool expansion via discover_tools
        # Off with a fixed tool list: widening it mid-turn would cool the prompt.
        if result.tool_name == "discover_tools" and not result.was_error and not settings.scout_first_turn_only:
            _expand_tools_from_discovery(result.content, active_tools)


def _is_recovery_move(
    *,
    score: float,
    tool_calls: list[dict],
    active_tools: list[str],
    stuck: StuckDetector,
) -> bool:
    """Is this round the change of approach the nudge asks for?

    A low score is most of the answer: at <= 0.3 neither Signal 2 (the same
    call signature again with nothing changed in between) nor Signal 3 (an
    args hash that already failed) fired, so this is not the repeated call.
    What is left to check is whether the tools it reaches for are the ones
    already failing — a third guess at the same broken call is repetition
    however novel its arguments are.

    Two shapes qualify. `ask_user` is the way out the nudge names wherever it
    is reachable. Where it is not — a worker kind or job charter whose
    allowlist drops it — the way out is a tool with no failure history this
    turn, which includes the `file_write` of the deliverable the worker
    exists to produce. Every call must be one the session can actually run;
    a move the gate would reject is not a recovery.
    """
    if not tool_calls or score > 0.3:
        return False
    allowed = set(active_tools or [])
    names = [tc.get("name", "") for tc in tool_calls]
    if any(n not in allowed for n in names):
        return False
    if "ask_user" in names:
        return True
    for tc in tool_calls:
        # File tools carry their history per target, the way Signal 7 reads
        # them (and the way Signal 11 declines to): a worker whose first
        # attempt at the report file failed is not repeating itself by
        # writing a different one.
        target = _call_file_target(tc)
        history = (
            stuck.file_failure_counts.get(target, 0) if target else stuck.tool_failure_counts.get(tc.get("name", ""), 0)
        )
        if history:
            return False
    return True


HARNESS_NOTE_PREFIX = "Harness note (not from the user): "

# How often a running generation checks for a user correction.
_STEER_POLL_S = 0.5


async def _stream_unless_corrected(session, *, since_seq: int, after_s: float, call):
    """Run one LLM call; give it up if the user corrects the turn.

    `call()` makes the coroutine (stream_with_failover). It runs as its own
    task, created here so it copies this task's context (reasoning effort,
    incognito, workspace). Every _STEER_POLL_S the user's steer counter is
    compared with `since_seq`, its value when the request was compiled; once
    it differs and the call has run `after_s` seconds, the task is cancelled
    and None is returned. Cancelling unwinds the provider generators, whose
    `finally` blocks release the router slot and close the HTTP stream.
    A usage row already being written finishes in its thread, whole.

    after_s <= 0 turns this off: the call is awaited as before. A worker's
    steer does not move the counter, so only a person can interrupt. If the
    turn itself is cancelled while waiting, the call is cancelled too and
    the cancellation propagates.
    """
    if after_s <= 0:
        return await call()
    task = asyncio.ensure_future(call())
    started = time.monotonic()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_STEER_POLL_S)
            if done:
                return task.result()
            if getattr(session, "user_steer_seq", 0) == since_seq:
                continue
            if time.monotonic() - started < after_s:
                continue
            if not task.cancel():
                return task.result()  # finished in the same instant: keep it
            await asyncio.wait({task})
            if not task.cancelled():
                # It ended before the cancel landed. All or nothing: the
                # reply is still dropped for the correction. Read the
                # exception so asyncio does not log it as unretrieved.
                task.exception()
            return None
    except asyncio.CancelledError:
        task.cancel()
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            pass
        if task.done() and not task.cancelled():
            task.exception()  # retrieved, so asyncio does not log it
        raise


# Rows that open a turn on someone's behalf other than the user's. The
# content prefixes cover rows written before the origin metadata existed.
_NON_USER_DELIVERY_KINDS = frozenset({"worker", "scheduled"})
_NON_USER_ROOT_PREFIXES = ("[Worker ", "[Watched workers have completed")


def _turn_root_is_from_user(msg_id: int | None) -> bool:
    """Whether the turn's root row was written by the user. Unknown = yes,
    so a read failure keeps today's checks."""
    if msg_id is None:
        return True
    try:
        row = db.get_message(int(msg_id))
    except Exception:
        logger.debug("turn root read failed for %s", msg_id, exc_info=True)
        return True
    if not row:
        return True
    try:
        meta = json.loads(row.get("metadata") or "{}")
    except (TypeError, ValueError):
        meta = {}
    if isinstance(meta, dict) and (
        meta.get("delivery_kind") in _NON_USER_DELIVERY_KINDS or meta.get("origin") == "worker"
    ):
        return False
    return not str(row.get("content") or "").startswith(_NON_USER_ROOT_PREFIXES)


def _call_label(tc: dict | None) -> str:
    """One call, named exactly: the tool plus the start of its arguments."""
    if not tc:
        return "unknown"
    args = tc.get("arguments", "")
    if not isinstance(args, str):
        try:
            args = json.dumps(args, sort_keys=True)
        except (TypeError, ValueError):
            args = str(args)
    args = " ".join(args.split())
    return f"{tc.get('name', '') or 'unknown'}({args[:80]}{'...' if len(args) > 80 else ''})"


async def _handle_stuck_signals(
    *,
    session_id: str,
    score: float,
    repeats: int,
    tool_calls: list[dict],
    active_tools: list[str],
    nudges_used: int,
    nudge_limit: int,
    turn_user_msg_id: int | None = None,
    stuck: StuckDetector | None = None,
    recovery_limit: int = 2,
) -> tuple[str, int]:
    """Decide what a stuck score means for this round, and tell the model.

    Returns (action, nudges_used) where action is one of:
      "proceed"         — run the round normally (a mild-repetition nudge may
                          still have been written to the transcript, or the
                          round is a bounded recovery move past the threshold)
      "nudge-and-retry" — asked the agent to call ask_user; discard this
                          round's calls and give it another round to comply
      "stop"            — end the tool loop

    Every session gets the same nudge budget; only the instruction differs.
    Where ask_user is active, the way out is to ask. Where it is not — a worker
    kind or a job charter whose allowlist drops it — the way out is to change
    approach and, failing that, to WRITE THE DELIVERABLE with what is already
    in hand.

    That second branch used to have no budget at all: the first trip of the
    detector went straight to "summarize your progress and stop". In the Agent
    Mesh build all four research workers died that way, three of them before
    writing the report file they existed to produce, and each cost a full
    reflect retry that redid the research from scratch. Stopping a worker one
    move before its deliverable is the most expensive thing this function can
    do, so the message now names the file, not the summary.

    The cap still matters — an LLM that ignores the hint keeps the loop
    spinning and burns LLM time each round (observed: 16 in a row before the
    agent self-corrected).
    """

    # These notices are advice about THIS round's behavior. Stamped with the
    # turn they belong to, the compiler drops them from every later turn's
    # history — a stale "You are repeating tool calls" read as standing policy
    # and steered turns that had nothing to do with it (session 3dc5a307d751:
    # a notice from an earlier turn was still being obeyed rounds later). The
    # rows stay in the DB for the transcript UI.
    #
    # They are also one-round: shown to the next model call and then dropped,
    # so an old nudge does not sit in every later round of a long turn. The
    # count is assistant rows after the notice. A "proceed" notice is written
    # before this round's own assistant row is saved, so it needs two to
    # reach the next call; the other paths discard the round and save none.
    def _stamp(rounds: int) -> str:
        meta: dict = {"ephemeral_rounds": rounds}
        if turn_user_msg_id is not None:
            meta["ephemeral_turn"] = int(turn_user_msg_id)
        return json.dumps(meta)

    _ephemeral = _stamp(1)
    _named = _call_label((stuck.matched_call if stuck is not None else None) or (tool_calls or [None])[0])

    # Sessions with a user get an answer instead of another try. Workers and
    # jobs keep their tools below, because they may still owe a file.
    if (
        stuck is not None
        and not stuck.loop_break_used
        and stuck.identical_calls >= LOOP_BREAK_AT
        and "ask_user" in (active_tools or [])
    ):
        stuck.loop_break_used = True
        stuck.force_text = True
        names = ", ".join(sorted({tc.get("name", "") for tc in (tool_calls or [])})) or "n/a"
        logger.warning("Session %s: loop break after %d identical calls (%s)", session_id, stuck.identical_calls, names)
        await asyncio.to_thread(
            db.add_message,
            session_id,
            "system",
            f"{HARNESS_NOTE_PREFIX}Tools are off for this reply: {_named} was called {stuck.identical_calls} "
            "times with the same arguments and nothing changed. Answer the user now from what you already have. Say what is "
            "done, what is not, and what you would try next.",
            metadata=_ephemeral,
        )
        return "nudge-and-retry", nudges_used

    if repeats < 3:
        # Not stuck this round — reset the consecutive-nudge counter so a
        # later separate stuck episode gets the full nudge budget.
        if repeats >= 1 and score > 0.3:
            await asyncio.to_thread(
                db.add_message,
                session_id,
                "system",
                f"{HARNESS_NOTE_PREFIX}You are repeating tool calls ({_named}). "
                "Do NOT retry the same operation. "
                "Review what you have already accomplished and proceed to the next unfinished step.",
                metadata=_stamp(2),
            )
        return "proceed", 0

    logger.warning("Session %s stuck (score=%.1f, repeats=%d)", session_id, score, repeats)

    # The nudge asks for a change of approach and the discard below used to
    # throw that change away: the calls never ran, so nothing could succeed,
    # so the unresolved failure that pins repeat_count at the threshold never
    # cleared, and three complied-with rounds later the turn was stopped for
    # not complying. A recovery move runs instead. Bounded — two per turn —
    # so a model that "changes approach" every round still meets the cap, and
    # the nudge budget is untouched: real repetition is nudged then stopped
    # exactly as before.
    if (
        stuck is not None
        and stuck.recovery_passes < recovery_limit
        and _is_recovery_move(score=score, tool_calls=tool_calls, active_tools=active_tools, stuck=stuck)
    ):
        stuck.recovery_passes += 1
        logger.info(
            "Session %s stuck but this round changes approach (%s) — letting recovery %d/%d run",
            session_id,
            ", ".join(sorted({tc.get("name", "") for tc in tool_calls})) or "n/a",
            stuck.recovery_passes,
            recovery_limit,
        )
        return "proceed", nudges_used

    ask_user_available = "ask_user" in (active_tools or [])
    if nudges_used < nudge_limit:
        nudges_used += 1
        used = _named
        if ask_user_available:
            body = (
                f"{HARNESS_NOTE_PREFIX}You appear to be stuck in a loop (repeated call: {used}). "
                "Do NOT retry the same approach. Call ask_user with a specific "
                "clarifying question that names what you tried, what failed, and "
                "what you need from the user to proceed. After ask_user returns, "
                "use the answer to pick a new strategy."
            )
        else:
            body = (
                f"{HARNESS_NOTE_PREFIX}You appear to be stuck in a loop (repeated call: {used}). "
                "No user is reachable from this session, so decide for yourself. "
                "Do NOT repeat those calls. Change approach: a different tool, a "
                "different source, or fewer moving parts. If nothing else works, "
                "WRITE YOUR DELIVERABLE NOW with what you already have, marking "
                "what is unverified — a report on disk with gaps beats no report."
            )
        await asyncio.to_thread(db.add_message, session_id, "system", body, metadata=_ephemeral)
        return "nudge-and-retry", nudges_used

    # Hit the cap. Emit a final, distinct system message so the transcript
    # records why we gave up nudging, then stop.
    logger.warning(
        "Session %s stuck cap reached (%d consecutive nudges ignored), force-breaking loop",
        session_id,
        nudges_used,
    )
    if ask_user_available:
        final = (
            f"{HARNESS_NOTE_PREFIX}Stuck-detection nudged you {nudges_used} times to call ask_user and "
            "you did not. Write any file deliverable your task named, then "
            "summarize what you have and stop."
        )
    else:
        final = (
            f"{HARNESS_NOTE_PREFIX}Stuck-detection nudged you {nudges_used} times to change approach and "
            "the loop continued. Write any file deliverable your task named — even "
            "partial, with gaps marked — then summarize what you have and stop."
        )
    await asyncio.to_thread(db.add_message, session_id, "system", final, metadata=_ephemeral)
    return "stop", nudges_used


def _ladder_words() -> str:
    """What the stream ladder tried, for the error notice."""
    from core.llm.router import auto_backup_enabled

    return "retries and the Backup model" if auto_backup_enabled() else "retries on the same model"


async def _end_turn_on_stream_error(
    *,
    session: AgentSession,
    session_id: str,
    error: str,
    partial_content: str,
    save_turn_msg,
) -> None:
    """Terminate the turn after the retry/fallback ladder ran out of options."""
    if partial_content:
        mid = await save_turn_msg("assistant", partial_content, partial=1)
        session.emit_event(
            {
                "type": "partial.saved",
                "content_preview": partial_content[:100],
                "message_id": mid,
            }
        )
    logger.error("LLM stream error in session %s: %s", session_id, error)
    session.error = error
    session.termination_reason = "error"
    session.emit_event({"type": "stream.error", "error": error})
    # A stream error kills the turn AND its grade: errored sessions skip
    # reflect, so nothing downstream ever says what happened (field case
    # ae952f40e3d1: 61 rounds of work ended mid-flight with no final message,
    # no verdict, no notification — the session just went quiet). Leave a
    # durable trace a human will actually see. Worker sessions are
    # not the user's conversations: the sessions.stream_error category drops
    # them, so they leave no bell item.
    try:
        from core import notices

        sess_row = await asyncio.to_thread(db.get_session, session_id)
        title = (sess_row or {}).get("title") or session_id[:12]
        await asyncio.to_thread(
            notices.notify,
            "sessions.stream_error",
            f"{title}: turn ended on a stream error",
            (
                f"The LLM stream failed after {_ladder_words()}: {error[:300]} — "
                "the turn's partial work is in the transcript, but it was not graded "
                "(reflect skips errored turns). Reply in the session to resume."
            ),
            session_id=session_id,
            link={"kind": "session", "id": session_id},
            session_type=getattr(session, "session_type", None) or (sess_row or {}).get("session_type"),
        )
    except Exception as _ne:
        logger.debug("stream-error notification failed for %s: %s", session_id, _ne)


async def _continue_after_length_truncation(
    *,
    session: AgentSession,
    session_id: str,
    content: str,
    tool_round: int,
    attempt: int,
    limit: int,
    save_turn_msg,
    reasoning: str = "",
) -> None:
    """Let the model finish a response the max_tokens cap cut off.

    finish_reason="length" with content and no tool calls means it stopped
    mid-thought. Saving the partial and asking it to continue costs one extra
    agent round; letting reflect notice the truncation instead costs a full
    reflect + scout + agent re-execution (~50s) for the same text.
    """
    logger.info(
        "Session %s: LLM hit max_tokens (finish_reason=length) round=%d, continuing (attempt %d/%d)",
        session_id,
        tool_round,
        attempt,
        limit,
    )
    # Save the partial as the assistant message (no partial=1 flag — this
    # isn't an error path, the response IS valid, just unfinished).
    await save_turn_msg("assistant", content, **({"reasoning": reasoning} if reasoning else {}))
    # The next round sees its own truncated assistant message in the
    # transcript and picks up from where it stopped.
    await asyncio.to_thread(
        db.add_message,
        session_id,
        "system",
        "Your previous response was cut off because it hit the "
        "max_tokens limit. Continue from exactly where you stopped — "
        "do not repeat what you already wrote.",
    )
    session.emit_event({"type": "stream.length_continuation", "attempt": attempt, "max": limit})
    session.touch()


async def _acknowledge_delivery(session: AgentSession, payload) -> None:
    """Acknowledge only managed rows present in a successful LLM request.

    Best-effort, like every other side-channel write in this region. The model
    has already answered by the time this runs; a transient sqlite error here
    used to propagate to _run_agent_safe, which classified the whole turn
    agent-error and discarded the round's tool calls — a bookkeeping write
    failing a good round. The rows stay 'pending' instead, which is the truth
    and which orphan recovery already knows how to read, so the event is not
    emitted either: telling the client 'consumed' when the row still says
    'pending' would be the one outcome worse than the stale queued chip.
    """
    delivered_ids = list(getattr(payload, "delivered_message_ids", ()))
    if not delivered_ids:
        return
    try:
        await asyncio.to_thread(db.set_message_delivery, session.session_id, delivered_ids, "consumed")
    except asyncio.CancelledError:
        raise  # a cancelled turn is not a failed write
    except Exception as e:
        logger.warning(
            "Delivery acknowledge failed for %s message(s) %s in session %s: %s — "
            "rows stay pending and recovery will see them",
            len(delivered_ids),
            delivered_ids,
            session.session_id[:12],
            e,
        )
        return
    session.emit_event({"type": "message.consumed", "message_ids": delivered_ids})


async def _stream_final_answer(
    *,
    session: AgentSession,
    session_id: str,
    client,
    scout_text: str,
    resource_status: str,
    supports_vision: bool,
    supports_audio: bool,
    context_budget: int,
    max_output: int,
    model: str,
    turn_user_msg_id: int | None,
    save_turn_msg,
    sched_created_at: float,
    sched_priority,
    tried_fallback: bool,
    last_usage,
    requested_model: str | None = None,
    failure_reason: str | None = None,
):
    """One tools=None call to turn a finished tool loop into a text answer.

    Reached when the loop ran tools and then stopped — round ceiling, stuck
    break, or budget — so the transcript ends on tool results with nothing
    addressed to the user. Recompiling without schemas is what forces text:
    a model handed tools at the end will keep calling them.

    Returns the usage to report; emits stream.done either way (an errored
    final response still ends the turn, and the UI has to stop streaming).
    """
    logger.info("Tool loop ended, generating final response (tools=None)")
    payload = await asyncio.to_thread(
        compile_context,
        session_id=session_id,
        tool_schemas=None,  # no tools — force text response
        scout_report_text=scout_text,
        resource_status=resource_status,
        supports_vision=supports_vision,
        supports_audio=supports_audio,
        context_budget=context_budget,
        max_output_tokens=max_output,
        model_name=model,
        turn_user_msg_id=turn_user_msg_id,
    )
    messages = payload.messages
    provider = client.resolve_provider(model)
    if provider in OPENAI_FORMAT_PROVIDERS:
        messages = normalize_for_openrouter(messages)
        messages = attach_cache_breakpoints(messages, model, provider, payload.static_prefix_chars)

    # Honor the tool loop's sticky failover: once a turn has failed over,
    # re-attempting the known-bad primary for the final response just burns
    # the backoff ladder again before landing on the same fallback.
    started_on_fallback = tried_fallback and settings.fallback_model != ""
    final = await stream_with_failover(
        client=client,
        session_id=session_id,
        emit=session.emit_event,
        on_activity=session.touch,
        messages=messages,
        base_messages=payload.messages,
        static_prefix_chars=payload.static_prefix_chars,
        tools=None,  # no tools — force a text response
        model=settings.fallback_model if started_on_fallback and settings.fallback_model else model,
        max_output_cap=payload.effective_max_output,
        goal_id=session.active_goal_id,
        sched_created_at=sched_created_at,
        sched_priority=sched_priority,
        tried_fallback=started_on_fallback,
        requested_model=requested_model,
        failure_reason=failure_reason,
        label="Final response stream",
    )
    usage = final.usage or last_usage
    if final.content:
        # Only named when there is any, so a model without reasoning saves
        # exactly as before.
        thought = {"reasoning": final.reasoning, "reasoning_model": final.model} if final.reasoning else {}
        await save_turn_msg("assistant", final.content, **thought)
    if final.error is not None:
        session.error = str(final.error)
        session.termination_reason = "error"
        logger.error("Final response error: %s", final.error)
        session.emit_event({"type": "stream.error", "error": final.error})
        # The turn is over either way; the caller's model attribution is the
        # one it started with, since the ladder never produced an answer.
        session.emit_event(
            {
                "type": "stream.done",
                "usage": usage.__dict__ if usage else {},
                "model": model,
            }
        )
        return usage

    await _acknowledge_delivery(session, payload)

    session.emit_event(
        {
            "type": "stream.done",
            "usage": usage.__dict__ if usage else {},
            "model": final.model,
        }
    )
    return usage


def _expand_tools_from_discovery(discovery_result: str, active_tools: list[str]) -> None:
    """Parse discover_tools output and insert into sorted active tools list."""
    # discover_tools returns markdown lines like "- **tool_name** [category]: description"
    import bisect
    import re

    for match in re.finditer(r"\*\*(\w+)\*\*", discovery_result):
        tool_name = match.group(1)
        registry = get_registry()
        if registry.exists(tool_name) and not registry.is_disabled(tool_name) and tool_name not in active_tools:
            bisect.insort(active_tools, tool_name)


def _build_hallucinated_tool_hint(bad_name: str, registry) -> str:
    """Build a corrective hint for a tool name that isn't in the registry.

    Combines the semantic discover() index with a difflib close-match pass
    over all known tool names. The close-match pass catches tiny typos /
    plausible-but-wrong suffixes (e.g. get_worker_output → get_worker_result)
    that the token-based search may rank lower than semantic siblings.

    Suggestion-only: the caller does NOT auto-substitute. The model must
    issue a fresh tool call to pick up the corrected name.
    """
    # kimi-k2.6 sometimes leaks its native function-call tokens (e.g.
    # <|tool_call_argument_begin|>) into the tool name field instead of using
    # the OpenAI tool_calls schema. Fuzzy-matching on these garbage strings
    # produces wrong suggestions, so bail early with a targeted correction.
    if "<|" in bad_name:
        return (
            "Your response contained a raw model-specific token in the tool name. "
            "Use the standard tool_calls API field: set `name` to the tool name "
            "(e.g. `file_write`) and `arguments` to a JSON string of parameters."
        )

    import difflib

    suggestions = registry.discover(bad_name, limit=3)
    semantic_names = [s.name for s in suggestions]

    all_names = [t.name for t in registry.enabled_tools() if t.name != bad_name]
    close = difflib.get_close_matches(bad_name, all_names, n=3, cutoff=0.7)

    # Promote close-match candidates to the front; de-dupe preserving order.
    ordered: list[str] = []
    for name in close + semantic_names:
        if name not in ordered:
            ordered.append(name)

    if not ordered:
        return (
            "No close match found in the active tool set. Call lookup "
            "with a keyword (e.g. the noun from your intent) to find the right tool."
        )

    top = ordered[0]
    top_def = registry._tools.get(top)
    top_desc = (top_def.description if top_def else "") or ""
    # Trim description so the hint stays readable.
    if len(top_desc) > 140:
        top_desc = top_desc[:137] + "..."

    others = ordered[1:3]
    others_str = (" Other possibilities: " + ", ".join(f"`{n}`" for n in others) + ".") if others else ""

    return (
        f"The correct tool is likely `{top}` — {top_desc} "
        f"Retry with name=`{top}` and the same arguments if they match its schema."
        f"{others_str}"
    )


def _build_resource_status(
    session_id: str,
    estimator,
    tool_round: int = 0,
    context_budget: int | None = None,
    context_tokens: int | None = None,
    rounds_spent: int = 0,
    renewable: bool = False,
) -> str:
    """Build resource status for system prompt.

    Two token numbers in DIFFERENT units (field case 17683100ecf8): the old
    display divided lifetime session spend — which re-counts the re-sent
    context on every call — by the context window, so any long tool loop
    read "over budget" within a dozen rounds (that session showed 1,299%
    while its largest prompt filled 36% of the window). The agent
    panic-quit 2-3 rounds short of a win over a number that constrained
    nothing. Now: context fullness is the window-relative percentage,
    lifetime spend is a plain informational count, and tool rounds are
    named as the only binding limit.

    `tool_round` indexes the current round WINDOW; `rounds_spent` counts the
    turn's rounds across every window. With `renewable` set (the agent loop),
    the window is a checkpoint the harness renews while tool work progresses,
    so the last-round copy appears only when the per-turn ceiling
    MAX_ROUNDS_PER_TURN is the nearer limit — an agent told to wrap up at a
    checkpoint would be wrapping up for nothing.
    """
    usage = db.get_session_usage(session_id)
    total_tokens = usage.get("total", 0)
    calls = usage.get("calls", 0)
    budget = context_budget if context_budget is not None else settings.context_budget
    if context_tokens is not None and budget:
        window = (
            f"Context window: {context_tokens:,}/{budget:,} tokens "
            f"({context_tokens / budget * 100:.0f}% full; compacts automatically when full)"
        )
    else:
        window = f"Context window: {budget:,} tokens (compacts automatically when full)"
    window_left = settings.max_tool_rounds - tool_round
    hard_left = max(0, MAX_ROUNDS_PER_TURN - max(0, int(rounds_spent or 0)))
    spend = (
        f"[RESOURCE STATUS] {window} | "
        f"Session spend so far: {total_tokens:,} tokens over {calls} LLM call(s) "
        f"(informational only — not a limit) | "
    )
    if renewable and hard_left > window_left:
        base = spend + (
            f"Tool rounds until the next checkpoint: {window_left}/{settings.max_tool_rounds} "
            f"(the window renews there while tool work progresses) | "
            f"Rounds spent this turn: {rounds_spent} of {MAX_ROUNDS_PER_TURN} (the binding limit)"
        )
        if window_left <= 2:
            base += (
                "\nThis round window is nearly spent, but the harness renews it "
                "as long as tool work keeps making progress. Keep going — do not "
                "wrap up — and keep any finished deliverable written to disk as you go."
            )
        return base
    remaining = min(window_left, hard_left)
    base = spend + f"Tool rounds remaining: {remaining}/{settings.max_tool_rounds} (the only binding limit)"
    if remaining == 1:
        base += (
            "\nLAST ROUND (tools disabled): summarize what you finished and "
            "explicitly state what is unfinished. Do not attempt tool calls."
        )
    elif remaining == 2:
        base += (
            "\nCRITICAL: Next round has no tools. Write any deliverable file "
            "THIS round — the round after will be text-only synthesis."
        )
    elif 3 <= remaining <= 5:
        base += (
            "\nWARNING: Approaching round limit. Finish open tool work and "
            "begin writing any final deliverables (file_write) now."
        )
    return base
