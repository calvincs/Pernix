"""Pernix — Configuration with disk persistence."""

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

logger = logging.getLogger("pernix.config")

DATA_DIR = Path("data")
SETTINGS_PATH = DATA_DIR / "settings.json"
ENV_PATH = Path(".env")

# Single source of truth for the release version (health endpoints, FastAPI docs).
APP_VERSION = "3.5.2"

# Fields that are machine-specific and should not be persisted
_NO_PERSIST = {
    "db_path",
    "host",
    "port",
    "workspace_dir",
    "memory_dir",
    "skills_dir",
}

# Fields that are runtime-only — set via CLI flags, never read from settings.json
# or .env, and never written back to disk. Their default in the dataclass is
# always the safe value; the CLI is the only activation path.
_RUNTIME_ONLY = {"auto_approve_dangerous"}

# String fields whose empty value is a real choice, not a truncated write.
# load() normally drops "" for a field with a non-empty default (base URLs,
# enums), which made clearing one of these in Settings revert on restart.
_CLEARABLE_STR_FIELDS = {"embedding_fallback_model", "workspace_scratch_dirs"}

# Version of the settings.json layout. A file without "settings_version" is
# version 0. Raise this and add a _DEFAULT_MIGRATIONS entry when a release
# changes a default that an existing file may have saved.
SETTINGS_VERSION = 1

# {to_version: {key: (old_default, new_default)}}. Applied once by load() to
# a file older than to_version. The only rule: a saved value equal to the old
# default takes the new default; any other saved value (higher or lower) was
# set by hand and is kept. A key absent from the file takes the new default.
_DEFAULT_MIGRATIONS: dict[int, dict[str, tuple]] = {
    1: {
        "max_tool_rounds": (50, 500),
        "shell_timeout": (30, 600),
        "rlm_timeout_seconds": (900, 3600),
    },
}

# Keys renamed by a release: {old_name: new_name}. load() copies a saved old
# key to its new name when the file has no value under the new name (a saved
# 0 included), and the next save() writes only the new name. Remove an entry
# one release after it was added: the reflect_ pair goes in 3.5.3.
_RENAMED_KEYS: dict[str, str] = {
    "reflect_max_retries": "check_max_retries",
    "reflect_max_retries_worker": "check_max_retries_worker",
}


# Keys removed by a release whose saved value used to do something: load()
# logs one line when a file still sets one to a non-default value, then
# ignores it like any unknown key (the next save drops it). {key: (inert
# value, what to use instead)}.
_REMOVED_KEYS: dict[str, tuple] = {
    "llm_session_timeout": (
        0,
        "the session clock was removed in 3.5.2; to bound a long turn, give its goal a time budget",
    ),
}


def _note_removed_keys(data: dict) -> None:
    for key, (inert, hint) in _REMOVED_KEYS.items():
        if key in data and data[key] not in (inert, None, ""):
            logger.warning("Setting %s=%r is no longer read: %s", key, data[key], hint)


def rename_legacy_keys(data: dict) -> list[tuple[str, str]]:
    """Move old setting names in ``data`` to their new names, in place.

    A key whose new name is also present is dropped: the new name wins.
    Returns [(old, new)] for each value that was moved. Used by load() and by
    the settings API (a cached browser tab can still POST an old name).
    """
    moved = []
    for old, new in _RENAMED_KEYS.items():
        if old not in data:
            continue
        value = data.pop(old)
        if new not in data:
            data[new] = value
            moved.append((old, new))
    return moved


def _parse_env(path: Path = ENV_PATH) -> dict[str, str]:
    """Parse .env file into dict. Handles KEY=value and KEY="quoted value"."""
    env = {}
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # Strip surrounding quotes
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        env[key] = value
    return env


@dataclass
class Settings:
    """Application settings. Persisted to data/settings.json."""

    # Set by load() when it migrated an older file: the version it came from,
    # and [(key, before, after)] for each value that changed. Not dataclass
    # fields, so never persisted. run.py logs the changes and saves once.
    _migrated_from = None
    _migration_changes = ()

    # Layout version of the saved file (see SETTINGS_VERSION). Locked in the
    # settings API; only load() moves it.
    settings_version: int = SETTINGS_VERSION

    # --- LLM Providers ---
    llm_base_url: str = "http://localhost:11434/v1"
    # Three chat-model roles, any provider (2026-08 consolidation):
    #   llm_model        — PRIMARY: agent turns AND every quality-critical
    #                      call (compaction summaries, the RLM root).
    #                      Anything the primary must trust runs here.
    #   background_model — BACKGROUND: the fast/offline tier — scout, titles,
    #                      distill/ingest, snooze activities, dream,
    #                      RLM sub-calls. Empty = llm_model.
    #   fallback_model   — BACKUP: used when a Primary or Background call
    #                      fails (stream failover, provider failover,
    #                      one-shot retry), and only while
    #                      auto_backup_failover is on. Empty = no backup.
    # Per-request overrides (switch_model, spawn_worker(model=), worker
    # specs) remain the task-scoped axis.
    llm_model: str = ""
    fallback_model: str = ""
    # Automatic failover to the Backup model. OFF by default: a failed call
    # is retried on the model that was asked for and then its error is shown.
    # ON: a call that still fails after those retries is answered by
    # fallback_model (stream failover, provider failover, one-shot retry).
    # The scout never uses the Backup model, whatever this says. An explicit
    # choice (call_model's fallback_model argument, picking the model for a
    # session) is not automatic failover and works either way.
    auto_backup_failover: bool = False
    background_model: str = ""
    # Embedding model (not a chat role): local embedding model served by
    # Ollama (e.g. "nomic-embed-text"). Setting it IS the switch — empty
    # keeps every search purely lexical. Vectors live in a rebuildable
    # sidecar next to the FTS index; embedding happens during snooze, never
    # on the write path.
    embedding_model: str = ""
    embedding_batch_size: int = 16  # texts per /api/embed call during snooze sweeps
    # Local CPU fallback (fastembed/ONNX) for when the remote embedding server
    # is down for a while: after `embedding_fallback_after_minutes` of
    # continuous failure the active model switches to "local:<model>" — the
    # corpus re-embeds locally over snooze cycles and queries go local — and
    # switches back once the remote has answered for
    # `embedding_fallback_recover_minutes`. Empty model = no fallback.
    embedding_fallback_model: str = "BAAI/bge-small-en-v1.5"
    embedding_fallback_after_minutes: int = 30
    embedding_fallback_recover_minutes: int = 60
    llm_max_concurrent: int = 1  # Max concurrent Ollama requests (semaphore slots)
    # How long a self-hosted model server that is down or restarting is
    # retried, with backoff, before a call falls back to the backup model.
    # Self-hosted means Ollama, or the openai provider with any base URL that
    # is not api.openai.com (vLLM and other OpenAI-compatible servers). A
    # model reload takes about a minute; the old 30 s ladder sent every
    # reload to the paid backup. Hosted providers are not affected.
    # 0 = off (the plain 5/10/15 s ladder).
    local_llm_retry_window_s: int = 90
    # Automatic-failover watch: trailing 24h of recorded streaming usage.
    # Only attributed automatic failovers count in the numerator; selected
    # models and unknown historical routes do not prove provider failure.
    # One incident is updated until the threshold clears, even across days.
    # Watch-only: routing never changes. share=0 disables and resolves it.
    fallback_burn_alert_share: float = 0.25
    fallback_burn_min_tokens: int = 50000
    # Manual price override for token_usage.cost_estimate: model id →
    # {"in": USD per 1M prompt tokens, "out": USD per 1M completion tokens,
    # optional "cache_read"/"cache_write"}. Wins over the prices fetched from
    # OpenRouter's model list (core/llm/pricing.py). Self-hosted models cost 0;
    # a hosted model with no price anywhere keeps cost_estimate NULL. A hosted
    # OpenAI endpoint publishes no prices, so its models need an entry here.
    model_prices: dict = field(default_factory=dict)
    # Fetch prices from OpenRouter's /models listing and keep a disk copy
    # (data/model_prices_cache.json), refreshed after this many hours. A failed
    # fetch keeps the old copy.
    model_price_auto_fetch: bool = True
    # Per-model override of the catalog's tier and tags: model id →
    # {"tier": 1-3, "tags": ["vision", ...], "paid": bool}. Tier comes from
    # the price when absent, which is only a rough proxy for strength.
    model_tags: dict = field(default_factory=dict)
    # Alert when explicitly selected paid models (not failover) spent more
    # than this many USD over the trailing 24 h. 0 = off. Watch-only.
    paid_spend_alert_usd: float = 5.0
    # spawn_worker on a paid model needs a model_reason the harness can check
    # against facts (capability, stuck, user_request). Off = no check.
    paid_worker_requires_reason: bool = True
    # Output budget for one call_model call. Reasoning models spend part of
    # it thinking, so 4096 left some answers empty.
    call_model_max_tokens: int = 8192
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_max_concurrent: int = 4  # Max concurrent OpenRouter requests
    openrouter_models: list = field(default_factory=list)
    # Prompt-cache breakpoints for anthropic/* models via OpenRouter (plan
    # 1b): the lead system message is split into content-parts with
    # cache_control markers at the static-prefix and scout-section
    # boundaries. Other models/providers are untouched.
    openrouter_cache_control: bool = True
    # Move one cache breakpoint forward with the conversation (anthropic/* via
    # OpenRouter), so a long tool loop reads its history from cache.
    openrouter_cache_rolling: bool = True
    # Native OpenAI-compatible provider (adaptation plan 1a). The API key is
    # env-only (OPENAI_API_KEY) — never a settings field, because
    # settings.json is plaintext on disk. base_url is overridable so any
    # OpenAI-compatible server works (vLLM, LM Studio, llama.cpp server).
    # Listing models in openai_models is recommended: it routes bare names
    # (gpt-4o) to this provider and keeps the UI dropdown curated.
    openai_base_url: str = "https://api.openai.com/v1"
    openai_max_concurrent: int = 4  # Max concurrent OpenAI requests
    openai_models: list = field(default_factory=list)
    # Force supports_vision=True for models where auto-detection misses multimodal capability.
    vision_model_overrides: list = field(default_factory=list)
    # Longest edge, in pixels, of a picture sent to a vision model. A larger
    # picture is scaled down first (the file on disk is not changed). A
    # self-hosted server rejects a picture above its per-image token limit, and
    # a rejected call fails over to the backup model. 2048 fits the 2,704-token
    # limit of Inkling 2 Mini on vLLM (one token per 40x40 pixels). 0 = off.
    image_max_edge: int = 2048
    # Most pictures sent in one prompt. The first N of a message go in and the
    # model is told the names of the rest, which it can open with view_image.
    # Set it to the server's own limit (vLLM --limit-mm-per-prompt); one
    # picture over that limit is a 400 and a failover. 0 = no limit.
    image_max_per_prompt: int = 0
    # Pixels per side of one image token, for the context-size estimate of a
    # picture (Qwen-style vision encoders: 28). Estimate only; nothing is sent.
    image_token_patch_px: int = 28
    # Per-model multiplier on the history token estimate: model id -> factor
    # (clamped to 0.8-1.5). For a model whose tokenizer counts more tokens
    # than the estimator does. Empty = 1.0 for every model.
    token_estimate_factors: dict = field(default_factory=dict)
    # Force supports_audio=True for models where auto-detection misses audio capability.
    # Audio-capable Ollama models (gemma4, nemotron3, …) accept WAV bytes via the
    # same `images[]` field; the server dispatches by RIFF/WAVE magic bytes.
    audio_model_overrides: list = field(default_factory=list)
    # Reasoning mode on Ollama's native /api/chat, which takes think=true|false.
    # This was a hardcoded False for every call, so a reasoning-tuned model
    # (the qwen3 family, nemotron3, …) ran with its reasoning suppressed and
    # no way to say otherwise — invisible from the outside, and it reads as
    # the model simply being weaker here than in a terminal. Per role, since
    # the trade is different at each tier: thinking costs latency and output
    # tokens, which is worth it for agent turns and rarely worth it for
    # scout/titles/dream. Off everywhere preserves the old behavior.
    # Models with no reasoning mode ignore the flag.
    # Whether Ollama serves chat models. Set False when the Ollama server is
    # there for embeddings only (for example a CPU-only instance beside a
    # GPU server that hosts the chat model). Its models then stay out of the
    # model registry, so the agent cannot pick one for a worker, call_model
    # or a model switch, and the UI does not list them. A large chat model on
    # such a server takes minutes per reply and its calls time out.
    # Embeddings are not affected.
    ollama_chat_enabled: bool = True
    ollama_think: bool = False  # Primary (llm_model) — agent turns
    ollama_think_background: bool = False  # Background (background_model)
    # Reasoning effort for a self-hosted OpenAI-compatible server (vLLM),
    # sent as the top-level `reasoning_effort` field: none | minimal | low |
    # medium | high | xhigh | max. "" omits the field and leaves the model's
    # own default in force (Inkling 2 Mini: high). Reasoning models cannot
    # switch reasoning off entirely, so this trades depth for latency and
    # output tokens; the output request grows with it (core/llm/reasoning.py).
    # Never sent to api.openai.com or OpenRouter. Background applies to the
    # snooze cycle (memory merges, dream), distill and titles, whichever model
    # they run on, and to any call on a separate background_model. At the
    # default (high) a memory merge can spend its whole output on reasoning
    # and return nothing; "low" is the value to use for Background.
    reasoning_effort: str = ""  # Primary (llm_model) — agent turns
    reasoning_effort_background: str = ""  # Background (background_model)
    # Effort for every round of an agent turn after the first ("" = off: all
    # rounds use reasoning_effort). One-way: round 1 runs at the normal effort,
    # later rounds at this one, and the turn never switches back, because the
    # chat template puts the effort at the start of the prompt and each change
    # makes the server re-read the whole prompt. A per-session effort wins.
    reasoning_effort_tool_rounds: str = ""

    # --- Context ---
    # Context-auto (2026-08): the harness derives per-model limits from live
    # provider metadata instead of manual configuration. When True (default):
    # the context budget is the active model's real window × 0.9 (Ollama
    # /api/show, OpenRouter /models), the output request is capped by the
    # provider-reported completion limit, and Ollama requests carry an
    # explicit num_ctx so the server window matches the harness budget
    # (without it Ollama silently truncates at its own default). When False:
    # context_budget / max_tokens below rule unconditionally.
    context_auto: bool = True
    # VRAM guard for context_auto on Ollama: KV-cache size scales with
    # num_ctx, so running a 256K-window model at full width can exhaust GPU
    # memory or crawl. Effective Ollama window = min(model max, this cap).
    # 0 = uncapped (trust the model max).
    ollama_num_ctx_cap: int = 65_536
    # Fallback context budget when the model registry does not report a
    # context_length for the active model (audit P2: the budget is otherwise
    # derived per-session from the registry at turn start).
    context_budget: int = 192_000
    max_tokens: int = 32_000
    compaction_threshold: float = 0.75
    # Which earlier assistant thinking is echoed back to the model: "turn" =
    # only the current turn's, "all" = every kept reply (the old behavior).
    thinking_echo_scope: str = "turn"
    # A reply that is all thinking and hits the output cap gets one retry at
    # low reasoning effort before the turn ends.
    reasoning_cap_retry: bool = True
    # A user correction that arrives while a generation has run this many
    # seconds stops that generation so the correction is read next. 0 = off.
    steer_interrupt_stream_after_s: int = 10
    compaction_keep_tokens: int = 51_000
    context_critical_threshold: float = 0.85
    # View pruning (audit P2). Previously an unconditional hardcode: every
    # tool result >300 chars beyond the last 10 messages was stubbed on every
    # compile, regardless of budget pressure, with no event. Now it only
    # engages when history chars exceed view_prune_pressure of the (char-
    # equivalent) budget, keeps more recent messages intact, and only stubs
    # genuinely large results. The compiler emits context.view_pruned.
    view_prune_keep_recent: int = 30
    view_prune_min_chars: int = 2000
    # Counted over content plus tool-call arguments, never echoed thinking.
    view_prune_pressure: float = 0.4
    # Stub old tool results and call bodies of finished turns at the start
    # of a new turn, regardless of pressure (the newest
    # view_prune_keep_recent rows, user rows and each turn's last reply stay).
    view_prune_prior_turns: bool = True
    # Turn-boundary ledger (agent-ergonomics plan, Tier 1): a delta block in
    # the volatile tail telling the agent what changed since its previous
    # turn — finished workers/jobs/RLM runs, its previous turn's failed check,
    # open questions, platform restarts. Composition
    # over existing tables; renders nothing when nothing changed. Off = the
    # tail is byte-identical to the pre-ledger shape.
    turn_ledger_enabled: bool = True

    # --- Agent Loop ---
    # Raised 10 -> 50 (audit P2): ten rounds was a weak-local-model-era value
    # that manufactured its own failure (round_ceiling -> reflect escalate) and
    # forced the goal-continuation machinery to paper over it. Goal token/time
    # budgets and the stuck detector are the real spend guards.
    # Raised 50 -> 500 (2026-12-08); settings_version 1 migrates a saved 50.
    max_tool_rounds: int = 500
    # (max_continuations removed in plan 3b — it was referenced nowhere in
    #  core logic; goal continuation_budget is the real, per-goal knob.)
    # Forced follow-up (spec Feature 9): when a turn ends with prose that
    # announces MORE work ("Next, I'll…") instead of doing it, inject one
    # bounded in-turn nudge to keep the agent working rather than paying for
    # a post-hoc reflect retry. The trigger is narrow (future-intent tail, no
    # trailing question, courtesy closers excluded) so finished answers are
    # never looped.
    forced_followup_enabled: bool = True
    forced_followup_max_per_turn: int = 1

    # --- Scout ---
    scout_enabled: bool = True
    scout_timeout: int = 90
    # LLM rounds the scout may spend before the turn starts (1..6). 1 = the
    # preloaded context plus one submit_report call — the turn waits on scout,
    # and each extra round cost ~6 s and re-sent the 15-19k-token prefix on the
    # reference box. Raise it to give scout its search tools back.
    scout_max_rounds: int = 1
    # Run the scout LLM once per session. Later turns get a no-LLM memory search,
    # the tool list stays fixed, and scout text sits after the history so the
    # prompt prefix survives. False restores a scout on every turn.
    scout_first_turn_only: bool = True
    # Memory gate on later typed turns: a small scout-model call decides
    # none|recall|plan and writes the search query. "live" runs it before the
    # briefing (5 s deadline) and acts on it; "shadow" runs it after the main
    # call has started and only logs (scout_gate_shadow); "off" skips it.
    scout_gate_mode: str = "live"
    # Phase 3: workers of narrow kinds (explore, transform, debug) get the
    # model-free report instead of the LLM scout. Off: every worker scouts.
    scout_workers_quick_plan: bool = False
    # Mid-turn hints on tool results: a lesson on the host or command a call
    # names, a skill for an install/build, a local-model tip on working with
    # a large workspace file (core/scout/filehint.py).
    scout_tool_hints_enabled: bool = True
    # Per-item char cap on memory search results injected into scout's user
    # content. Smaller = less context pressure on long-running sessions.
    scout_preload_memory_char_limit: int = 600
    # Retry once when primary scout returns a structurally-valid but empty
    # approach_guidance — this pattern indicates the LLM gave up, not that the
    # task needed no planning.
    scout_retry_on_empty_approach: bool = True
    # When scout exhausts its retries it returns the deterministic stub report.
    # It never calls another model: the harness does not switch models itself.

    # --- Tools / Shell ---
    # Raised 30 -> 600 (2026-12-08); settings_version 1 migrates a saved 30.
    shell_timeout: int = 600
    # A user message sent mid-turn stops a bash command that has already run
    # this long, so the agent reads it now instead of after the command ends.
    # 2026-11-07 (937fd96364ba): a request to pause waited 8 minutes behind a
    # `sleep 1800`, and a later message was lost when the turn was cancelled
    # during a `sleep 600`. 0 disables. Short commands are left to finish.
    shell_user_interrupt_after_s: int = 15
    # Threads for ordinary tool calls. Tools run on their own pool so they can
    # never occupy asyncio's default executor, which every API route needs for
    # its DB reads — see the pool comments in core/tools/executor.py. Sized
    # above the default executor (min(32, cpu+4)) because occupants are blocked
    # on IO, not burning CPU; each also bounds concurrent subprocesses, so
    # raising it costs memory and PIDs rather than throughput.
    tool_executor_workers: int = 32
    # Threads for long-running idle-time background work (dream deep probes,
    # synthesis, backups, memory dedup). Same reasoning as
    # tool_executor_workers — these must never occupy asyncio's default
    # executor, which every API route needs for its DB reads. Small on purpose:
    # occupants are heavyweight and idle-time-only, so a hard ceiling on
    # concurrency matters more than throughput. See core/pools.py.
    background_executor_workers: int = 8
    auto_approve_dangerous: bool = False  # Allow "dangerous" tools without ask_user confirmation
    shell_security_mode: str = "permissive"
    # Per-process virtual-address-space cap applied to every `bash` child via
    # RLIMIT_AS. Must be high enough for Node.js/V8 (CodeRange reserve ~1GB),
    # Playwright, and NumPy/OpenBLAS thread pools. 0 disables the cap.
    shell_address_space_limit_bytes: int = 8 * 1024 * 1024 * 1024  # 8 GB
    # Per-bash-subprocess file write cap (RLIMIT_FSIZE). 0 = no cap.
    # Was hardcoded to 100 MB; raised to 2 GB so legitimate downloads (model
    # files, video, build artifacts) work while still catching dd-loop runaways.
    shell_fsize_limit_bytes: int = 2 * 1024 * 1024 * 1024  # 2 GB
    # --- Background jobs (job_start/job_status/job_tail/job_kill) ---
    # Detached long-compute processes with captured output; born from the
    # ARC-3 campaign where blocking bash calls burned 15+ timeouts on solver
    # searches. Jobs share bash's rlimit knobs above.
    jobs_enabled: bool = True
    # A finished job is announced to its session once, at the next round
    # start (a `notified` marker in the job folder records it). Off: no notice.
    jobs_finish_notice: bool = True
    jobs_max_concurrent: int = 3  # running jobs per session
    # --- Interactive terminal (the `terminal` tool) ---
    # A program on a real pseudo-terminal that stays open between tool calls:
    # ssh sessions, REPLs, installers, full-screen text UIs. Shares bash's
    # command policy, environment and rlimit knobs above.
    terminal_enabled: bool = True
    # Max bytes for file_write / file_edit / multiedit per call. 0 = no cap.
    max_file_write_size: int = 100 * 1024 * 1024  # 100 MB
    # Max file size for file_edit's whole-file fuzzy-match path. Above this the
    # agent should grep + targeted old_string, or sed/awk via bash. 0 = no cap.
    max_edit_read_size: int = 5 * 1024 * 1024  # 5 MB
    shell_allowlist: list = field(
        default_factory=lambda: [
            "python",
            "python3",
            "node",
            "npm",
            "npx",
            "git",
            "ls",
            "cat",
            "head",
            "tail",
            "grep",
            "find",
            "wc",
            "sort",
            "uniq",
            "diff",
            "make",
            "cargo",
            "pip",
            "pip3",
            "curl",
            "wget",
            "tar",
            "unzip",
            "mkdir",
            "cp",
            "mv",
            "touch",
            "echo",
            "pwd",
            "which",
            "date",
            "tee",
            "chmod",
            "file",
            "xargs",
        ]
    )
    # "passthrough" | "denylist" | "allowlist". Defaults to allowlist: the
    # server process holds every provider API key, and "passthrough" handed a
    # copy of os.environ to every bash child (and anything it spawned). The
    # allowlist builds a minimal env from shell_env_allowlist below; PATH, HOME
    # and VIRTUAL_ENV are then set explicitly to the workspace venv, so the
    # sandbox still works. Same posture the RLM child already takes.
    shell_env_mode: str = "allowlist"
    shell_env_denylist: list = field(default_factory=list)
    shell_env_allowlist: list = field(
        default_factory=lambda: [
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "AUDIODEV",
            "AUDIODRIVER",
            "PULSE_SERVER",
            "XDG_RUNTIME_DIR",
            "DISPLAY",
            "WAYLAND_DISPLAY",
        ]
    )

    # --- Memory ---
    memory_recall: bool = True
    # Distillation coverage audit (snooze Activity 14b): sampled re-derivation
    # of a distilled session's durable facts, checked against the store. The
    # feedback loop on the distillation lens itself — misses are recorded (and
    # repaired) instead of staying invisible to every downstream consumer.
    distill_audit_enabled: bool = True
    distill_audit_per_day: int = 2  # sampled sessions per UTC day (0 disables)

    # --- Goals (long-running work, plan Phase 3) ---
    # Persistent cross-turn goals with budgets; only goal_complete finishes
    # one. continuation defaults are opt-in per goal (plan 3b).
    goals_enabled: bool = False

    # --- Skill self-healing (refine skill proposals, auto-apply) ---
    # Refine writes SKILL.md improvement proposals. With auto-apply on (the
    # default) a pending proposal older than the window is machine-checked
    # (see core/skills/proposals.py:_validate_for_auto_apply) and applied
    # with a timestamped backup under data/skill_backups/. A proposal that
    # fails a check waits in the Skills tab. Off: every proposal waits for
    # a click. Rollback is manual (Skills tab or the rollback route).
    skill_proposal_auto_apply: bool = True
    skill_proposal_auto_apply_after_hours: int = 24
    skill_proposal_max_auto_applies_per_day: int = 5

    # --- Session kernel (persistent per-session REPL, off by default) ---
    # Adaptation plan Phase 2: a plain-scaffold ChildREPL per session whose
    # namespace survives tool rounds, turns, and compaction (I1), and — via
    # per-variable dill snapshots — restarts. Same containment posture as
    # RLM (I7): defense-in-depth, the container/VM is the boundary.
    session_kernel_enabled: bool = False

    # --- RLM (recursive long-input processing add-on, off by default) ---
    # Recursive Language Models engine (core/extensions/rlm): processes inputs
    # beyond the context window in a sandboxed child REPL. All call sites gate
    # on rlm_enabled at runtime (hot toggle), except tool registration which
    # follows the web-extension pattern (restart). The rlm_* caps exist to prevent
    # runaway recursion/spend; model roles fall back per resolve_*_model().
    rlm_enabled: bool = False
    rlm_max_depth: int = 1  # 1 = llm_query only; 2+ enables rlm_query recursion
    rlm_max_subcalls: int = 50  # sub-LLM call ledger, shared across depths
    # Raised 900 -> 3600 (2026-12-08); settings_version 1 migrates a saved 900.
    rlm_timeout_seconds: int = 3600  # wall clock per run
    rlm_run_retention_days: int = 30  # workspace/rlm/<run_id> purge age
    # Dream hypotheses accumulate ~57/day on the live box and nothing pruned
    # them; the readers cap their scans at 500 rows, so old rows also fell
    # out of dedup/evidence silently. Terminal statuses only (refuted,
    # expired, archived, promoted) — pending and validated rows are work.
    # Refuted and promoted rows that carry an evidence key are kept at any
    # age: the generator reads them to skip evidence it has already judged.
    dream_hypothesis_retention_days: int = 90

    # --- MCP (Model Context Protocol client) ---
    # Connects to external MCP servers (stdio subprocess or Streamable HTTP)
    # and registers their tools in the ToolRegistry as mcp_<server>_<tool>
    # with source="mcp" — scout curation, the dangerous-tool gate, per-tool
    # health metrics and post-mortems all apply unchanged. Enabled by
    # default but fully inert until a server is configured in
    # data/mcp_servers.json (industry convention: configuring a server IS
    # the opt-in). A hot toggle-off shuts the manager down (stdio children
    # die) but keeps the schemas registered — calls return a clear disabled
    # error, never a run. Design: docs/dev/mcp-integration-plan.md.
    mcp_enabled: bool = True
    # Allow stdio (local subprocess) servers. False = remote-only mode; a
    # stdio entry refuses to connect. The supply-chain valve — a stdio
    # server is arbitrary local code.
    mcp_stdio_enabled: bool = True
    # Safety level stamped on MCP tools with no per-server override.
    # Server-sent annotations may only TIGHTEN this (destructive_hint →
    # dangerous), never loosen it — annotations are server-controlled and
    # therefore untrusted.
    mcp_default_safety: str = "caution"
    mcp_call_timeout: int = 60  # per-call ceiling (s); per-server override in mcp_servers.json
    mcp_connect_timeout: int = 30  # transport open + initialize + tools/list budget (s)
    # Idle stdio servers are suspended (child reaped, tools kept registered,
    # respawned on the next call) after this many seconds. 0 disables.
    # HTTP connections are cheap and never reaped.
    mcp_idle_seconds: int = 900
    mcp_max_servers: int = 10  # configured-server cap (sanity valve, not a quota)
    mcp_max_tools_per_server: int = 50  # excess tools are skipped with a warning
    # Periodic tools/list re-check for servers that don't send listChanged
    # notifications. 0 disables the sweep (manual mcp_reload_server only).
    mcp_refresh_interval_s: int = 900

    # --- Dream (idle-time introspection add-on, off by default) ---
    # Hypothesis generation over memory/post-mortems, validated against
    # recorded outcomes, promoted only through gates — docs/dev/dream-plan.md.
    # Fully inert when off: snooze Activity 14 is skipped and no dream tables
    # are read or written. All call sites gate on dream_enabled at runtime.
    dream_enabled: bool = False
    dream_hypotheses_per_cycle: int = 6  # cap on new hypotheses per dream step
    dream_journal_retention_days: int = 14  # journal sessions kept (1/day)

    # --- Snooze (idle-time self-optimization) ---
    snooze_enabled: bool = True
    snooze_interval_ticks: int = 10  # Check every N maintenance ticks (N * 60s)
    # Hang backstop per cycle — NOT a scheduler. A cycle runs until its
    # activity ladder completes; user activity ends it early (graceful yield,
    # watermark resume). This bound only kills a genuinely wedged cycle.
    # 15 min accommodates slow local models; bump it for very large ones.
    snooze_max_cycle_seconds: int = 900
    # Wall-clock ceiling on one scheduled dispatch (a cron fire). Replaces
    # the old implicit tool_timeout × max_tool_rounds product, which silently quintupled to ~4.2h when max_tool_rounds went 10→50 — a
    # wedged job should fail and notify within the hour.
    cron_dispatch_timeout: int = 3600
    snooze_cooldown_minutes: int = 5  # Min idle time before Snooze starts
    # Lessons at the moment of need (core/lessons.py, 2026-11-06)
    lesson_hints_enabled: bool = True  # past-lesson hint on a matching tool error
    lesson_pitfalls_enabled: bool = True  # [KNOWN PITFALLS] block in scout reports
    capability_map_enabled: bool = True  # missing commands / blocked hosts from tool results
    profile_consolidation_enabled: bool = True

    # --- Orchestration (extension) ---
    max_concurrent_workers: int = 5
    # A blocking await_workers returns as soon as the first worker ends (with
    # a partial marker) instead of waiting for all of them.
    await_return_on_first: bool = True

    # --- Web Search ---
    web_search_enabled: bool = True  # search_web tool only active when True

    # --- Storage ---
    max_fetch_size: int = 100_000
    # Archive, not delete. A chat idle this long leaves the sidebar and its
    # space group; every message stays, it stays searchable, and it opens
    # read-only with a Restore button. Pinned chats are exempt. 0 = never
    # auto-archive (the archive is then a manual filing cabinet, which is
    # still the point — deleting was the only way to clear the list before).
    session_archive_idle_days: int = 30
    # Hard-delete sessions that have been archived this long. Off by
    # default, and deliberately: the archive is what "not delete" means, so
    # a horizon on it is the user opting back in to losing transcripts.
    session_delete_archived_days: int = 0
    # Token-usage rows (the cost ledger) older than this are pruned. Rows
    # outlive their session on purpose, so deleting a chat keeps its spend.
    # 0 or less keeps the ledger forever.
    token_usage_retention_days: int = 400
    # The agent's scratch folder, <workspace>/tmp (its TMPDIR), lives in the
    # bind-mounted data dir and survives rebuilds, so snooze deletes its
    # top-level entries once nothing in them has changed for this many days.
    # 0 disables the sweep.
    workspace_tmp_retention_days: int = 3
    # --- Workspace hygiene (maintenance.py 24h tier, core/retention.py) ---
    # Only reproducible things are swept; work products never are. 0 turns
    # each rule off.
    # Other top-level scratch folders tools leave behind (comma-separated
    # names), aged out like tmp/ but on their own, longer window. Empty for a
    # fresh install; deliberately not in _DEFAULT_MIGRATIONS, so an existing
    # install keeps the list it saved.
    workspace_scratch_dirs: str = ""
    workspace_scratch_retention_days: int = 14
    # Virtualenvs nested inside workspace projects (e.g. summaries/<id>/.venv-diar),
    # never the workspace's own top-level .venv.
    workspace_stale_venv_days: int = 7
    # pip and uv download caches under <workspace>/.cache are emptied once
    # either grows past this many MB.
    workspace_cache_max_mb: int = 4096
    # A bell notice (at most daily) once the workspace passes this size.
    workspace_alert_gb: int = 75

    # --- Space suggestions ---
    # Pernix scans the last N days of ordinary chats at idle and offers to
    # turn a recurring kind of work into a space (or to move loose chats
    # into one that already exists). Off by default, and inert when off:
    # snooze Activity 2d is absent from the ladder entirely, so no
    # background call is spent and no table is read. Nothing is ever
    # created, moved or written to disk without the user clicking accept.
    space_suggest_enabled: bool = False
    space_suggest_window_days: int = 30  # how far back a scan looks
    space_suggest_min_sessions: int = 5  # members a cluster needs to be offered
    space_suggest_min_days: int = 3  # distinct calendar days a cluster needs
    space_suggest_scan_interval_hours: int = 24  # floor between scheduled scans
    space_suggest_ttl_days: int = 14  # pending suggestions expire after this

    # --- Backups (maintenance.py 24h tier; scripts/backup.py on demand) ---
    # How many timestamped snapshots to keep in data/backups. Rotation is
    # per-artifact (DB snapshots and memory corpora rotate independently), so
    # a restore always has a matching pair. 0 disables scheduled backups;
    # values are clamped to 0..90 at use time because a typo here fills the
    # disk on a machine nobody is watching.
    backup_keep_count: int = 7
    # Apply backup_keep_count to data/.backups too, in the daily tier. The
    # deploy runbook copies sessions-<stamp>.db + settings-<stamp>.json there
    # before every deploy and nothing else ever rotated them. Only snapshots
    # rotation recognizes are touched; hand-named folders and files are not.
    legacy_backups_auto_rotate: bool = True

    # --- Browser (Playwright) ---
    browser_enabled: bool = True  # browse_web tool only registered when True
    browser_headless: bool = True  # False = headed mode (for login flows, debugging)
    browser_timeout: int = 30  # Page load timeout in seconds
    # Interactive pages (the `browser` tool): a page that stays open between
    # tool calls so the agent can click, type, take screenshots and run script.
    browser_max_sessions: int = 2  # open pages per session

    # --- Voice Input (STT) ---
    # How the mic button turns speech into chat input. Each engine has a
    # different privacy profile (surfaced as a disclaimer in Settings → Voice):
    #   off           — no mic button
    #   local_whisper — transcribed on this machine via faster-whisper; audio never leaves the box
    #   remote_whisper— recording uploaded to an OpenAI-compatible /audio/transcriptions endpoint
    #   model_direct  — recording attached to the message; the active chat model hears the audio
    #                   (local for Ollama models, leaves the machine for cloud providers)
    #   web_speech    — browser dictation; audio goes to the browser vendor's speech service
    voice_mode: str = "off"
    voice_whisper_model: str = "base"  # faster-whisper size: tiny | base | small | medium | large-v3
    voice_remote_url: str = ""  # OpenAI-compatible base URL, e.g. https://api.openai.com/v1
    voice_remote_model: str = "whisper-1"  # model name sent to the remote transcription endpoint
    voice_language: str = ""  # ISO-639-1 hint for whisper engines ("" = autodetect)
    # Fall back to browser dictation when the chosen engine is unavailable
    # (whisper not installed, model has no audio support). Off by default —
    # enabling it is the user's explicit acknowledgment that fallback audio
    # is processed by their browser vendor, not this machine.
    voice_web_speech_fallback: bool = False
    # Send the message automatically once dictation produces a non-empty
    # transcript. Applies to the transcription engines only — model_direct
    # voice notes stay manual (no transcript exists to prove speech was
    # captured before spending a model turn).
    voice_auto_send: bool = False

    # --- Retries (deterministic) ---
    # A failing gate or worker check re-runs the turn up to this many times.
    # Named reflect_max_retries[_worker] before 3.5.2; load() still reads the
    # old names (see _RENAMED_KEYS).
    check_max_retries: int = 2
    check_max_retries_worker: int = 2  # Separate cap for worker sessions — bounds fan-out cost
    # Deterministic worker checks (core/worker_checks.py): named deliverable
    # files exist, a stated size budget holds, deterministic gates. They fill
    # the worker result header the parent reads.
    worker_checks_enabled: bool = True
    # A worker whose task names an output file it never wrote, or whose file
    # exceeds a size budget the task states, gets ONE automatic retry
    # (through the gate-retry path).
    worker_deliverable_retry: bool = True
    post_mortem_retention_days: int = 90  # Days to keep synthesized post-mortems before snooze sweeps them
    # Notifications had NO retention at all — the table only ever shrank by
    # manual dismiss clicks, and idle-loop producers refill it on a fixed
    # cadence. 0 = keep forever (the old behavior).
    notification_retention_days: int = 30

    # --- Notifications ---
    notify_webhook_url: str = ""  # POST here when ask_user fires (empty = disabled)
    notify_webhook_timeout: int = 10  # HTTP timeout in seconds
    # Web Push floor: only notifications at or above this urgency buzz a
    # phone (low | normal | high | urgent). Agent questions always push.
    # The bell in the app still shows everything.
    push_urgency_floor: str = "normal"
    vapid_private_key: str = ""  # EC P-256 raw scalar, base64url; auto-generated at first startup
    vapid_public_key: str = ""  # URL-safe base64; auto-generated at first startup
    vapid_subject: str = "mailto:admin@localhost"  # Identifies the push sender
    # Tiered notifications (core/notices.py). Every notification belongs to a
    # category and each category has ONE tier: interrupt (badge + push), bell
    # (quiet item in the bell), log (activity log only) or drop. Overrides map
    # an area ("jobs") or a category ("jobs.failed") to a tier; the
    # default {} needs no tuning. notify_tiers_enabled=False is the kill
    # switch: every category goes back to a bell row with its legacy urgency.
    notify_tiers_enabled: bool = True
    notify_tier_overrides: dict = field(default_factory=dict)

    # --- CORS ---
    cors_origins: list = field(default_factory=list)  # Empty = localhost only

    # --- Network & Security ---
    network_enabled: bool = False  # True = bind 0.0.0.0 + require HTTPS
    ssl_mode: str = "self_signed"  # "self_signed" | "custom"
    ssl_cert_path: str = ""  # Custom cert PEM path (redacted in API)
    ssl_key_path: str = ""  # Custom key PEM path (redacted in API)
    auth_token: str = ""  # Bearer token for network mode (auto-generated)
    # Skip auth for requests originating from 127.0.0.1/::1. Correct for the
    # default single-host deployment. Set false when a reverse proxy fronts
    # Pernix: proxied requests arrive from loopback and would otherwise
    # bypass the token entirely.
    trust_local_requests: bool = True

    # --- Server (not persisted) ---
    db_path: str = "data/sessions.db"
    host: str = "127.0.0.1"
    port: int = 8090
    workspace_dir: str = "data/workspace"
    memory_dir: str = "data/memories"
    skills_dir: str = "data/skills"

    @property
    def workspace_venv_python(self) -> str:
        """Path to the workspace venv Python executable."""
        return str(Path(self.workspace_dir).resolve() / ".venv" / "bin" / "python")

    def save(self) -> None:
        """Persist settings to JSON, excluding machine-specific fields."""
        import tempfile

        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if k not in _NO_PERSIST | _RUNTIME_ONLY}
        # Atomic write: temp file + rename prevents corruption on concurrent saves
        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(SETTINGS_PATH.parent), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, str(SETTINGS_PATH))
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls) -> "Settings":
        """Load settings from JSON with type coercion. Unknown keys ignored."""
        instance = cls()
        if not SETTINGS_PATH.exists():
            return instance

        try:
            data = json.loads(SETTINGS_PATH.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load settings: %s", e)
            return instance

        if not isinstance(data, dict):
            logger.warning("Failed to load settings: not a JSON object")
            return instance
        # Independent of settings_version: an old name can sit in a file of
        # any version, and the copy must not depend on the default migration.
        for old, new in rename_legacy_keys(data):
            logger.info("Setting %s was renamed to %s; the old name is read until 3.5.3", old, new)
        _note_removed_keys(data)

        valid_fields = {f.name for f in fields(instance)} - _NO_PERSIST - _RUNTIME_ONLY
        for key, value in data.items():
            if key not in valid_fields:
                continue
            current = getattr(instance, key)
            try:
                # Skip empty strings when the default is non-empty (e.g. base
                # URLs, enums), except for fields where "" means "none".
                if isinstance(current, str) and current and value == "" and key not in _CLEARABLE_STR_FIELDS:
                    continue
                if isinstance(current, bool):
                    if isinstance(value, bool):
                        setattr(instance, key, value)
                    else:
                        setattr(instance, key, str(value).lower() in ("true", "1", "yes"))
                else:
                    setattr(instance, key, type(current)(value))
            except (ValueError, TypeError) as e:
                logger.warning("Failed to coerce setting %s=%r: %s", key, value, e)

        try:
            from_version = int(data.get("settings_version", 0))
        except (TypeError, ValueError):
            from_version = 0
        if from_version < SETTINGS_VERSION:
            instance._migrate(data, from_version)

        # After the migration, so a migrated value is clamped like any other.
        instance._clamp_unsafe_values()
        return instance

    def _migrate(self, data: dict, from_version: int) -> None:
        """Move defaults saved by an older release to this release's defaults.

        Called by load() only, on the loaded instance; it does not save. The
        caller (run.py at startup) persists the result once.
        """
        changes = []
        for version in sorted(_DEFAULT_MIGRATIONS):
            if version <= from_version or version > SETTINGS_VERSION:
                continue
            for key, (old_default, new_default) in _DEFAULT_MIGRATIONS[version].items():
                if key in data:
                    before = getattr(self, key)
                    if before != old_default:
                        continue  # set by hand: keep it
                else:
                    before = old_default
                setattr(self, key, new_default)
                if before != new_default:
                    changes.append((key, before, new_default))
        self.settings_version = SETTINGS_VERSION
        self._migrated_from = from_version
        self._migration_changes = tuple(changes)

    # Settings whose value is used as a divisor, a semaphore size or a
    # timeout budget: a zero or negative one does not degrade, it breaks a
    # loop. snooze_interval_ticks = 0 raised ZeroDivisionError on every
    # maintenance tick — swallowed by the tick handler, so snooze simply
    # never ran again and the log filled with tracebacks.
    _MIN_SAFE_VALUES = {
        "snooze_interval_ticks": 1,
        "snooze_max_cycle_seconds": 1,
        "llm_max_concurrent": 1,
        "openai_max_concurrent": 1,
        "openrouter_max_concurrent": 1,
        "max_concurrent_workers": 1,
        "max_tool_rounds": 1,
        "cron_dispatch_timeout": 1,
        "mcp_call_timeout": 1,
        "mcp_connect_timeout": 1,
        "mcp_max_servers": 1,
    }

    def _clamp_unsafe_values(self) -> None:
        """Raise any of the above back to its floor, loudly.

        Type coercion alone is not validation: a hand-edited settings.json
        (or an older API write) can put a 0 in a field the code divides by
        or sizes a scheduler from.
        """
        for name, floor in self._MIN_SAFE_VALUES.items():
            try:
                value = int(getattr(self, name))
            except (AttributeError, TypeError, ValueError):
                continue
            if value < floor:
                logger.warning("Setting %s=%r is below the safe minimum; using %d", name, value, floor)
                setattr(self, name, floor)


def load_env() -> None:
    """Load .env file into os.environ (does not overwrite existing vars)."""
    for key, value in _parse_env().items():
        if key not in os.environ:
            os.environ[key] = value


def write_env_var(key: str, value: str | None, path: Path = ENV_PATH) -> None:
    """Persist or remove a single KEY=value pair in .env.

    Round-trips the file so unrelated keys, blank lines, and comments are
    preserved. Setting value=None or "" removes the entry.

    Used by /api/settings/apikey so a key set in the Settings UI survives
    restarts (without it, only os.environ is updated and the next process
    re-reads .env from disk and loses the value).
    """
    key = key.strip()
    if not key:
        return
    lines: list[str] = []
    if path.exists():
        lines = path.read_text().splitlines()

    new_lines: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        # Preserve comments and blanks verbatim
        if not stripped or stripped.startswith("#"):
            new_lines.append(line)
            continue
        if "=" not in stripped:
            new_lines.append(line)
            continue
        existing_key, _, _existing_value = stripped.partition("=")
        if existing_key.strip() != key:
            new_lines.append(line)
            continue
        # Match: replace or skip
        if value:
            new_lines.append(f"{key}={value}")
            replaced = True
        else:
            replaced = True  # drop the line entirely
    if value and not replaced:
        # Append at end with a trailing newline if needed
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        new_lines.append(f"{key}={value}")

    # Always end with a newline so subsequent appends don't run into the last value
    output = "\n".join(new_lines)
    if output and not output.endswith("\n"):
        output += "\n"
    path.write_text(output)


# Load env on import, then create settings singleton
load_env()
settings = Settings.load()

# Populate openrouter_models from env if not already set in settings.json
if not settings.openrouter_models:
    env_models = os.environ.get("OPENROUTER_MODELS", "")
    if env_models:
        settings.openrouter_models = [m.strip() for m in env_models.split(",") if m.strip()]

# Populate openai_models from env if not already set in settings.json
if not settings.openai_models:
    env_models = os.environ.get("OPENAI_MODELS", "")
    if env_models:
        settings.openai_models = [m.strip() for m in env_models.split(",") if m.strip()]
