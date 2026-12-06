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
APP_VERSION = "3.5.1"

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

    # --- LLM Providers ---
    llm_base_url: str = "http://localhost:11434/v1"
    # Three chat-model roles, any provider (2026-08 consolidation):
    #   llm_model        — PRIMARY: agent turns AND every quality-critical
    #                      call (compaction summaries, reflect verdicts,
    #                      eval). Anything the primary must trust runs here.
    #   background_model — BACKGROUND: the fast/offline tier — scout, titles,
    #                      distill/ingest, snooze activities, dream,
    #                      RLM sub-calls. Empty = llm_model.
    #   fallback_model   — BACKUP: used when a Primary or Background call
    #                      fails (stream failover, provider failover, scout
    #                      last resort, one-shot retry). Empty = no backup.
    # Per-request overrides (switch_model, spawn_worker(model=), worker
    # specs) remain the task-scoped axis.
    llm_model: str = ""
    fallback_model: str = ""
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
    # Wall-clock cap on one turn's LLM use (0 = unlimited, the default). It
    # was 1800, which cut long jobs mid-item (a 319-video ingest stopped at
    # video 20 and sat idle for 100 minutes): the clock counts the whole turn,
    # and slots are taken one call at a time, so it never protected other
    # sessions. The stuck detector, max_tool_rounds and Stop are the guards.
    llm_session_timeout: int = 0
    # After a provider rejects a call for exhausted quota (daily key cap,
    # billing hard limit), the stream ladder refuses to fail over TO that
    # model for this many seconds. Each failover attempt otherwise pays one
    # doomed request and — worse — replaces the original error with the
    # quota 403, masking what actually went wrong (0 disables the breaker).
    provider_quota_cooldown_s: int = 600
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
    model_price_refresh_hours: int = 24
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
    # Shed old thinking in steps of this fraction of the budget, so the cut
    # point stays put for many rounds and the prompt cache survives.
    thinking_shed_step: float = 0.35
    # Prune old tool-result views in steps of this fraction of the
    # view-prune pressure line, so the cut point holds for many rounds and
    # the prompt cache survives. 0 = the old rule (no stepping).
    view_prune_step: float = 0.35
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
    # Inside the echo scope only the newest rows that carry thinking echo it,
    # the cut moving in whole steps of this many rows (so N to 2N - 1 echo,
    # and the prompt changes at the cut once every N rounds). 0 = no limit.
    thinking_echo_keep_rows: int = 12
    # When the windowed thinking is over this many chars, the cut moves
    # forward by further whole steps until it is under. 0 = no cap.
    thinking_echo_max_chars: int = 120_000
    # Ceiling on the total bytes of attachment data inlined into one compile
    # (core/context/compiler.py). Past it, the oldest attachments are dropped
    # back to text markers. 32MB fits audio (a 19MB WAV → ~25MB base64).
    max_inline_attach_bytes: int = 32 * 1024 * 1024
    # Turn-boundary ledger (agent-ergonomics plan, Tier 1): a delta block in
    # the volatile tail telling the agent what changed since its previous
    # turn — finished workers/jobs/RLM runs, its last reflect verdict,
    # open questions, canary regressions, platform restarts. Composition
    # over existing tables; renders nothing when nothing changed. Off = the
    # tail is byte-identical to the pre-ledger shape.
    turn_ledger_enabled: bool = True

    # --- Agent Loop ---
    # Raised 10 -> 50 (audit P2): ten rounds was a weak-local-model-era value
    # that manufactured its own failure (round_ceiling -> reflect escalate) and
    # forced the goal-continuation machinery to paper over it. Goal token/time
    # budgets and the stuck detector are the real spend guards.
    max_tool_rounds: int = 50
    # Extra full round-budgets a healthy turn may receive when it exhausts
    # max_tool_rounds mid-task (tools ran, no error, no stuck spiral). 0
    # disables. ARC-3 sweep: the cap was the binding constraint on deep work.
    round_cap_auto_continue: int = 1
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
    # Per-item char cap on memory search results injected into scout's user
    # content. Smaller = less context pressure on long-running sessions.
    scout_preload_memory_char_limit: int = 600
    # Retry once when primary scout returns a structurally-valid but empty
    # approach_guidance — this pattern indicates the LLM gave up, not that the
    # task needed no planning.
    scout_retry_on_empty_approach: bool = True
    # When scout (Background role) exhausts its retries, it falls through to
    # settings.fallback_model (Backup) for one more attempt before the
    # deterministic stub report.

    # --- Tools / Shell ---
    tool_timeout: int = 300
    shell_timeout: int = 30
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
    # Longest job_status(wait_s=...) block; the call returns at job end, on a
    # user message, or on cancel, whichever comes first.
    jobs_status_max_wait_s: int = 600
    jobs_max_concurrent: int = 3  # running jobs per session
    jobs_default_timeout_s: int = 7200  # wall-clock cap via coreutils timeout
    jobs_max_timeout_s: int = 21600  # ceiling for caller-supplied caps
    # --- Interactive terminal (the `terminal` tool) ---
    # A program on a real pseudo-terminal that stays open between tool calls:
    # ssh sessions, REPLs, installers, full-screen text UIs. Shares bash's
    # command policy, environment and rlimit knobs above.
    terminal_enabled: bool = True
    terminal_max_per_session: int = 4  # open terminals per session
    terminal_idle_timeout_s: int = 1800  # closed after this long without a tool call. 0 = never
    terminal_max_lifetime_s: int = 21600  # hard cap on one terminal's life. 0 = none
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
    # Distill caps the weight of a prohibition the agent asserted on its own
    # (a refusal) until the turn's grade confirms it.
    distill_cap_asserted_prohibitions: bool = True

    # --- Gates / goals (long-running work, plan Phase 3) ---
    # Deterministic gates: user-authored shell checks that run before
    # Reflect; a failing gate mechanically clamps a pass verdict to retry.
    # A passing gate verifies only what that gate checks.
    gates_enabled: bool = False
    # Persistent cross-turn goals with budgets; only goal_complete finishes
    # one. continuation defaults are opt-in per goal (plan 3b).
    goals_enabled: bool = False

    # --- Golden-task canary suite (plan 3.5, off by default) ---
    # Canned tasks + deterministic gates run headlessly through the full
    # pipeline in session_type="canary" sessions. Zero rows, zero behavior
    # change while off.
    #
    # Canaries are CHANGE-DRIVEN: they run after a deploy or a model swap, or
    # when you press Run — never on a wall clock.
    canary_enabled: bool = False
    canaries_dir: str = "data/canaries"
    canary_retention_days: int = 30
    # The suite is hand-curated: it neither grows nor maintains itself.
    # DELETE /api/canary/{name} moves a canary to .retired/, and snooze
    # retention deletes it for good after canary_purge_after_days.
    canary_purge_after_days: int = 30  # retired canaries older than this are deleted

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
    # Idle reap threshold. Deliberately BELOW the session reap (1800s in
    # maintenance.py): session reap pops the AgentSession, and a kernel
    # outliving its session would leak as an orphan process.
    kernel_idle_seconds: int = 1500
    kernel_snapshot_max_bytes: int = 256 * 1024 * 1024
    kernel_max_concurrent: int = 3  # live kernels across all sessions (LRU reap beyond)
    # Warn the agent inside repl results when the kernel child's RSS passes
    # this watermark (field case: 7.4GB child, then in-cell MemoryErrors —
    # the crash arrived with no warning). 0 disables.
    kernel_rss_warn_bytes: int = 4 * 1024 * 1024 * 1024  # 4 GB
    # Tool results larger than this (chars) are loaded into the kernel as
    # tool_result_<n> variables with only a head/tail stub in context
    # (prompt-as-a-variable, plan 2c). Every tool except the small exclusion
    # set in core/tools/executor.py qualifies.
    large_result_bind_threshold: int = 20_000

    # --- RLM (recursive long-input processing add-on, off by default) ---
    # Recursive Language Models engine (core/extensions/rlm): processes inputs
    # beyond the context window in a sandboxed child REPL. All call sites gate
    # on rlm_enabled at runtime (hot toggle), except tool registration which
    # follows the web-extension pattern (restart). The rlm_* caps exist to prevent
    # runaway recursion/spend; model roles fall back per resolve_*_model().
    rlm_enabled: bool = False
    rlm_max_iterations: int = 20  # root REPL turns per run
    rlm_max_depth: int = 1  # 1 = llm_query only; 2+ enables rlm_query recursion
    rlm_max_subcalls: int = 50  # sub-LLM call ledger, shared across depths
    rlm_max_concurrent_subcalls: int = 3
    rlm_timeout_seconds: int = 900  # wall clock per run
    # Lower cap for a run started by a worker: the parent waits on the worker
    # meanwhile. The run's timeout is min(rlm_timeout_seconds, this).
    rlm_worker_timeout_seconds: int = 900
    rlm_run_retention_days: int = 30  # workspace/rlm/<run_id> purge age
    # Worker sessions (spawned by spawn_worker) had no retention at all: the
    # live box held 36, eleven older than a month, with 7 MB of messages.
    # This is the TRANSCRIPT window, and it only starts once the work has
    # reached a resting place: the result was read, or the task was abandoned.
    worker_session_retention_days: int = 30
    # The abandonment horizon. Protecting unread and non-terminal workers
    # would otherwise retain every worker forever, which is its own defect —
    # past this, a task nobody came back for is treated as abandoned and its
    # transcript becomes prunable (its result manifest is kept regardless).
    worker_abandoned_after_days: int = 180
    # Result-manifest retention, deliberately far longer than the transcript
    # window: the manifest is small and it is the last record of what a worker
    # produced. A title-and-date digest is not a research result.
    worker_result_manifest_retention_days: int = 365
    # Dream hypotheses accumulate ~57/day on the live box and nothing pruned
    # them; the readers cap their scans at 500 rows, so old rows also fell
    # out of dedup/evidence silently. Terminal statuses only (refuted,
    # expired, archived, promoted) — pending and validated rows are work.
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
    # Server-supplied tool descriptions are untrusted text headed for the
    # system prompt: cap them (chars) before registration.
    mcp_max_description_chars: int = 1024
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
    dream_max_pending: int = 200  # validation backlog cap: above it, generation pauses
    dream_validation_replays_per_day: int = 8  # counterfactual scout-replay budget
    dream_report_interval_days: int = 7  # dream report cadence
    dream_journal_retention_days: int = 14  # journal sessions kept (1/day)
    dream_rlm_probe: bool = False  # deep cross-file probes via RLM (needs rlm_enabled)
    dream_rlm_probe_interval_days: int = 7  # min days between probes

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
    snooze_dedup_interval_days: int = 7  # Days between dedup sweeps per file
    snooze_consolidation_interval_hours: int = 24  # Hours between consolidation scans
    snooze_consolidation_cluster_threshold: float = 0.55  # Min pair score to cluster
    # Move ledger (2026-11-06): every sweep move goes through
    # store.relocate_entries, which refuses a body moved within the cooldown,
    # a move that reverses the body's last move, and a body already moved
    # `memory_move_breaker` times in 30 days. Stops split<->reroute and
    # split<->consolidate oscillation (143 MB store, 9 MB live).
    memory_move_cooldown_days: int = 7
    memory_move_breaker: int = 3
    memory_reroute_high_cap: int = 50  # high-confidence reroutes per cycle
    memory_compact_files_per_cycle: int = 25  # compaction rung budget
    # Lessons at the moment of need (core/lessons.py, 2026-11-06)
    lesson_hints_enabled: bool = True  # past-lesson hint on a matching tool error
    lesson_pitfalls_enabled: bool = True  # [KNOWN PITFALLS] block in scout reports
    capability_map_enabled: bool = True  # missing commands / blocked hosts from tool results
    # User profile lifecycle (core/memory/profile.py, 2026-11-06)
    profile_daily_cap: int = 15  # automatic profile facts written per 24 h (reflect + snooze)
    # Calibrated for nomic task-prefixed vectors (2026-11-06): the prefix lifts
    # every cosine, so the old 0.88 / 0.85 lines moved to the values that keep
    # the same number of profile pairs above them (38 and 79 of 1.95M).
    profile_gate_cosine: float = 0.92  # skip a fact this close to a stored one
    profile_cluster_cosine: float = 0.89  # near-duplicates merged by the snooze pass
    profile_consolidation_enabled: bool = True
    profile_alert_entries: int = 2500  # churn notice when live profile entries exceed this

    # --- Session Queuing ---
    max_pending_messages: int = 10  # Max queued messages per session (backpressure)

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
    # names), aged out like tmp/ but on their own, longer window.
    workspace_scratch_dirs: str = "obscura-tmp"
    workspace_scratch_retention_days: int = 14
    # Virtualenvs nested inside workspace projects (e.g. summaries/<id>/.venv-diar),
    # never the workspace's own top-level .venv.
    workspace_stale_venv_days: int = 7
    # pip and uv download caches under <workspace>/.cache are emptied once
    # either grows past this many MB.
    workspace_cache_max_mb: int = 4096
    # A bell notice (at most daily) once the workspace passes this size.
    workspace_alert_gb: int = 75
    # data/kernels/<session_id>/ snapshots untouched this long are deleted;
    # that session's next kernel starts empty.
    kernel_snapshot_retention_days: int = 30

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
    browser_session_idle_s: int = 900  # a page is closed after this long without a tool call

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

    # --- Reflect (post-execution verification) ---
    reflect_enabled: bool = True  # Run Reflect after agent turns
    reflect_max_retries: int = 2  # Max retry attempts before giving up
    reflect_max_retries_worker: int = 2  # Separate cap for worker sessions — bounds fan-out cost (2 retries allowed)
    reflect_min_messages: int = 3  # Min messages to trigger (skip trivial exchanges)
    # Materiality floor for non-pass verdicts (2026-08-27 audit): the prompt
    # defines confidence <0.5 as "evidence is ambiguous" and the materiality
    # bar grades ambiguity as pass — yet low-confidence retry/escalate
    # verdicts kept landing (a 0.45-confidence escalate over evidence the
    # verifier itself couldn't see). A non-pass verdict the model grades
    # below this floor is downgraded to pass-with-lessons mechanically.
    # Coerced verdicts (malformed grades) are exempt and stay conservative.
    # 0 disables.
    reflect_nonpass_confidence_floor: float = 0.5
    reflect_full_transcript: bool = (
        False  # DEPRECATED: reflect now always sees the per-attempt transcript; kept as a no-op for backwards compat
    )
    reflect_emit_digest_on_pass: bool = (
        False  # Have reflect emit a turn_digest even on pass verdicts (debug/audit; default off saves tokens)
    )
    reflect_experience: bool = (
        True  # Parse reflect's per-turn experience read (sentiment, friction, user observations)
        # and feed it to post-mortems / user-profile memory. Prompt always asks for it.
    )
    # Interactive turns don't pay for their own verification. Reflect is
    # synchronous today — 370 runs over 14 days on the box measured a 16.5s
    # median and a 47s p90 between the agent's last word and IDLE_READY, all
    # of it in front of a waiting human. With this on, "normal" sessions
    # finalize immediately and the grade runs later, observe-only: lessons,
    # post-mortem and experience records are written exactly as before, but no
    # verdict can re-run the turn. Retry-capable reflect stays synchronous for
    # cron/worker/canary, where nobody is waiting and a retry is free of
    # interaction cost. Deterministic gates still run (and still clamp)
    # in-line — they're cheap and material by construction.
    reflect_deferred_normal: bool = True
    # 2026-11-05 review (three reviewers, live data): an LLM verdict no longer
    # re-runs a turn. 52 hand-classified retries: 42% fixed something real,
    # 58% were cosmetic, wasted or wrong; canaries 0 wins; the FP8 grader
    # contradicts itself on identical evidence. Off = reflect is a "debrief"
    # everywhere: observe-only, off the critical path, extracting lessons and
    # user observations. Deterministic gates (and the worker deliverable
    # check) remain the only automatic retry trigger. On restores the old
    # synchronous grade-and-retry for cron/worker/canary.
    reflect_llm_retry: bool = False
    # Bell notifications driven by reflect (non-pass verdicts, retries
    # exhausted, budget/circuit breaker). 45 ever sent, 41 bulk-dismissed, 0
    # acted on, 22 were parse-failure noise. Off by default.
    reflect_notify: bool = False
    # Ask the provider for JSON-constrained decoding on reflect calls. Plain
    # replies parsed 5/12 under load in the 2026-11-05 probe; JSON mode 11/12.
    reflect_json_mode: bool = True
    # Debrief lessons (tool/process/environment/domain) written to memory as
    # entry_type="lesson", through the store's duplicate gate. 0 disables.
    reflect_max_lessons: int = 3
    # Deterministic worker checks (core/worker_checks.py): named deliverable
    # files exist, deterministic gates, grounding of cited ids. They fill the
    # worker result header the parent reads, in place of the LLM verdict.
    worker_checks_enabled: bool = True
    # A worker whose task names an output file it never wrote gets ONE
    # automatic retry (through the gate-retry path). The class of worker retry
    # that actually paid in the review: "named deliverable never written".
    worker_deliverable_retry: bool = True
    # A deferred grade used to be DROPPED the moment the user replied inside
    # the quiet window — the "only the latest turn gets graded" rule. On the
    # box that silently ungraded roughly a quarter of all turns, and it threw
    # away the single best piece of ground truth there is: what the user said
    # NEXT. With this on, turn N is graded anyway when a real turn N+1 starts,
    # against the message-id range captured when the grade was scheduled, with
    # the user's next message handed to the verifier as evidence ("did they
    # correct us, or move on?"). Cost stays bounded by one in-flight deferred
    # grade per session; turns with no reply keep the reflect_defer_idle_s
    # path. Off restores the latest-turn-only rule.
    reflect_next_turn_grading: bool = True
    reflect_defer_idle_s: int = (
        300  # Quiet period before a deferred grade runs. A turn superseded by a newer
        # one inside this window is never graded — only the latest completed turn is.
        # Keep this comfortably above one turn's tail: the grade only runs on an
        # IDLE_READY session, so a near-zero delay finds the turn still finalizing
        # and skips it.
    )
    reflect_digest_max_chars_per_excerpt: int = (
        2000  # Per-call result_excerpt cap inside the turn_digest (defensive trim at parse time)
    )
    reflect_retry_budget_cap_s: int = (
        600  # Ceiling on the computed min-budget-for-retry threshold (seconds). Prevents high
        # scout_timeout values from blocking retries when plenty of wall-clock time remains.
        # Formula is min(scout_timeout × 3 + 30, this cap). Raise to be more conservative.
    )
    # Grader hold-out (core/reflect_holdout.py): nightly, the reflect grader
    # is run against data/eval/grader/*.json — turns whose correct verdict is
    # already known — and the score lands in snooze_state under
    # `trust.grader_holdout`. Nothing else grades the grader, and its verdict
    # mix has drifted before. The fixtures never enter memory, the workspace,
    # or post_mortems; a hold-out the loop can learn from measures nothing.
    grader_holdout_enabled: bool = True
    grader_holdout_schedule: str = "30 3 * * *"  # cron expression, UTC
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
    vapid_private_key: str = ""  # EC P-256 PEM; auto-generated at first startup
    vapid_public_key: str = ""  # URL-safe base64; auto-generated at first startup
    vapid_subject: str = "mailto:admin@localhost"  # Identifies the push sender
    # Tiered notifications (core/notices.py). Every notification belongs to a
    # category and each category has ONE tier: interrupt (badge + push), bell
    # (quiet item in the bell), log (activity log only) or drop. Overrides map
    # an area ("canary") or a category ("canary.sweep_failed") to a tier; the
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

        valid_fields = {f.name for f in fields(instance)} - _NO_PERSIST - _RUNTIME_ONLY
        for key, value in data.items():
            if key not in valid_fields:
                continue
            current = getattr(instance, key)
            try:
                # Skip empty strings when the default is non-empty (e.g. base URLs)
                if isinstance(current, str) and current and value == "":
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

        instance._clamp_unsafe_values()
        return instance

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
        "max_pending_messages": 1,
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
