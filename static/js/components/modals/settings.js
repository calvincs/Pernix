// Pernix — Settings modal with tabs

import { el, text, clear, setSanitizedSvg } from '../../render.js';
import { icon } from '../../icons.js';
import { del, get, post, setAuthToken } from '../../api.js';
import { getPermission, requestPermission } from '../../notifications.js';
import { getTheme, setTheme } from '../../theme.js';
import { runVoiceTest } from '../../voice.js';
import { announce, openOverlay } from '../../a11y.js';
import { notify } from '../../feedback.js';
import { confirmDanger } from './confirm.js';
import { bindStripScroll } from '../file-panel.js';
import { isTouch } from '../../mobile.js';

let _overlay = null;
let _closeOverlay = null;  // teardown from a11y.js openOverlay()
let _statusTimer = null;  // pending auto-clear of the footer status line
let _original = {};  // snapshot of settings when modal opened
let _models = [];    // [{id, valid: null|true|false, info: {}}]
let _openaiModels = [];  // [{id}] — openai_models; no validate endpoint, so no marks
let _availableModels = [];  // [{id, provider, ...}] from GET /api/models
let _ollamaModels = [];     // [{name, size, family, parameter_size, quantization}]
let _ollamaError = '';
let _ollamaLoading = false;

// Settings the server refuses to change over the API (api/routers/health.py
// _LOCKED_FIELDS). A POST carrying one is refused with a 400, so the
// controls render read-only instead of offering an edit that cannot take.
//
// The schema's `locked` flag is the authority (_isLocked); this set is only
// the fallback for a server whose schema did not load or does not publish
// the key (auth_token is redacted, so it never appears there).
const LOCKED_KEYS = new Set([
    'shell_security_mode',
    'shell_allowlist',
    'shell_env_mode',
    'shell_env_denylist',
    'shell_env_allowlist',
    'auto_approve_dangerous',
    'auth_token',
    'mcp_stdio_enabled',
    'trust_local_requests',
    'cors_origins',
    // The Web Push key pair: core/push.py writes both at boot; changing
    // either alone breaks push for every stored subscription.
    'vapid_private_key',
    'vapid_public_key',
]);

const LOCKED_NOTE = 'Edit-locked. The settings API rejects changes to this field so a prompt-injected '
    + 'agent cannot widen its own sandbox or access through it. Change it in data/settings.json and restart.';

/** Is this key edit-locked? The server's schema says so when it publishes the
 *  key; otherwise the hard-coded list above, which matches today's server. */
function _isLocked(key) {
    const rec = _schemaFor(key);
    if (rec && typeof rec.locked === 'boolean') return rec.locked;
    return LOCKED_KEYS.has(key);
}

// What the restart badge says, per kind of restart the schema reports
// (`restart_kind`). The short clause leads; the second sentence says why.
const RESTART_KIND_NOTES = {
    server: 'Needs a server restart. Saving stores the value; the running server keeps the old one until then.',
    router: 'Applies after a restart (provider slots). Saving stores the value; the running process keeps '
        + 'its current slot count until the server restarts.',
    tools: 'Applies after a restart (tool set). The runtime checks honour this immediately, but the '
        + 'agent-facing tools only appear or disappear after a restart.',
};

/** The restart badge's text for a field, or '' for none. The schema's
 *  `restart_kind` wins when published ('' = no restart); a server without it
 *  falls back to the field's own `restart` prose. */
function _restartNote(field) {
    const rec = _schemaFor(field.key);
    if (rec && typeof rec.restart_kind === 'string') {
        if (!rec.restart_kind) return '';
        return RESTART_KIND_NOTES[rec.restart_kind] || RESTART_KIND_NOTES.server;
    }
    return field.restart || '';
}

// The server only reports restart_required for the network group, but many
// other values are read exactly once at startup — when the LLM router is
// constructed, when tools register — so a live save persists them while the
// running process keeps the old ones.
//
// Which keys those are is already declared, per field, as the `restart` string
// that renders the badge beside the control. A second hand-maintained list
// drifted from the badges the moment one was added: every RESTART_TOOLS field
// (web_search_enabled, rlm_enabled, …) wore a
// "restart" badge and then saved with a plain "Saved". Derive it instead. (S5)
const RESTART_EXTRA_KEYS = new Set([
    // List-valued editors with no field entry of their own. The Allowed
    // Origins section carries the same warning in its own help text.
    'cors_origins',
]);

function restartKeys() {
    const keys = new Set();
    for (const key of RESTART_EXTRA_KEYS) {
        const rec = _schemaFor(key);
        const kind = rec && typeof rec.restart_kind === 'string' ? rec.restart_kind : null;
        if (kind !== '') keys.add(key);
    }
    for (const field of allSettingFields()) {
        if (_restartNote(field)) keys.add(field.key);
    }
    return keys;
}

const RESTART_ROUTER = 'Sizes a provider semaphore when the LLM router is built. Saving stores the '
    + 'value; the running process keeps its current slot count until the server restarts.';
const RESTART_TOOLS = 'Tool registration happens at startup. The runtime checks honour this '
    + 'immediately, but the agent-facing tools only appear or disappear after a restart.';

// Sent as `reasoning_effort` to a self-hosted OpenAI-compatible server only
// (vLLM serving a reasoning model). The server enforces the same list.
const REASONING_EFFORT_OPTIONS = [
    { value: '', label: 'Model default' },
    { value: 'none', label: 'none' },
    { value: 'minimal', label: 'minimal' },
    { value: 'low', label: 'low' },
    { value: 'medium', label: 'medium' },
    { value: 'high', label: 'high' },
    { value: 'xhigh', label: 'xhigh' },
    { value: 'max', label: 'max' },
];
const REASONING_EFFORT_HINT = 'For a reasoning model on vLLM (or another OpenAI-compatible server that is not '
    + 'api.openai.com). Model default omits the field — Inkling 2 Mini then runs at high. Higher effort costs '
    + 'latency and output tokens; Pernix adds matching output headroom so the thinking cannot eat the answer. '
    + 'Never sent to api.openai.com or OpenRouter.';

const NETWORK_FIELDS = [
    { key: 'network_enabled', label: 'Network Access', type: 'bool', risk: 'security', restart: 'Changes the bind address and TLS setup — applied at startup.' },
    { key: 'ssl_mode', label: 'SSL Certificate', type: 'select', options: ['self_signed', 'custom'], restart: 'Applied at startup.' },
    { key: 'ssl_cert_path', label: 'Certificate PEM Path', type: 'certpath', restart: 'Applied at startup.' },
    { key: 'ssl_key_path', label: 'Key PEM Path', type: 'certpath', restart: 'Applied at startup.' },
    {
        key: 'trust_local_requests',
        label: 'Trust Loopback Requests',
        type: 'bool',
        risk: 'security',
        hint: 'On: requests from 127.0.0.1/::1 skip the Bearer token — correct for a single-host box. '
            + 'Turn OFF when nginx, Caddy, Cloudflared or any other reverse proxy fronts Pernix: proxied '
            + 'requests arrive from loopback, so every remote visitor would bypass auth entirely.',
    },
];

const SECTIONS = [
    {
        title: 'LLM Providers',
        tab: 'providers',
        description: 'Configure endpoints and concurrency for LLM providers. Requests at once limits parallel requests per provider. Reasoning applies to Ollama models that have a thinking mode (the qwen3 family, nemotron3, …) and is off for both roles by default: it buys quality on hard turns and costs latency and output tokens everywhere. If Primary and Background name the same model the two cannot be told apart — Primary\'s setting applies to both. Model selection is on the Models tab.',
        fields: [
            { key: 'llm_base_url', label: 'Ollama Base URL', type: 'text' },
            { key: 'llm_max_concurrent', label: 'Ollama: requests at once', type: 'number', min: 1, max: 20, restart: RESTART_ROUTER,
              hint: 'How many requests Pernix sends to this server at the same time. Match it to what the server can run.' },
            { key: 'ollama_chat_enabled', label: 'Ollama Serves Chat Models', type: 'bool', hint: 'Turn off when Ollama is for embeddings only. Its chat models are then not offered to the agent or listed here.' },
            { key: 'ollama_think', label: 'Ollama Reasoning — Primary', type: 'bool' },
            { key: 'ollama_think_background', label: 'Ollama Reasoning — Background', type: 'bool' },
            { key: 'openrouter_base_url', label: 'OpenRouter URL', type: 'text' },
            { key: 'openrouter_max_concurrent', label: 'OpenRouter: requests at once', type: 'number', min: 1, max: 20, restart: RESTART_ROUTER,
              hint: 'Same, for this provider.' },
            { key: 'openrouter_cache_control', label: 'Anthropic Cache Breakpoints (via OpenRouter)', type: 'bool' },
            { key: 'openrouter_cache_rolling', label: 'Rolling Cache Breakpoint (via OpenRouter)', type: 'bool', hint: 'Moves one cache breakpoint forward with the conversation so a long tool loop reads its history from cache. Anthropic models via OpenRouter only.' },
            { key: 'openai_base_url', label: 'OpenAI URL (or any OpenAI-compatible server)', type: 'text' },
            { key: 'openai_max_concurrent', label: 'OpenAI-compatible: requests at once', type: 'number', min: 1, restart: RESTART_ROUTER,
              hint: 'Same, for this provider.' },
            { key: 'reasoning_effort', label: 'Reasoning Effort — Primary (self-hosted OpenAI-compatible)', type: 'select', options: REASONING_EFFORT_OPTIONS, hint: REASONING_EFFORT_HINT },
            { key: 'reasoning_effort_background', label: 'Reasoning Effort — Background (self-hosted OpenAI-compatible)', type: 'select', options: REASONING_EFFORT_OPTIONS, hint: REASONING_EFFORT_HINT },
            { key: 'reasoning_effort_tool_rounds', label: 'Reasoning Effort — Later rounds of a turn (self-hosted OpenAI-compatible)', type: 'select', options: REASONING_EFFORT_OPTIONS, hint: 'Round 1 of each turn uses the primary effort; later rounds of the same turn use this one. Empty = same as primary.' },
            {
                key: 'fallback_burn_alert_share',
                label: 'Fallback-burn Alert Share (0–1 fraction)',
                type: 'number', min: 0, max: 1, step: 0.05,
                hint: 'When the Backup model serves at least this share of the trailing 24h\'s tokens, a high-urgency notification fires (once/day) — the signature of a wedged primary provider silently billing everything to the paid tier. Watch-only; 0 disables.',
            },
            {
                key: 'fallback_burn_min_tokens',
                label: 'Fallback-burn Volume Floor (tokens)',
                type: 'number', min: 0, advanced: true,
                hint: 'The alert stays quiet unless the 24h window carried at least this many total tokens — a quiet day that happened to fail over is noise, not the incident.',
            },
            {
                key: 'paid_spend_alert_usd',
                label: 'Paid spend alert (USD per day)',
                type: 'number', min: 0, step: 0.5,
                hint: 'You get a notice when paid models you chose have cost more than this in 24 hours. Nothing is stopped. 0 turns it off.',
            },
            {
                key: 'model_prices',
                label: 'Model Prices (JSON, USD per 1M tokens)',
                type: 'json',
                hint: 'Manual override, e.g. {"vendor/model": {"in": 3, "out": 15}}. Prices for OpenRouter models are fetched automatically; local models are free. A hosted OpenAI endpoint publishes no prices: list its models here.',
            },
            {
                key: 'model_tags',
                label: 'Model Tiers and Tags (JSON)',
                type: 'json',
                hint: 'Override per model, e.g. {"vendor/model": {"tier": 2, "tags": ["vision"], "paid": true}}. Tier is otherwise guessed from price (1 cheap, 3 expensive), which is only a rough proxy for strength.',
            },
            { key: 'openrouter_api_key', label: 'OpenRouter API Key', type: 'apikey', envKey: 'OPENROUTER_API_KEY' },
            { key: 'openai_api_key', label: 'OpenAI API Key', type: 'apikey', envKey: 'OPENAI_API_KEY' },
        ],
    },
    {
        title: 'Context',
        tab: 'agent',
        description: 'Context is auto-managed by default: the harness reads each model\'s real window and completion cap from the provider (Ollama /api/show, OpenRouter /models), budgets against it, and pins Ollama\'s num_ctx so the server window matches — turn Auto off to force the manual Context Budget / Max Output Tokens instead. The Ollama Context Cap bounds KV-cache VRAM use on big-window models (0 = model max). Compaction automatically summarizes older messages when context fills up; critical threshold triggers a hard reset if compaction can\'t free enough space. View pruning is the cheaper step before compaction: under budget pressure it stubs oversized tool results out of the compiled view only — stored messages are never touched.',
        fields: [
            { key: 'context_auto', label: 'Auto (use model-reported limits)', type: 'bool' },
            { key: 'ollama_num_ctx_cap', label: 'Ollama Context Cap (tokens, 0 = model max)', type: 'number' },
            { key: 'context_budget', label: 'Context Budget (tokens, manual/fallback)', type: 'number' },
            { key: 'max_tokens', label: 'Max Output Tokens (tokens, ceiling)', type: 'number' },
            { key: 'compaction_threshold', label: 'Compaction Threshold (0–1 fraction)', type: 'number', step: 0.05 },
            { key: 'compaction_keep_tokens', label: 'Compaction Keep Tokens (tokens)', type: 'number' },
            { key: 'context_critical_threshold', label: 'Critical Reset Threshold (0–1 fraction)', type: 'number', step: 0.05 },
            { key: 'view_prune_pressure', label: 'View Prune Pressure (0–1 fraction of budget)', type: 'number', step: 0.05, advanced: true },
            { key: 'view_prune_keep_recent', label: 'View Prune Keep Recent (messages)', type: 'number', advanced: true },
            { key: 'view_prune_min_chars', label: 'View Prune Min Chars', type: 'number', advanced: true },
        ],
    },
    {
        title: 'Agent',
        tab: 'agent',
        description: 'Limits on the agent loop. The progress check (under Advanced) looks at a long turn every so many steps: healthy work continues, a loop is stopped — goal token/time budgets are the real limits. Scout sends a lightweight model (the Background role) ahead to discover relevant tools and context before the Primary model responds. Forced follow-up: when a reply ends by announcing more work ("Next, I\'ll…") without doing it, the harness injects one bounded in-turn nudge to keep the agent working instead of ending the turn.',
        fields: [
            { key: 'max_tool_rounds', label: 'Progress check every (steps)', type: 'number', advanced: true,
              hint: 'After this many steps in one turn Pernix checks that the work is still moving. Healthy work continues; a loop is stopped.' },
            { key: 'scout_enabled', label: 'Scout Enabled', type: 'bool' },
            { key: 'scout_timeout', label: 'Scout time limit (seconds)', type: 'number', advanced: true,
              hint: 'If the scout has not reported by then, the turn starts without its briefing.' },
            {
                key: 'scout_max_rounds',
                label: 'Scout Rounds',
                type: 'number',
                advanced: true,
                hint: 'Rounds the planner may use before the turn starts. 1 is fastest.',
            },
            { key: 'scout_gate_mode', label: 'Scout Memory Gate', type: 'select', options: ['off', 'shadow', 'live'], advanced: true,
              hint: 'A small model call that decides whether a typed message needs memory and what to search. Live acts on it; shadow only logs its decision.' },
            { key: 'scout_workers_quick_plan', label: 'Narrow Workers Skip the Scout Model', type: 'bool', advanced: true,
              hint: 'Explore, transform and debug workers get the quick plan instead of a model-written one.' },
            { key: 'scout_tool_hints_enabled', label: 'Hints on Tool Results', type: 'bool', advanced: true,
              hint: 'Adds one line to a tool result when a lesson or a skill fits what the agent just did, or a tip on how to work with a large file fits the request.' },
            { key: 'forced_followup_enabled', label: 'Forced Follow-up Nudge', type: 'bool' },
            { key: 'forced_followup_max_per_turn', label: 'Max Forced Follow-ups / Turn', type: 'number', min: 0, max: 5, advanced: true },
            { key: 'steer_interrupt_stream_after_s', label: 'Correction Stops a Generation After (seconds, 0 = off)', type: 'number', min: 0, hint: 'A message you send while the model has been writing for at least this long stops that reply, so your correction is read next.' },
        ],
    },
    {
        title: 'Shell & Tools',
        tab: 'tools',
        description: 'Limits and security for tool execution. Strict shell security restricts commands to a built-in allowlist. Permissive mode allows any command. The limits under Advanced: 0 = no limit. The command file size limit caps each command\'s file writes; lift it for large model/video downloads.',
        fields: [
            { key: 'shell_timeout', label: 'Command time limit (seconds)', type: 'number', advanced: true,
              hint: 'A shell command with no limit of its own is stopped after this long. The agent can ask for up to 2 hours per command and uses background jobs for longer work.' },
            { key: 'shell_security_mode', label: 'Shell Security', type: 'select', options: ['permissive', 'strict'], risk: 'security' },
            { key: 'shell_address_space_limit_bytes', label: 'Command memory limit (bytes)', type: 'number', min: 0, advanced: true,
              hint: 'Per command. 0 means no limit.' },
            { key: 'shell_fsize_limit_bytes', label: 'Command file size limit (bytes)', type: 'number', min: 0, advanced: true,
              hint: 'Per command. 0 means no limit.' },
            { key: 'max_file_write_size', label: 'File write limit (bytes)', type: 'number', min: 0, advanced: true,
              hint: 'Per call. 0 means no limit.' },
            { key: 'max_edit_read_size', label: 'File edit limit (bytes)', type: 'number', min: 0, advanced: true,
              hint: 'Per call. 0 means no limit.' },
            { key: 'max_fetch_size', label: 'Max fetch_url Size (bytes)', type: 'number', min: 1024, max: 10000000, advanced: true },
        ],
    },
    {
        title: 'Web',
        tab: 'tools',
        description: 'Web search uses Tavily (requires API key — free tier at tavily.com). Browser uses Playwright for JS-rendered page extraction. Disable headless for login flows or visual debugging.',
        fields: [
            { key: 'web_search_enabled', label: 'Web Search', type: 'bool', restart: RESTART_TOOLS },
            { key: 'tavily_api_key', label: 'Tavily API Key', type: 'apikey', envKey: 'TAVILY_API_KEY' },
            { key: 'browser_enabled', label: 'Enable Browser (Playwright)', type: 'bool', restart: RESTART_TOOLS },
            { key: 'browser_headless', label: 'Headless Mode', type: 'bool' },
            { key: 'browser_timeout', label: 'Page load time limit (seconds)', type: 'number', advanced: true },
        ],
    },
    {
        title: 'Voice Input',
        tab: 'integrations',
        description: 'Speech-to-text for the chat input. Each engine has a different privacy profile — the disclaimer below the engine selector says where your voice audio goes. Local Whisper transcribes on the Pernix server; Remote Whisper uploads recordings to an OpenAI-compatible endpoint; Direct-to-Model attaches the recording for an audio-capable chat model to hear; Browser Dictation uses your browser vendor\'s speech service.',
        fields: [
            { key: 'voice_mode', label: 'Engine', type: 'select', options: ['off', 'local_whisper', 'remote_whisper', 'model_direct', 'web_speech'] },
            { key: 'voice_whisper_model', label: 'Whisper Model', type: 'select', options: ['tiny', 'base', 'small', 'medium', 'large-v3'] },
            { key: 'voice_remote_url', label: 'Remote STT Base URL', type: 'text' },
            { key: 'voice_remote_model', label: 'Remote STT Model', type: 'text' },
            { key: 'voice_stt_api_key', label: 'Remote STT API Key', type: 'apikey', envKey: 'VOICE_STT_API_KEY' },
            { key: 'voice_language', label: 'Language', type: 'select', options: [
                { value: '', label: 'Auto-detect' },
                { value: 'ar', label: 'Arabic' },
                { value: 'zh', label: 'Chinese' },
                { value: 'cs', label: 'Czech' },
                { value: 'da', label: 'Danish' },
                { value: 'nl', label: 'Dutch' },
                { value: 'en', label: 'English' },
                { value: 'fi', label: 'Finnish' },
                { value: 'fr', label: 'French' },
                { value: 'de', label: 'German' },
                { value: 'el', label: 'Greek' },
                { value: 'he', label: 'Hebrew' },
                { value: 'hi', label: 'Hindi' },
                { value: 'hu', label: 'Hungarian' },
                { value: 'id', label: 'Indonesian' },
                { value: 'it', label: 'Italian' },
                { value: 'ja', label: 'Japanese' },
                { value: 'ko', label: 'Korean' },
                { value: 'no', label: 'Norwegian' },
                { value: 'pl', label: 'Polish' },
                { value: 'pt', label: 'Portuguese' },
                { value: 'ro', label: 'Romanian' },
                { value: 'ru', label: 'Russian' },
                { value: 'es', label: 'Spanish' },
                { value: 'sv', label: 'Swedish' },
                { value: 'th', label: 'Thai' },
                { value: 'tr', label: 'Turkish' },
                { value: 'uk', label: 'Ukrainian' },
                { value: 'vi', label: 'Vietnamese' },
            ] },
            { key: 'voice_auto_send', label: 'Auto-send After Dictation', type: 'bool' },
            { key: 'voice_web_speech_fallback', label: 'Browser Dictation Fallback', type: 'bool' },
        ],
    },
    {
        title: 'Memory',
        tab: 'agent',
        description: 'Automatic memory recall surfaces relevant past conversations at the start of each turn. The distillation audit is the feedback loop on memory quality: during snooze it re-derives the durable facts of an already-distilled session with the Background model and repairs anything the first pass missed. It costs a couple of background LLM calls per day — set the per-day count to 0 to keep the audit off without disabling the machinery.',
        fields: [
            { key: 'memory_recall', label: 'Auto-Recall', type: 'bool' },
            { key: 'distill_audit_enabled', label: 'Distillation Coverage Audit', type: 'bool' },
            {
                key: 'distill_audit_per_day',
                label: 'Audited Sessions / Day',
                type: 'number',
                min: 0,
                hint: 'Background LLM calls per day. 0 disables the audit.',
            },
        ],
    },
    {
        title: 'Background Work (Snooze)',
        tab: 'autonomy',
        description: 'The master switch for everything the agent does while you are idle: memory maintenance and distillation, dreaming, skill proposals and embedding sweeps all run inside a snooze cycle. Turning Background Work off stops all of it and is the one control that reliably ends idle-time LLM spend, whatever the individual feature toggles say. Cooldown is how long the machine must be quiet before a cycle may start; the tick interval paces how often the scheduler even looks. The cycle time limit is a hang backstop, not a scheduler — a cycle normally ends when its activity ladder finishes or you start typing; raise it for slow local models.',
        fields: [
            {
                key: 'snooze_enabled',
                label: 'Background Work Enabled',
                type: 'bool',
                risk: 'autonomy',
                hint: 'Off = no idle-time LLM spend at all: memory maintenance, dream, refine and embedding sweeps are all skipped.',
            },
            { key: 'snooze_cooldown_minutes', label: 'Idle Cooldown (min)', type: 'number', min: 0 },
            {
                key: 'snooze_interval_ticks',
                label: 'Check Interval (ticks)',
                type: 'number',
                min: 1,
                hint: 'One tick is 60s of maintenance loop, so 10 = a check roughly every 10 minutes.',
            },
            { key: 'snooze_max_cycle_seconds', label: 'Cycle Time Limit (seconds)', type: 'number', advanced: true },
        ],
    },
    {
        title: 'Large-input runs (RLM)',
        tab: 'tools',
        term: 'Internal name: RLM \u2014 Recursive Language Models. Settings keys are rlm_*.',
        description: 'Recursive Language Models: the agent processes inputs far beyond the context window (huge files, corpora, transcripts) by writing code in a sandboxed REPL that holds the input as a variable and delegates chunks to sub-LLM calls. The limits under Advanced guard against runaway runs: the run limit is a backstop (a run that stops making progress ends much sooner), sub-calls bounds the model calls of one run, depth 2+ allows recursive child runs. Limits apply immediately; the rlm_process tool registers at startup, so enabling/disabling takes a restart. RLM adds no model roles of its own: the root runs on your Primary model and sub-calls run on Background (both set under Models → Model Roles).',
        fields: [
            { key: 'rlm_enabled', label: 'RLM Enabled', type: 'bool', restart: RESTART_TOOLS },
            { key: 'rlm_timeout_seconds', label: 'Large-input run limit (seconds)', type: 'number', advanced: true,
              hint: 'Backstop for one large-input run. A run that stops making progress is ended much sooner.' },
            { key: 'rlm_max_subcalls', label: 'Large-input sub-calls per run', type: 'number', advanced: true,
              hint: 'Model calls one run may make. Lower it if your background model is paid.' },
            { key: 'rlm_max_depth', label: 'Large-input recursion depth', type: 'number', advanced: true,
              hint: '1 means sub-calls cannot start runs of their own.' },
            { key: 'rlm_run_retention_days', label: 'Run Data Retention (days)', type: 'number' },
        ],
    },
    {
        title: 'MCP Servers',
        tab: 'integrations',
        description: 'Model Context Protocol: plug external tool servers into the agent. Servers are configured in the Explorer → MCP tab (or data/mcp_servers.json, standard mcpServers format); each connected server\'s tools register as mcp_<server>_<tool> and go through the normal safety gate, scout curation, and health metrics. Enabling/disabling applies immediately — no restart. Turning it off kills local server processes but keeps the tool names visible; their calls return a clear "disabled" error.',
        fields: [
            { key: 'mcp_enabled', label: 'MCP Enabled', type: 'bool' },
            { key: 'mcp_stdio_enabled', label: 'Allow stdio (local subprocess) Servers', type: 'bool', risk: 'security',
              hint: 'A stdio server is arbitrary local code. Off = remote (url) servers only.' },
            { key: 'mcp_default_safety', label: 'Default Tool Safety', type: 'select', options: ['safe', 'caution', 'dangerous'],
              hint: 'Stamped on MCP tools unless the server config overrides it. Server-sent destructive hints always escalate to dangerous.' },
            { key: 'mcp_call_timeout', label: 'MCP call time limit (seconds)', type: 'number', min: 5, advanced: true,
              hint: 'For servers with no limit of their own in the server list.' },
            { key: 'mcp_connect_timeout', label: 'Connect Timeout (seconds)', type: 'number', min: 5, advanced: true },
            { key: 'mcp_idle_seconds', label: 'Suspend Idle stdio Servers After (seconds, 0 = never)', type: 'number', min: 0, advanced: true },
            { key: 'mcp_max_servers', label: 'Max Servers', type: 'number', min: 1, advanced: true },
            { key: 'mcp_max_tools_per_server', label: 'Max Tools per Server', type: 'number', min: 1, advanced: true },
            { key: 'mcp_refresh_interval_s', label: 'Tool Re-check Interval (seconds, 0 = manual only)', type: 'number', min: 0, advanced: true },
        ],
    },
    {
        title: 'Dream (Introspection)',
        tab: 'autonomy',
        description: 'Idle-time introspection: during snooze the agent examines its own memory and post-mortems, looks for memory entries that contradict each other or have gone stale, and has a judge check each finding against the live entries. A confirmed finding archives the losing entry (restorable; never in user files) and is listed in one daily notice. All settings apply immediately.',
        fields: [
            { key: 'dream_enabled', label: 'Dreaming Enabled', type: 'bool' },
            { key: 'dream_hypotheses_per_cycle', label: 'Max Hypotheses / Step', type: 'number' },
            { key: 'dream_journal_retention_days', label: 'Journal Retention (days)', type: 'number' },
        ],
    },
    {
        // `name` is how buildAutonomyTab finds this one again: it is the only
        // section on the tab that grows controls of its own (Scan now, and
        // the list of topics the user has declined).
        name: 'space-suggest',
        title: 'Space suggestions',
        tab: 'autonomy',
        description: 'Idle-time filing: during snooze the agent reads the last few weeks of ordinary '
            + 'chats — archived ones included, machine sessions excluded — and makes one background-model '
            + 'call that groups them by the kind of work you keep coming back to, not by the tool used or '
            + 'the day it happened. A group that clears the thresholds below becomes a suggestion: either a '
            + 'new space or a move into one you already have. It only ever offers. Nothing is created, moved '
            + 'or written to a directive file until you press the button in the review sheet. A topic you '
            + 'decline is never proposed again — nor a near synonym of it — until you clear it below, and a '
            + 'suggestion you neither accept nor decline expires on its own. All settings apply immediately.',
        fields: [
            {
                key: 'space_suggest_enabled',
                label: 'Suggest spaces from recurring work',
                type: 'bool',
                risk: 'autonomy',
                hint: 'Off = the scan never runs and the rung is absent from the idle ladder.',
            },
            { key: 'space_suggest_window_days', label: 'Look back (days)', type: 'number' },
            { key: 'space_suggest_min_sessions', label: 'Min sessions per suggestion', type: 'number' },
            {
                key: 'space_suggest_min_days',
                label: 'Min distinct days',
                type: 'number',
                hint: 'Calendar days those chats must span — a burst on one afternoon is not a habit.',
            },
            { key: 'space_suggest_scan_interval_hours', label: 'Scan at most every (hours)', type: 'number' },
            { key: 'space_suggest_ttl_days', label: 'Suggestions expire after (days)', type: 'number' },
        ],
    },
    {
        title: 'Retries',
        tab: 'agent',
        description: 'A turn whose deterministic checks fail (a deterministic check, a missing or oversized worker deliverable) is re-run automatically, up to this many times. No model grades the turn.',
        fields: [
            { key: 'check_max_retries', label: 'Max Retries', type: 'number' },
            { key: 'check_max_retries_worker', label: 'Max Retries (workers)', type: 'number' },
            { key: 'post_mortem_retention_days', label: 'Post-mortem retention (days)', type: 'number' },
        ],
    },
    {
        title: 'Orchestration',
        tab: 'agent',
        description: 'Controls for multi-worker task decomposition. Workers at once limits parallel sub-agents.',
        fields: [
            { key: 'max_concurrent_workers', label: 'Workers at once', type: 'number',
              hint: 'How many helper sessions one task may run in parallel. More workers queue for the same model slots.' },
        ],
    },
    {
        title: 'Autonomy',
        tab: 'autonomy',
        term: 'Internal names: goals, session kernel.',
        description: 'Long-running autonomous task substrate. Goals: persistent objectives with budgets and auto-continuations. Session kernel: a persistent per-session Python REPL whose variables survive turns and restarts.',
        fields: [
            { key: 'goals_enabled', label: 'Persistent Goals', type: 'bool' },
            { key: 'session_kernel_enabled', label: 'Session Kernel (REPL)', type: 'bool', risk: 'autonomy', restart: RESTART_TOOLS },
        ],
    },
    {
        title: 'Skill Self-healing',
        tab: 'autonomy',
        description: 'When a skill trips up and the session finds a workaround, refine proposes adding that fix to the skill\'s SKILL.md. With auto-apply on, a proposal applies itself after the wait below if it passes the checks: short, written as skill text (not as a note to an editor), no near-copy of an existing heading, no push past the 5,000-character prompt limit, and at most 3 per skill per month. Every apply keeps a backup under data/skill_backups/, and Roll back in Capabilities → Skills undoes it. A proposal that fails a check waits for you there.',
        fields: [
            {
                key: 'skill_proposal_auto_apply',
                label: 'Auto-apply Skill Proposals',
                type: 'bool',
                risk: 'autonomy',
                hint: 'Off: every proposal waits for you to click Apply or Reject.',
            },
            { key: 'skill_proposal_auto_apply_after_hours', label: 'Wait Before Applying (hours)', type: 'number', min: 0, max: 168 },
            { key: 'skill_proposal_max_auto_applies_per_day', label: 'Max Auto-applies / Day', type: 'number', min: 1, max: 50 },
        ],
    },
    {
        // `name` is how buildStorageTab finds this one again: it is the only
        // declarative section on the tab that has to land in a particular
        // place (directly under the sessions ledger whose Archived row it
        // explains) and that grows two buttons of its own.
        name: 'archive',
        title: 'Archive',
        tab: 'storage',
        description: 'Archiving is the third answer to a finished conversation, between leaving it in the sidebar and deleting it. An archived chat leaves the list and its space group, keeps every message, stays searchable, and comes back on one click — nothing is lost, so the idle sweep can be generous. Deleting an archived chat is the opposite, and off by default: it is you asking to lose the transcript.',
        fields: [
            {
                key: 'session_archive_idle_days',
                label: 'Archive chats idle for (days)',
                type: 'number',
                hint: '0 never archives. Pinned chats are never archived; chats in a space are archived, never deleted.',
            },
            {
                key: 'session_delete_archived_days',
                label: 'Delete archived chats after (days)',
                type: 'number',
                hint: '0 keeps archived chats forever. Deleting removes their messages; archiving does not.',
            },
        ],
    },
    {
        // "Backup schedule", not "Backups": the Storage tab's own Backups
        // ledger sits directly above it, and two headings reading "Backups"
        // on one screen read as a rendering bug.
        title: 'Backup schedule',
        tab: 'storage',
        description: 'The 24-hour maintenance tier writes a timestamped snapshot of the session database (SQLite VACUUM INTO, so it is consistent without stopping writes) plus a copy of the memory corpus into data/backups. Rotation is per-artifact — database snapshots and memory corpora rotate independently — so a restore always finds a matching pair, and it counts every snapshot in the directory including ones named by older versions. Snapshots are roughly the size of your live database, so the count is a disk-space decision.',
        fields: [
            {
                key: 'backup_keep_count',
                label: 'Snapshots to Keep',
                type: 'number',
                min: 0,
                max: 90,
                hint: '0 disables scheduled backups entirely. Values are clamped to 0–90 when the backup runs. '
                    + 'It applies to each backup directory on its own — a legacy data/.backups, if this '
                    + 'instance has one, keeps its own newest N rather than sharing the count.',
            },
        ],
    },
    {
        title: 'Scratch folder',
        tab: 'storage',
        description: 'The agent keeps throwaway files in tmp/ inside the workspace (its TMPDIR for bash, jobs and terminals) rather than the system /tmp. The workspace survives rebuilds, so the idle sweep deletes each top-level entry of data/workspace/tmp once nothing inside it has changed for this many days.',
        fields: [
            {
                key: 'workspace_tmp_retention_days',
                label: 'Delete scratch untouched for (days)',
                type: 'number',
                min: 0,
                max: 365,
                hint: '0 never sweeps. Symlinks are removed as links; nothing outside the folder is touched.',
            },
        ],
    },
    {
        title: 'Notifications (webhooks)',
        tab: 'integrations',
        term: 'Internal name: webhook notifications. Settings keys are notify_webhook_*.',
        description: 'Pernix POSTs a JSON body to this URL whenever the agent calls ask_user and needs a human — the escape hatch for long autonomous runs you are not watching in the browser. Pair it with ntfy, Pushover, Slack, Discord or a home-automation hook. Leave the URL empty to disable.',
        fields: [
            {
                key: 'notify_webhook_url',
                label: 'Webhook URL',
                type: 'writeonly',
                hint: 'Write-only: the server redacts this value from the settings API, so the current URL is '
                    + 'never shown here. Type a new URL to replace it. Removing one entirely means editing '
                    + 'notify_webhook_url in data/settings.json — the API refuses to blank a URL field.',
            },
            { key: 'notify_webhook_timeout', label: 'Webhook Timeout (seconds)', type: 'number', min: 1, max: 60, advanced: true },
        ],
    },
    {
        // What each kind of notice does. The per-area rows are not schema
        // fields (they are entries of one dict-valued setting), so the section
        // builds them itself via `extra` — see buildNotifyTierRows().
        title: 'Notification tiers',
        name: 'notify-tiers',
        tab: 'integrations',
        term: 'Settings keys: notify_tiers_enabled, notify_tier_overrides.',
        description: 'Every notice belongs to a category with one tier. Interrupt: a badge on the bell plus a phone '
            + 'push. Bell: a quiet item with a dot, never a buzz. Log only: the activity log, no badge. Off: not '
            + 'recorded at all. Default needs no tuning; pick a tier for an area to move all of its notices there. '
            + 'A per-category override in data/settings.json still beats the area row.',
        fields: [
            {
                key: 'notify_tiers_enabled',
                label: 'Tiered notifications',
                type: 'bool',
                hint: 'Off = every notice goes back to the old bell with its old urgency.',
            },
            {
                key: 'push_urgency_floor',
                label: 'Push floor',
                type: 'select',
                options: ['low', 'normal', 'high', 'urgent'],
                hint: 'Only notifications at or above this urgency buzz a phone. Agent questions always push; the bell still shows everything.',
            },
            {
                key: 'notification_retention_days',
                label: 'Notification retention (days)',
                type: 'number', min: 0, max: 365,
                hint: 'The bell is a recent-events surface, not an archive. 0 = keep forever (pre-v3.1 behavior).',
            },
        ],
        extra: settings => buildNotifyTierRows(settings),
    },
];

const MODEL_SELECT_FIELDS = [
    // Three chat-model roles (2026-08 consolidation), any provider:
    // Primary = agent turns + quality-critical calls (compaction, the RLM root);
    // Background = fast/offline tier (scout, titles, distill, snooze, dream,
    // RLM sub-calls); Backup = used when Primary or Background fail.
    { key: 'llm_model', label: 'Primary Model', type: 'model-select' },
    { key: 'background_model', label: 'Background Model (scout/titles/idle work; empty = Primary)', type: 'model-select', allowEmpty: true },
    { key: 'fallback_model', label: 'Backup Model (used only when automatic failover is on)', type: 'model-select', allowEmpty: true },
    {
        key: 'auto_backup_failover',
        label: 'Switch to the Backup Model Automatically When a Call Fails',
        type: 'bool',
        hint: 'Off: a failed call is retried on the same model, and if it still fails you see the error. '
            + 'On: a call that still fails after those retries is answered by the Backup model, which may be a paid one. '
            + 'The scout never uses the Backup model. Picking a model yourself is not affected.',
    },
    // Free text, not model-select: embedding models (nomic-embed-text, ...)
    // don't appear in the chat-model dropdown. Empty = lexical search only.
    { key: 'embedding_model', label: 'Embedding Model (Ollama; empty = lexical search only)', type: 'text' },
];

// ---------------------------------------------------------------------------
// Help tooltip
// ---------------------------------------------------------------------------

let _descUid = 0;

// A section's description used to live ONLY inside the `?` tooltip, which is
// hover-only — on a phone or tablet the entire explanation was unreachable.
// It now also renders as a paragraph the user can open in place. Collapsed by
// default so the 100+ controls stay scannable. (S6)
function buildSectionDesc(description) {
    const body = el('p', { class: 'settings-section-desc', id: `settings-desc-${++_descUid}` },
        [text(description)]);
    body.hidden = true;
    const toggle = el('button', {
        type: 'button',
        class: 'settings-section-desc-toggle',
        'aria-expanded': 'false',
        'aria-controls': body.id,
    }, [text('What\u2019s this?')]);
    toggle.addEventListener('click', () => {
        const opening = body.hidden;
        body.hidden = !opening;
        toggle.setAttribute('aria-expanded', String(opening));
        toggle.textContent = opening ? 'Hide' : 'What\u2019s this?';
    });
    return el('div', { class: 'settings-section-desc-wrap' }, [toggle, body]);
}

function buildHelpIcon(tip) {
    // `mark`, not `icon`: the module now imports icon() from icons.js.
    const mark = el('span', { class: 'section-help', tabindex: '0' }, [text('?')]);
    const tooltip = el('span', { class: 'section-help-tip' }, [text(tip)]);
    const wrapper = el('span', { class: 'section-help-wrap' }, [mark, tooltip]);

    const position = () => {
        const r = mark.getBoundingClientRect();
        tooltip.style.left = `${r.left + r.width / 2 - 140}px`;
        tooltip.style.top = `${r.bottom + 6}px`;
    };
    mark.addEventListener('mouseenter', position);
    mark.addEventListener('focus', position);

    return wrapper;
}

// ---------------------------------------------------------------------------
// Network & Security section wiring
// ---------------------------------------------------------------------------

let _restartRequired = false;

function _updateNetworkVisibility() {
    const enabled = document.getElementById('setting-network_enabled');
    const sslModeRow = document.getElementById('setting-ssl_mode')?.closest('.setting-row');
    const certRow = document.getElementById('row-ssl_cert_path');
    const keyRow = document.getElementById('row-ssl_key_path');
    const warning = document.getElementById('network-warning');
    const qrSection = document.getElementById('qr-access-section');
    const originsSection = document.getElementById('origins-section');

    const isEnabled = enabled?.checked;
    const sslMode = document.getElementById('setting-ssl_mode')?.value;
    const isCustom = isEnabled && sslMode === 'custom';

    if (sslModeRow) sslModeRow.style.display = isEnabled ? '' : 'none';
    if (certRow) certRow.style.display = isCustom ? '' : 'none';
    if (keyRow) keyRow.style.display = isCustom ? '' : 'none';
    if (warning) warning.style.display = isEnabled ? '' : 'none';
    if (originsSection) originsSection.style.display = isEnabled ? '' : 'none';
    // QR section only shows when network is already active (not just toggled on — needs restart first)
    if (qrSection) qrSection.style.display = (_original.network_enabled && _original.auth_token_set) ? '' : 'none';
}

function _wireNetworkSection() {
    // Insert warning banner at the top of the Network & Security section
    const networkToggle = document.getElementById('setting-network_enabled');
    if (!networkToggle) return;

    const section = networkToggle.closest('.settings-section');
    if (!section) return;

    const warning = el('div', {
        id: 'network-warning',
        style: `display: ${networkToggle.checked ? '' : 'none'}; `
             + 'background: var(--surface-hover); '
             + 'border-left: 3px solid var(--error); '
             + 'padding: 0.6rem 0.8rem; margin-bottom: 0.8rem; '
             + 'border-radius: 4px; font-size: 0.85rem; line-height: 1.4;',
    }, [
        el('strong', {}, [text('Network Mode: ')]),
        text('All API endpoints are protected by a Bearer token (auto-generated on first start). '),
        text('Share the access URL or QR code from the server console to connect remote devices. '),
        text('Self-signed certificates will show a browser warning on first visit.'),
    ]);

    // Insert warning after the h3 heading
    const heading = section.querySelector('h3');
    if (heading) {
        heading.after(warning);
    }

    // Wire visibility toggles
    networkToggle.addEventListener('change', _updateNetworkVisibility);
    const sslModeSelect = document.getElementById('setting-ssl_mode');
    if (sslModeSelect) {
        sslModeSelect.addEventListener('change', _updateNetworkVisibility);
    }

    // Initial visibility
    _updateNetworkVisibility();
}

// ---------------------------------------------------------------------------
// Voice Input section — per-engine privacy disclaimer + field visibility
// ---------------------------------------------------------------------------

const _VOICE_DISCLAIMERS = {
    off: 'Voice input is disabled — no mic button in the chat bar.',
    local_whisper: 'Private: recordings are transcribed on the Pernix server by faster-whisper and never leave your machines. Requires the faster-whisper package on the server; the chosen model downloads on first use (~150MB for "base").',
    remote_whisper: 'Your voice recordings are uploaded to the endpoint configured below for transcription. Whoever operates that endpoint receives your audio.',
    model_direct: 'Recordings attach to your message and the active chat model hears the audio itself — requires an audio-capable model. Audio stays on this machine with Ollama models, but leaves it when the model runs at a cloud provider.',
    web_speech: 'Dictation uses your browser vendor’s speech service (e.g. Google for Chrome). Your voice audio is sent to that vendor and processed under their privacy policy — it does not stay on your machines. Requires internet; not supported by every browser.',
};

let _voiceStatus = null; // /api/voice/status snapshot fetched when the modal opens

function _updateVoiceVisibility() {
    const mode = document.getElementById('setting-voice_mode')?.value || 'off';
    const rowVisibility = {
        voice_whisper_model: mode === 'local_whisper',
        voice_remote_url: mode === 'remote_whisper',
        voice_remote_model: mode === 'remote_whisper',
        voice_stt_api_key: mode === 'remote_whisper',
        voice_language: mode === 'local_whisper' || mode === 'remote_whisper' || mode === 'web_speech',
        // Auto-send needs a transcript to prove speech was captured, so it
        // only applies to the transcription engines — model_direct voice
        // notes stay manual.
        voice_auto_send: mode === 'local_whisper' || mode === 'remote_whisper' || mode === 'web_speech',
        // web_speech IS the fallback — offering it as its own fallback is noise
        voice_web_speech_fallback: mode !== 'off' && mode !== 'web_speech',
    };
    for (const [key, show] of Object.entries(rowVisibility)) {
        const row = document.getElementById(`setting-${key}`)?.closest('.setting-row');
        if (row) row.style.display = show ? '' : 'none';
    }

    const disc = document.getElementById('voice-disclaimer');
    if (disc) {
        disc.textContent = _VOICE_DISCLAIMERS[mode] || '';
        const warn = mode === 'web_speech';
        disc.style.borderLeftColor = warn ? 'var(--error)' : 'var(--accent-dim)';
        disc.style.background = warn ? 'var(--surface-hover)' : 'var(--bg-soft)';
    }

    const note = document.getElementById('voice-fallback-note');
    if (note) note.style.display = rowVisibility.voice_web_speech_fallback ? '' : 'none';

    const testRow = document.getElementById('voice-test-row');
    if (testRow) testRow.style.display = mode === 'off' ? 'none' : 'flex';

    // Server-side reality check for the selected engine
    const statusLine = document.getElementById('voice-status-line');
    if (statusLine) {
        const st = _voiceStatus;
        let msg = '';
        if (st) {
            if (mode === 'local_whisper' && !st.whisper_installed) {
                msg = 'Server check: faster-whisper is not installed — pip install faster-whisper on the server.';
            } else if (mode === 'remote_whisper' && !st.remote_key_set) {
                msg = 'Server check: no Remote STT API key is set (fine for endpoints that don’t need one).';
            } else if (mode === 'model_direct' && st.mode === 'model_direct' && !st.usable) {
                msg = `Server check: ${st.reason}.`;
            }
        }
        statusLine.textContent = msg;
        statusLine.style.display = msg ? '' : 'none';
    }
}

function _wireVoiceSection() {
    const modeSelect = document.getElementById('setting-voice_mode');
    if (!modeSelect) return;
    const section = modeSelect.closest('.settings-section');
    if (!section) return;

    const boxStyle =
        'border-left: 3px solid var(--accent-dim); '
        + 'background: var(--bg-soft); '
        + 'padding: 0.6rem 0.8rem; margin: 0.5rem 0 0.8rem; '
        + 'border-radius: 4px; font-size: 0.85rem; line-height: 1.4;';

    const disclaimer = el('div', { id: 'voice-disclaimer', style: boxStyle });
    const statusLine = el('div', {
        id: 'voice-status-line',
        style: 'display: none; color: var(--error); font-size: 0.85rem; margin: 0 0 0.6rem;',
    });
    // Disclaimer sits directly under the engine selector, where the choice is made
    const modeRow = modeSelect.closest('.setting-row');
    modeRow.after(statusLine);
    modeRow.after(disclaimer);

    // The fallback toggle re-introduces the web_speech privacy trade-off, so
    // it carries its own acknowledgment text — enabling it IS the consent.
    const fallbackRow = document.getElementById('setting-voice_web_speech_fallback')?.closest('.setting-row');
    if (fallbackRow) {
        fallbackRow.after(el('div', {
            id: 'voice-fallback-note',
            style: boxStyle + 'border-left-color: var(--error);',
        }, [
            text('When the engine above is unavailable (whisper missing, model can’t hear audio), '
                + 'dictation falls back to your browser vendor’s speech service — your voice audio leaves '
                + 'this machine, same as Browser Dictation. Enabling this switch is your acknowledgment of that.'),
        ]));
    }

    // Test button — records a short clip and round-trips it through the
    // SAVED engine, so "it's configured" and "it works" stop being different
    // things. Unsaved edits would test the wrong engine; require save first.
    const testResult = el('span', {
        id: 'voice-test-result',
        style: 'font-size: 0.85rem; margin-left: 0.6rem; line-height: 1.4;',
    });
    const testBtn = el('button', { class: 'btn btn-secondary', id: 'voice-test-btn' }, [text('Test')]);
    const testRow = el('div', {
        id: 'voice-test-row',
        style: 'display: flex; align-items: center; margin: 0.2rem 0 0.8rem;',
    }, [testBtn, testResult]);
    section.appendChild(testRow);
    testBtn.addEventListener('click', () => _runVoiceTestClick(testBtn, testResult));

    modeSelect.addEventListener('change', _updateVoiceVisibility);
    _updateVoiceVisibility();

    // Availability facts (whisper installed? key set? model hears audio?)
    // arrive async — re-render the status line once they do.
    get('/api/voice/status')
        .then(st => { _voiceStatus = st; _updateVoiceVisibility(); })
        .catch(() => { _voiceStatus = null; });
}

async function _runVoiceTestClick(btn, resultEl) {
    const mode = document.getElementById('setting-voice_mode')?.value || 'off';
    resultEl.style.color = 'var(--text-dim)';
    if (mode === 'off') {
        resultEl.textContent = 'Select an engine first.';
        return;
    }
    const relevant = ['voice_mode', 'voice_whisper_model', 'voice_remote_url', 'voice_remote_model', 'voice_language'];
    const dirty = relevant.some(k => {
        const inp = document.getElementById(`setting-${k}`);
        return inp && inp.value !== String(_original[k] ?? '');
    });
    if (dirty) {
        resultEl.textContent = 'Save your changes first — Test runs the saved configuration.';
        return;
    }
    btn.disabled = true;
    resultEl.textContent = '';
    try {
        const res = await runVoiceTest(mode, (phase) => {
            btn.textContent = phase === 'listening' ? 'Listening — speak now…'
                : phase === 'transcribing' ? 'Transcribing…'
                : 'Checking…';
        });
        resultEl.style.color = res.ok ? 'var(--accent)' : 'var(--error)';
        resultEl.textContent = res.ok
            ? (res.text ? `✓ Heard: “${res.text}”` : `✓ ${res.detail}`)
            : `✗ ${res.error}`;
    } finally {
        btn.disabled = false;
        btn.textContent = 'Test';
    }
}

function _showRestartButton(reason = 'network changes') {
    const footer = document.querySelector('.modal-footer');
    if (!footer) return;

    const statusEl = footer.querySelector('.save-status');
    const message = `Saved \u00b7 restart required for: ${reason}`;

    // The restart endpoint is loopback-only (403 otherwise). A phone or
    // LAN-IP browser used to get the button anyway and a dead-end error —
    // show instructions instead.
    const isLoopback = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);
    if (!isLoopback) {
        if (statusEl) {
            statusEl.className = 'save-status status-warn';
            statusEl.textContent =
                `${message} — restart from the server console (or from a localhost browser).`;
            announce(statusEl.textContent);
        }
        return;
    }

    if (statusEl) {
        statusEl.className = 'save-status status-warn';
        statusEl.textContent = message;
        announce(statusEl.textContent);
    }
    if (document.getElementById('restart-server-btn')) return;

    const restartBtn = el('button', {
        class: 'btn btn-primary btn-danger',
        id: 'restart-server-btn',
        onClick: async () => {
            restartBtn.disabled = true;
            restartBtn.textContent = 'Restarting\u2026';
            if (statusEl) {
                statusEl.className = 'save-status';
                statusEl.textContent = 'Server restarting\u2026';
            }
            try {
                const result = await post('/api/admin/restart');
                const newUrl = result.url;
                if (statusEl) {
                    statusEl.textContent = `Redirecting to ${newUrl} in a few seconds\u2026`;
                }
                // Wait for server to come back, then redirect
                setTimeout(() => { window.location.href = newUrl; }, 4000);
            } catch (e) {
                restartBtn.disabled = false;
                restartBtn.textContent = 'Restart Server';
                if (statusEl) {
                    statusEl.className = 'save-status status-error';
                    statusEl.textContent = `Restart failed: ${e.message}`;
                }
            }
        },
    }, [text('Restart Server')]);

    // Insert before Save button
    const saveBtn = document.getElementById('settings-save-btn');
    if (saveBtn) {
        saveBtn.before(restartBtn);
    } else {
        footer.appendChild(restartBtn);
    }
}

// ---------------------------------------------------------------------------
// Field builder
// ---------------------------------------------------------------------------

function buildModelSelect(key, value, allowEmpty) {
    const opts = [];
    if (allowEmpty) {
        opts.push(el('option', { value: '' }, [text('— none —')]));
    }

    // Group by provider
    const byProvider = {};
    for (const m of _availableModels) {
        const p = m.provider || 'unknown';
        if (!byProvider[p]) byProvider[p] = [];
        byProvider[p].push(m);
    }

    // If current value isn't in the list, add it so it doesn't get cleared
    const allIds = new Set(_availableModels.map(m => m.id));
    const currentMissing = value && !allIds.has(value);

    if (currentMissing) {
        opts.push(el('option', { value, selected: '' }, [text(`${value} (unavailable)`)]));
    }

    // Render optgroups, Ollama first
    const providerOrder = ['ollama', 'openrouter', 'openai',
        ...Object.keys(byProvider).filter(p => p !== 'ollama' && p !== 'openrouter' && p !== 'openai')];
    const providerLabels = { ollama: 'Ollama', openrouter: 'OpenRouter', openai: 'OpenAI' };

    for (const provider of providerOrder) {
        const models = byProvider[provider];
        if (!models || models.length === 0) continue;

        const groupOpts = models.map(m =>
            el('option', { value: m.id, ...(!currentMissing && m.id === value ? { selected: '' } : {}) },
                [text(m.id)]
            )
        );
        opts.push(el('optgroup', { label: providerLabels[provider] || provider }, groupOpts));
    }

    return el('select', { id: `setting-${key}` }, opts);
}

// Write-only fields whose value the server redacts. Some report a companion
// <key>_set flag; notify_webhook_url does not, so we must not claim "Not set"
// for a webhook that may well be configured.
function _writeOnlyPlaceholder(key) {
    const flag = _original[key + '_set'];
    if (flag === undefined) return 'Hidden — type a value to replace it';
    return flag ? 'Set (hidden for security)' : 'Not set';
}

function _buildBadge(cls, label, tip) {
    return el('span', { class: `setting-badge ${cls}`, title: tip, tabindex: '0' }, [text(label)]);
}

// Label column: the name, any risk/restart/locked badges, and an optional
// plain-language hint. Badges carry their explanation in `title` so the row
// stays scannable and the detail is one hover/focus away.
function _buildLabelCell(field) {
    const { key, label, risk, hint } = field;
    const restart = _restartNote(field);
    const badges = [];
    if (risk === 'security') {
        badges.push(_buildBadge('badge-security', 'security',
            'Security-relevant: a wrong value here changes who can reach this server or what the agent may touch.'));
    } else if (risk === 'autonomy') {
        badges.push(_buildBadge('badge-autonomy', 'autonomy',
            'Autonomy/spend: this lets the agent act or spend tokens without a human in the loop.'));
    }
    if (_isLocked(key)) badges.push(_buildBadge('badge-locked', 'locked', LOCKED_NOTE));
    if (restart) badges.push(_buildBadge('badge-restart', 'restart', restart));

    const children = [
        el('span', { class: 'setting-label-line' }, [
            el('label', { for: `setting-${key}` }, [text(label)]),
            ...badges,
        ]),
    ];
    if (hint) children.push(el('span', { class: 'setting-hint' }, [text(hint)]));
    return el('div', { class: 'setting-label-cell' }, children);
}

// ---------------------------------------------------------------------------
// Field schema (S4)
//
// Ranges used to be typed in beside each label, and they drifted from the ones
// update_settings() enforces — snooze_max_cycle_seconds claimed a floor of 60
// against the server's 30, scout_timeout and compaction_threshold claimed none
// at all. Out-of-range values are dropped silently, so the modal could show a
// number the server had refused and call it saved.
//
// GET /api/settings/schema now supplies type/default/min/max/step/unit; this
// file keeps the labels, hints and risk badges (UI prose, not configuration).
// Everything below reads the merged record, so there is exactly one range.
// ---------------------------------------------------------------------------

let _schema = {};                     // key -> server record
const _invalidKeys = new Map();       // key -> why it cannot be saved

function _schemaFor(key) {
    return Object.prototype.hasOwnProperty.call(_schema, key) ? _schema[key] : null;
}

// The three field types the schema deliberately does NOT publish: an API key
// and a write-only path are redacted by the server, so their absence says
// nothing about whether the setting exists.
const _UNPUBLISHED_TYPES = new Set(['apikey', 'certpath', 'writeonly']);

/**
 * Does this server actually have the setting behind this row?
 *
 * A control for a key the server does not know cannot be saved — the value
 * is dropped — and, worse, it opens the modal permanently dirty: an unset
 * key is `undefined`, an unticked box is `false`, and collectChanges() reads
 * that difference as an edit, so Escape asks whether to discard changes
 * nobody made. Rows for settings that arrive with a later release simply do
 * not render until the server has them, and then they appear on their own.
 */
function _serverKnows(field) {
    if (_UNPUBLISHED_TYPES.has(field.type)) return true;
    if (_schemaFor(field.key)) return true;
    return Object.prototype.hasOwnProperty.call(_original, field.key);
}

/** The bound to enforce: the server's when it has one, else the field's own. */
function _boundsFor(field) {
    const rec = _schemaFor(field.key);
    const lo = rec && rec.min !== null && rec.min !== undefined ? rec.min : field.min;
    const hi = rec && rec.max !== null && rec.max !== undefined ? rec.max : field.max;
    return { min: lo, max: hi };
}

function _defaultText(rec) {
    const d = rec.default;
    if (rec.type === 'bool') return `default: ${d ? 'on' : 'off'}`;
    if (Array.isArray(d)) return `default: ${d.length ? d.join(', ') : 'empty'}`;
    if (d && typeof d === 'object') return `default: ${Object.keys(d).length ? JSON.stringify(d) : 'empty'}`;
    if (d === '' || d === null || d === undefined) return 'default: empty';
    // A default URL or model id can be longer than the label it sits under —
    // the point of this line is the number, not a second copy of the value.
    const shown = String(d);
    return `default: ${shown.length > 44 ? shown.slice(0, 43) + '…' : shown}`;
}

function _rangeText(field) {
    const { min, max } = _boundsFor(field);
    if (min === undefined || min === null || max === undefined || max === null) return '';
    const rec = _schemaFor(field.key);
    const unit = rec && rec.unit ? ` ${rec.unit}` : '';
    return `range ${min}–${max}${unit}`;
}

/** What the control currently holds, in the field's own type. */
function _controlValue(field, input) {
    if (field.type === 'bool') return input.checked;
    if (field.type === 'number') return input.value === '' ? null : Number(input.value);
    if (field.type === 'json') return _parseJsonField(input.value);
    return input.value;
}

/** A JSON object setting's text, parsed; undefined when it is not an object. */
function _parseJsonField(raw) {
    const t = String(raw || '').trim();
    if (!t) return {};
    try {
        const v = JSON.parse(t);
        return v && typeof v === 'object' && !Array.isArray(v) ? v : undefined;
    } catch {
        return undefined;
    }
}

function _jsonText(v) {
    return v && typeof v === 'object' && Object.keys(v).length ? JSON.stringify(v, null, 2) : '';
}

function _isAtDefault(field, rec, input) {
    const cur = _controlValue(field, input);
    if (cur === null) return true;  // an empty number box means "leave it alone"
    if (field.type === 'bool') return !!rec.default === !!cur;
    if (field.type === 'number') return Number(rec.default) === cur;
    if (field.type === 'json') return JSON.stringify(rec.default || {}) === JSON.stringify(cur ?? null);
    return String(rec.default ?? '') === String(cur ?? '');
}

// Save is disabled while any control holds a value the server would drop —
// the alternative is a save that silently keeps the old number.
function _updateSaveDisabled() {
    const btn = document.getElementById('settings-save-btn');
    if (!btn) return;
    const bad = [..._invalidKeys.keys()];
    btn.disabled = bad.length > 0;
    btn.title = bad.length
        ? `Out of range: ${bad.map(_labelFor).join(', ')}`
        : '';
}

function _setInvalid(key, message) {
    if (message) _invalidKeys.set(key, message);
    else _invalidKeys.delete(key);
    const row = document.getElementById(`row-${key}`);
    if (row) row.classList.toggle('setting-invalid', !!message);
    if (row && message) _openFoldOf(row);
    const errEl = document.getElementById(`err-${key}`);
    if (errEl) {
        errEl.textContent = message || '';
        errEl.hidden = !message;
    }
    _updateSaveDisabled();
}

function _validateNumber(field, input) {
    if (field.type === 'json') {
        _setInvalid(field.key, _parseJsonField(input.value) === undefined ? 'Must be a JSON object.' : '');
        return;
    }
    if (field.type !== 'number') return;
    const raw = input.value.trim();
    if (raw === '') { _setInvalid(field.key, ''); return; }
    const v = Number(raw);
    const { min, max } = _boundsFor(field);
    let msg = '';
    if (!Number.isFinite(v)) msg = 'Must be a number.';
    else if (min !== undefined && min !== null && v < min) msg = `Must be at least ${min}.`;
    else if (max !== undefined && max !== null && v > max) msg = `Must be at most ${max}.`;
    _setInvalid(field.key, msg);
}

// The meta line under a control: what the default is, what range the server
// takes, a reset that only appears once you have moved off the default, and
// the inline reason a value cannot be saved.
function _buildFieldMeta(field, input) {
    const rec = _schemaFor(field.key);
    if (!rec) return null;
    const locked = _isLocked(field.key);

    const parts = [_defaultText(rec)];
    const range = _rangeText(field);
    if (range) parts.push(range);
    const factsEl = el('span', {
        class: 'setting-facts',
        title: `${field.label} — default ${String(rec.default)}${range ? `, ${range}` : ''}`,
    }, [text(parts.join(' · '))]);

    const resetBtn = el('button', {
        type: 'button',
        class: 'btn btn--ghost btn--xs setting-reset',
        title: `Reset ${field.label} to its default`,
        'aria-label': `Reset ${field.label} to its default`,
    }, [icon('refresh', { size: 12 }), text('Reset')]);
    resetBtn.hidden = true;

    const errEl = el('span', { class: 'setting-error', id: `err-${field.key}`, role: 'alert' });
    errEl.hidden = true;

    const sync = () => {
        resetBtn.hidden = locked || _isAtDefault(field, rec, input);
    };

    resetBtn.addEventListener('click', () => {
        if (field.type === 'bool') input.checked = !!rec.default;
        else if (field.type === 'json') input.value = _jsonText(rec.default);
        else input.value = rec.default === null || rec.default === undefined ? '' : String(rec.default);
        _validateNumber(field, input);
        sync();
        announce(`${field.label} reset to its default`);
    });

    input.addEventListener('input', () => { _validateNumber(field, input); sync(); });
    input.addEventListener('change', () => { _validateNumber(field, input); sync(); });
    // A value already out of range when the modal opens (hand-edited
    // settings.json, a bound tightened since) must block Save straight away.
    // Nothing is in the document yet, so paint this first verdict by hand;
    // _refreshValidationUI() replays it onto the row once the modal is live.
    _validateNumber(field, input);
    const initial = _invalidKeys.get(field.key) || '';
    errEl.textContent = initial;
    errEl.hidden = !initial;
    sync();

    return el('div', { class: 'setting-meta' }, [factsEl, resetBtn, errEl]);
}

function buildField(field, value) {
    const { key, label, type, step, options, allowEmpty } = field;
    const { min, max } = _boundsFor(field);
    const locked = _isLocked(key);

    let input;
    if (type === 'apikey') {
        // Masked API key field — never shows real value
        const isSet = !!_original[key + '_set'];
        input = el('input', {
            type: 'password',
            id: `setting-${key}`,
            placeholder: isSet ? '••••••••' : 'Not set',
            value: '',
            autocomplete: 'off',
        });
    } else if (type === 'certpath' || type === 'writeonly') {
        // Write-only field — the server redacts the stored value, so the input
        // starts empty and only a typed value is ever sent.
        input = el('input', {
            type: 'text',
            id: `setting-${key}`,
            placeholder: _writeOnlyPlaceholder(key),
            value: '',
            autocomplete: 'off',
        });
    } else if (type === 'bool') {
        input = el('input', { type: 'checkbox', id: `setting-${key}` });
        input.checked = !!value;
    } else if (type === 'model-select') {
        input = buildModelSelect(key, value, allowEmpty);
    } else if (type === 'select') {
        // Options are either raw strings ('self_signed') or {value, label}
        // pairs when the stored value shouldn't double as the display text.
        input = el('select', { id: `setting-${key}` },
            (options || []).map(opt => {
                const val = typeof opt === 'object' ? opt.value : opt;
                const label = typeof opt === 'object' ? opt.label : opt;
                return el('option', { value: val, ...(val === value ? { selected: '' } : {}) }, [text(label)]);
            })
        );
    } else if (type === 'number') {
        const rec = _schemaFor(key);
        input = el('input', {
            type: 'number',
            id: `setting-${key}`,
            value: String(value ?? ''),
            step: String(step || (rec && rec.step) || (Number.isInteger(value) ? 1 : 0.01)),
            ...(min == null ? {} : { min: String(min) }),
            ...(max == null ? {} : { max: String(max) }),
        });
    } else if (type === 'json') {
        input = el('textarea', { id: `setting-${key}`, rows: '3', spellcheck: 'false', placeholder: '{}' });
        input.value = _jsonText(value);
    } else {
        input = el('input', { type: 'text', id: `setting-${key}`, value: String(value ?? '') });
    }

    if (locked) {
        input.disabled = true;
        input.setAttribute('aria-describedby', `locked-${key}`);
    }

    const rowChildren = [_buildLabelCell(field), input];
    const row = el('div', {
        // Toggles keep the label and the box on one line even on a phone: the
        // label is the real tap target (for=), so a full-width label beats a
        // 24px checkbox stacked under its own caption.
        class: `setting-row${type === 'bool' ? ' setting-row-bool' : ''}`
             + `${locked ? ' setting-locked' : ''}${field.risk ? ' setting-risk-' + field.risk : ''}`,
        id: `row-${key}`,
        'data-key': key,
    }, rowChildren);

    if (locked) {
        row.append(el('span', { class: 'setting-locked-note', id: `locked-${key}` }, [text(LOCKED_NOTE)]));
    }

    // What the default is, what range the server takes, and the reset. Skipped
    // for the write-only kinds: the server redacts their value, so there is
    // nothing to compare a default against. (S4)
    if (type !== 'apikey' && type !== 'certpath' && type !== 'writeonly') {
        const meta = _buildFieldMeta(field, input);
        if (meta) row.append(meta);
    }
    return row;
}

// Rows and the Save button are built before the modal is in the document, so
// the first validation pass has nowhere to paint. Replay it once it does.
function _refreshValidationUI() {
    for (const [key, message] of _invalidKeys) {
        const row = document.getElementById(`row-${key}`);
        row?.classList.add('setting-invalid');
        _openFoldOf(row);
        const errEl = document.getElementById(`err-${key}`);
        if (errEl) { errEl.textContent = message; errEl.hidden = false; }
    }
    _updateSaveDisabled();
}

function _rebuildModelSelects() {
    const allFields = [
        ...SECTIONS.flatMap(s => s.fields.filter(f => f.type === 'model-select')),
        ...MODEL_SELECT_FIELDS.filter(f => f.type === 'model-select'),
    ];
    for (const field of allFields) {
        const existing = document.getElementById(`setting-${field.key}`);
        if (!existing) continue;
        const currentValue = existing.value;
        const replacement = buildModelSelect(field.key, currentValue, field.allowEmpty);
        existing.replaceWith(replacement);
    }
}

function allSettingFields() {
    return [...SECTIONS.flatMap(s => s.fields), ...NETWORK_FIELDS, ...MODEL_SELECT_FIELDS];
}

function _labelFor(key) {
    return allSettingFields().find(f => f.key === key)?.label || key;
}

// Put a control back to the value the server actually holds. Used when a save
// comes back without the key we asked for, so the UI never keeps displaying a
// value the server refused.
function _revertField(key) {
    const field = allSettingFields().find(f => f.key === key);
    const input = document.getElementById(`setting-${key}`);
    if (field && input) {
        const prev = _original[key];
        if (field.type === 'bool') input.checked = !!prev;
        else if (field.type === 'json') input.value = _jsonText(prev);
        else if (field.type === 'certpath' || field.type === 'writeonly') {
            input.value = '';
            input.placeholder = _writeOnlyPlaceholder(key);
        } else input.value = prev === undefined || prev === null ? '' : String(prev);
        // Re-run the range check and the reset button's visibility against the
        // value the server actually holds. (S4)
        input.dispatchEvent(new Event('input', { bubbles: true }));
        return;
    }
    // List-valued editors keep their state outside the DOM.
    if (key === 'openrouter_models') {
        _models = (_original.openrouter_models || []).map(id => ({ id, valid: null, info: null }));
        renderModelList();
    } else if (key === 'openai_models') {
        _openaiModels = (_original.openai_models || []).map(id => ({ id, valid: null, info: null }));
        renderModelList(null, 'openai');
    } else if (key === 'cors_origins') {
        const editor = document.getElementById('origins-editor');
        if (editor) editor.replaceWith(_buildOriginsEditor(_original.cors_origins || []));
    } else if (key === 'notify_tier_overrides') {
        const saved = _original.notify_tier_overrides || {};
        for (const area of Object.keys(_notifyAreas)) {
            const sel = document.getElementById(`setting-notify-tier-${area}`);
            if (sel) sel.value = saved[area] || '';
        }
    }
}

function collectChanges() {
    const changes = {};
    const allFields = [...SECTIONS.flatMap(s => s.fields), ...NETWORK_FIELDS];
    for (const field of allFields) {
        const input = document.getElementById(`setting-${field.key}`);
        if (!input) continue;

        if (field.type === 'apikey') continue;  // handled separately
        // Locked fields render disabled; sending them would be a no-op the
        // server drops silently, which is exactly the lie we're removing.
        if (_isLocked(field.key)) continue;
        if (field.type === 'certpath' || field.type === 'writeonly') {
            // Write-only: only a typed value is ever sent. There is no "clear"
            // path — update_settings rejects an empty string for any *_url
            // field that currently holds a value.
            const val = input.value.trim();
            if (val) changes[field.key] = val;
            continue;
        }

        let newVal;
        if (field.type === 'bool') {
            newVal = input.checked;
        } else if (field.type === 'number') {
            newVal = input.value === '' ? _original[field.key] : Number(input.value);
        } else if (field.type === 'json') {
            newVal = _parseJsonField(input.value);
            if (newVal === undefined) continue;  // Save is disabled meanwhile
            if (JSON.stringify(newVal) !== JSON.stringify(_original[field.key] || {})) changes[field.key] = newVal;
            continue;
        } else {
            newVal = input.value;
        }

        if (newVal !== _original[field.key]) {
            changes[field.key] = newVal;
        }
    }

    // Include model selects from Models tab
    for (const field of MODEL_SELECT_FIELDS) {
        const input = document.getElementById(`setting-${field.key}`);
        if (!input) continue;
        if (_isLocked(field.key)) continue;
        const value = field.type === 'bool' ? input.checked : input.value;
        if (value !== (field.type === 'bool' ? !!_original[field.key] : _original[field.key])) {
            changes[field.key] = value;
        }
    }

    // Include model list if changed
    const currentIds = _models.map(m => m.id);
    const originalIds = (_original.openrouter_models || []);
    if (JSON.stringify(currentIds) !== JSON.stringify(originalIds)) {
        changes.openrouter_models = currentIds;
    }
    if (Object.prototype.hasOwnProperty.call(_original, 'openai_models')) {
        const oaIds = _openaiModels.map(m => m.id);
        if (JSON.stringify(oaIds) !== JSON.stringify(_original.openai_models || [])) {
            changes.openai_models = oaIds;
        }
    }

    // shell_env_mode / shell_env_denylist / shell_env_allowlist are deliberately
    // absent: the settings API locks them, so posting them changed nothing and
    // reported success anyway. The Environment tab now renders them read-only.

    // Include CORS origins if changed (never when the server locks them)
    if (!_isLocked('cors_origins') && JSON.stringify(_corsOrigins) !== JSON.stringify(_original.cors_origins || [])) {
        changes.cors_origins = _corsOrigins;
    }

    // Notification tier rows: the whole dict is the setting.
    const tiers = _collectTierOverrides();
    if (tiers && _stableJson(tiers) !== _stableJson(_cleanTiers(_original.notify_tier_overrides))) {
        changes.notify_tier_overrides = tiers;
    }

    return changes;
}

// ---------------------------------------------------------------------------
// Models tab
// ---------------------------------------------------------------------------

// The one byte formatter in this module. It used to bottom out at MB, which
// was fine for the Ollama model list (nothing there is smaller) and wrong for
// the storage ledger, where a fresh database is 200 KB and "0 MB" is not an
// answer. Zero renders as "0 B": in a ledger that is a fact, not a blank.
function formatBytes(bytes) {
    const n = Number(bytes);
    if (bytes == null || !Number.isFinite(n)) return '';
    if (n < 1024) return `${Math.round(n)} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = n / 1024;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
        value /= 1024;
        unit += 1;
    }
    return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

async function refreshOllamaModels() {
    _ollamaLoading = true;
    _ollamaError = '';
    renderOllamaList();
    try {
        const data = await get('/api/models/ollama');
        _ollamaModels = data.models || [];
        _ollamaError = data.error || '';
    } catch (e) {
        _ollamaModels = [];
        _ollamaError = e.message || 'Failed to fetch';
    }
    _ollamaLoading = false;
    renderOllamaList();
}

function renderOllamaList() {
    const listEl = document.getElementById('ollama-model-list');
    if (!listEl) return;
    clear(listEl);

    const refreshBtn = document.getElementById('ollama-refresh-btn');
    if (refreshBtn) {
        refreshBtn.classList.toggle('spinning', _ollamaLoading);
    }

    if (_ollamaLoading) {
        listEl.appendChild(el('div', { class: 'or-empty' }, [text('Loading\u2026')]));
        return;
    }

    if (_ollamaError) {
        listEl.appendChild(el('div', { class: 'ollama-error' }, [text(_ollamaError)]));
    }

    if (_ollamaModels.length === 0 && !_ollamaError) {
        listEl.appendChild(el('div', { class: 'or-empty' }, [text('No models found on Ollama server')]));
        return;
    }

    for (const m of _ollamaModels) {
        // Guarded, not left to the formatter: a model whose size Ollama did
        // not report should show nothing in that slot, and "0 B" is not that.
        const meta = [m.parameter_size, m.quantization, m.size ? formatBytes(m.size) : '']
            .filter(Boolean).join(' \u00b7 ');
        const item = el('div', { class: 'or-model-item' }, [
            el('span', { class: 'or-model-id' }, [text(m.name)]),
            ...(meta ? [el('span', { class: 'or-model-info' }, [text(meta)])] : []),
        ]);
        listEl.appendChild(item);
    }
}

function buildOllamaSection() {
    const listEl = el('div', { class: 'or-model-list', id: 'ollama-model-list' });
    const refreshBtn = el('button', {
        class: 'ollama-refresh', id: 'ollama-refresh-btn', title: 'Refresh model list',
        'aria-label': 'Refresh the Ollama model list',
    }, [text('\u21bb')]);
    refreshBtn.addEventListener('click', refreshOllamaModels);

    const section = el('div', { class: 'settings-section' }, [
        el('div', { class: 'ollama-header' }, [
            el('h3', {}, [text('Ollama Models')]),
            refreshBtn,
        ]),
        el('p', { class: 'or-hint' }, [text('Models available on the configured Ollama server.')]),
        listEl,
    ]);

    renderOllamaList();
    return section;
}

function buildModelsTab() {
    const listEl = el('div', { class: 'or-model-list', id: 'or-model-list' });

    const addInput = el('input', {
        type: 'text',
        class: 'or-model-input',
        placeholder: 'e.g. anthropic/claude-sonnet-4',
    });

    const addBtn = el('button', { class: 'btn btn-primary btn-sm' }, [text('Add')]);
    addBtn.addEventListener('click', () => addModel(addInput, listEl));
    addInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') addModel(addInput, listEl);
    });

    const container = el('div', { class: 'settings-section' }, [
        el('h3', {}, [text('OpenRouter Models')]),
        el('p', { class: 'or-hint' }, [text('Add OpenRouter model IDs to make them available for any model role.')]),
        listEl,
        el('div', { class: 'or-model-add' }, [addInput, addBtn]),
    ]);

    renderModelList(listEl);

    // OpenAI-compatible model names. Listing them routes bare names to that
    // server. Shown only when this server has the setting.
    let openaiSection = null;
    if (Object.prototype.hasOwnProperty.call(_original, 'openai_models')) {
        const oaList = el('div', { class: 'or-model-list', id: 'oa-model-list' });
        const oaInput = el('input', {
            type: 'text',
            class: 'or-model-input',
            placeholder: 'e.g. the model name your server serves',
            'aria-label': 'OpenAI-compatible model name to add',
        });
        const oaBtn = el('button', { class: 'btn btn-primary btn-sm' }, [text('Add')]);
        oaBtn.addEventListener('click', () => addModel(oaInput, oaList, 'openai'));
        oaInput.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') addModel(oaInput, oaList, 'openai');
        });
        openaiSection = el('div', { class: 'settings-section' }, [
            el('h3', {}, [text('OpenAI-compatible Models')]),
            el('p', { class: 'or-hint' }, [text('Model names served by the OpenAI-compatible server. Listing them makes them available for any model role and routes their bare names to that server.')]),
            oaList,
            el('div', { class: 'or-model-add' }, [oaInput, oaBtn]),
        ]);
        renderModelList(oaList, 'openai');
    }

    // Model role selects
    const selectFields = MODEL_SELECT_FIELDS.map(f => buildField(f, _original[f.key]));
    const selectSection = el('div', { class: 'settings-section' }, [
        el('h3', {}, [text('Model Roles')]),
        el('p', { class: 'or-hint' }, [text('Primary handles conversations and every quality-critical call (compaction summaries, the RLM root). Background is the fast/offline tier: scout planning, titles, memory distillation, idle-time work, and RLM sub-calls. Backup answers a call that still fails after its retries, and only when automatic failover is switched on below; it is off by default. Any configured provider works for any role.')]),
        ...selectFields,
    ]);

    return el('div', {}, [selectSection, buildOllamaSection(), container, ...(openaiSection ? [openaiSection] : [])]);
}

// The two curated model lists share one editor. Only OpenRouter has a
// validate endpoint, so only its rows carry a status mark and pricing.
const MODEL_LISTS = {
    openrouter: { listId: 'or-model-list', empty: 'No OpenRouter models configured', validate: true },
    openai: { listId: 'oa-model-list', empty: 'No OpenAI-compatible models listed', validate: false },
};

function _modelListState(kind) {
    return kind === 'openai' ? _openaiModels : _models;
}

function renderModelList(listEl, kind = 'openrouter') {
    const spec = MODEL_LISTS[kind];
    const models = _modelListState(kind);
    if (!listEl) listEl = document.getElementById(spec.listId);
    if (!listEl) return;
    clear(listEl);

    if (models.length === 0) {
        listEl.appendChild(el('div', { class: 'or-empty' }, [text(spec.empty)]));
        return;
    }

    for (let i = 0; i < models.length; i++) {
        const m = models[i];
        const idx = i;

        // Status indicator
        let statusEl = null;
        if (!spec.validate) {
            // No validate endpoint for this list: no mark at all.
        } else if (m.valid === null) {
            statusEl = el('span', { class: 'or-status checking' }, [text('\u2022')]);
        } else if (m.valid) {
            statusEl = el('span', { class: 'or-status valid' }, [text('\u2713')]);
        } else {
            statusEl = el('span', { class: 'or-status invalid' }, [text('\u2717')]);
        }

        // Pricing info
        let infoText = '';
        if (m.valid && m.info) {
            const pc = formatCost(m.info.prompt_cost);
            const cc = formatCost(m.info.completion_cost);
            const ctx = m.info.context_length ? `${Math.round(m.info.context_length / 1000)}k ctx` : '';
            infoText = `${pc}/${cc}${ctx ? ' ' + ctx : ''}`;
        } else if (m.valid === false) {
            infoText = 'not found';
        }

        const removeBtn = el('button', {
            class: 'or-remove', title: 'Remove', 'aria-label': `Remove the model ${m.id}`,
        }, [text('\u00d7')]);
        removeBtn.addEventListener('click', () => {
            models.splice(idx, 1);
            renderModelList(listEl, kind);
        });

        const item = el('div', { class: 'or-model-item' }, [
            ...(statusEl ? [statusEl] : []),
            el('span', { class: 'or-model-id' }, [text(m.id)]),
            ...(infoText ? [el('span', { class: 'or-model-info' }, [text(infoText)])] : []),
            removeBtn,
        ]);
        listEl.appendChild(item);
    }
}

function addModel(inputEl, listEl, kind = 'openrouter') {
    const models = _modelListState(kind);
    const id = inputEl.value.trim();
    if (!id) return;
    if (models.some(m => m.id === id)) {
        inputEl.style.borderColor = 'var(--error)';
        setTimeout(() => { inputEl.style.borderColor = ''; }, 1500);
        return;
    }

    models.push({ id, valid: null, info: null });
    inputEl.value = '';
    renderModelList(listEl, kind);
    if (MODEL_LISTS[kind].validate) validateModel(models.length - 1, listEl);
}

async function validateModel(index, listEl) {
    if (index >= _models.length) return;
    const m = _models[index];
    try {
        const result = await get(`/api/models/validate?model=${encodeURIComponent(m.id)}`);
        if (index < _models.length && _models[index].id === m.id) {
            _models[index].valid = result.valid;
            _models[index].info = result;
            renderModelList(listEl);
        }
    } catch {
        if (index < _models.length && _models[index].id === m.id) {
            _models[index].valid = false;
            renderModelList(listEl);
        }
    }
}

function validateAllModels(listEl) {
    for (let i = 0; i < _models.length; i++) {
        validateModel(i, listEl);
    }
}

function formatCost(costStr) {
    const cost = parseFloat(costStr || '0');
    if (cost === 0) return 'free';
    // OpenRouter costs are per-token, convert to per 1M tokens
    const perMillion = cost * 1_000_000;
    if (perMillion >= 1) return `$${perMillion.toFixed(perMillion >= 10 ? 0 : 1)}`;
    return `$${perMillion.toFixed(2)}`;
}

// ---------------------------------------------------------------------------
// Environment tab
// ---------------------------------------------------------------------------

let _envVarNames = [];  // host env var names from GET /api/env-vars
let _envDenylist = [];
let _envAllowlist = [];

// What each mode hands to a bash child. Wording is deliberately blunt about
// the blast radius: the server process holds every provider API key, so
// "passthrough" copies all of them into every command the agent runs, and into
// anything that command spawns.
const _ENV_MODE_HINTS = {
    passthrough: 'Every host environment variable — including OPENROUTER_API_KEY, OPENAI_API_KEY, '
        + 'TAVILY_API_KEY and anything else this process holds — is copied into every shell command '
        + 'and into whatever those commands spawn. Any command that exfiltrates its own environment '
        + 'exfiltrates your keys.',
    denylist: 'Every host variable is passed EXCEPT the ones listed below. Safer than passthrough, '
        + 'but it fails open: a key added to the environment later is passed until someone remembers '
        + 'to deny it.',
    allowlist: 'Only the variables listed below are passed. PATH, HOME and VIRTUAL_ENV are then set '
        + 'explicitly to the workspace venv, so the sandbox still works. Fails closed — a new API key '
        + 'in the environment is not handed out unless you add it here. This is the default.',
};

function buildEnvTab(settings) {
    _envDenylist = [...(settings.shell_env_denylist || [])];
    _envAllowlist = [...(settings.shell_env_allowlist || [])];

    // Matches the config.py default. It changed passthrough -> allowlist when
    // passthrough was found to hand every provider key to every shell child.
    const mode = settings.shell_env_mode || 'allowlist';

    const modeSelect = el('select', { id: 'setting-shell_env_mode' },
        ['passthrough', 'denylist', 'allowlist'].map(opt =>
            el('option', { value: opt, ...(opt === mode ? { selected: '' } : {}) }, [text(opt)])
        )
    );
    modeSelect.disabled = true;

    const hintEl = el('p', {
        class: `or-hint env-mode-hint${mode === 'passthrough' ? ' env-mode-unsafe' : ''}`,
        id: 'env-mode-hint',
    }, [text(_ENV_MODE_HINTS[mode] || '')]);

    const listEl = el('div', { class: 'or-model-list', id: 'env-var-list' });
    _renderEnvList(listEl, mode);

    const modeRow = el('div', {
        class: 'setting-row setting-locked setting-risk-security',
        id: 'row-shell_env_mode',
        'data-key': 'shell_env_mode',
    }, [
        _buildLabelCell({ key: 'shell_env_mode', label: 'Env Mode', risk: 'security' }),
        modeSelect,
        el('span', { class: 'setting-locked-note' }, [text(LOCKED_NOTE)]),
    ]);

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Shell Environment'),
            buildHelpIcon(
                'Which host environment variables a bash tool call can see. This whole group is '
                + 'edit-locked in the settings API — a prompt-injected agent must not be able to POST '
                + 'itself back to passthrough and read every API key. Change shell_env_mode, '
                + 'shell_env_allowlist and shell_env_denylist in data/settings.json, then restart.'
            ),
        ]),
        modeRow,
        hintEl,
        listEl,
    ]);
}

function _getActiveEnvList(mode) {
    return mode === 'denylist' ? _envDenylist : _envAllowlist;
}

function _renderEnvList(listEl, mode) {
    clear(listEl);

    if (mode === 'passthrough') {
        const known = _envVarNames.length;
        listEl.appendChild(el('div', { class: 'or-empty' }, [text(
            known
                ? `Every host variable is passed, including ${known} provider API key(s) this server holds.`
                : 'Every host variable is passed to shell commands.'
        )]));
        return;
    }

    const list = _getActiveEnvList(mode);

    if (list.length === 0) {
        listEl.appendChild(el('div', { class: 'or-empty' }, [text(
            mode === 'denylist'
                ? 'No variables blocked — every host variable is passed.'
                : 'No variables allowed — shell commands get only PATH, HOME and VIRTUAL_ENV.'
        )]));
        return;
    }

    // /api/env-vars only probes for provider API keys, so the one honest status
    // we can render is "this entry is a live API key" — which is also the
    // reading that matters: allowlisted means handed out, denylisted means withheld.
    for (const varName of list) {
        const children = [];
        if (_envVarNames.includes(varName)) {
            const blocked = mode === 'denylist';
            children.push(el('span', {
                class: `or-status ${blocked ? 'valid' : 'invalid'}`,
                title: blocked
                    ? 'A provider API key this server holds — blocked from shell commands.'
                    : 'A provider API key this server holds — passed to every shell command.',
            }, [text(blocked ? '\u2713' : '\u2717')]));
        }
        children.push(el('span', { class: 'or-model-id' }, [text(varName)]));
        listEl.appendChild(el('div', { class: 'or-model-item' }, children));
    }
}

// ---------------------------------------------------------------------------
// Tab management
// ---------------------------------------------------------------------------

function buildNetworkTab(settings) {
    const fields = NETWORK_FIELDS.map(f => buildField(f, settings[f.key]));
    const section = el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Network & Security'),
            buildHelpIcon('Expose the server on the network with HTTPS. Requires a server restart to take effect.'),
        ]),
        ...fields,
    ]);

    // --- QR Code access button (visible when network enabled + token set) ---
    const qrSection = el('div', {
        class: 'settings-section',
        id: 'qr-access-section',
        style: (settings.network_enabled && settings.auth_token_set) ? '' : 'display:none',
    }, [
        el('h3', {}, [
            text('Remote Access'),
            buildHelpIcon(
                'Scan the QR code with a mobile device to connect automatically, or copy the '
                + 'token to sign a device in by hand. Both carry the same access token. '
                + 'Regenerating mints a new one and signs every other device out.'
            ),
        ]),
        el('div', { style: 'display:flex; gap:0.5rem; align-items:center; flex-wrap:wrap;' }, [
            _buildQRButton(),
            _buildShowTokenButton(),
            // Destructive, but it lives here rather than in a separate section:
            // this is where you come looking for it, and a "Danger Zone" further
            // down the page was missed entirely by the one person using it.
            _buildRegenerateButton(),
        ]),
    ]);

    // --- Allowed Origins editor (visible when network enabled) ---
    const originsSection = el('div', {
        class: 'settings-section',
        id: 'origins-section',
        style: settings.network_enabled ? '' : 'display:none',
    }, [
        el('h3', {}, [
            text('Allowed Origins'),
            buildHelpIcon(
                'The first origin is used as the base URL for QR codes and access links. '
                + 'Add your server\'s LAN address or proxy/VPN hostname '
                + '(e.g. https://your-server-ip:8090). Changes require a restart.'
            ),
        ]),
        _buildOriginsEditor(settings.cors_origins || []),
    ]);

    return el('div', {}, [section, qrSection, originsSection]);
}

// --- QR Code button + overlay ---

function _buildQRButton() {
    const btn = el('button', { class: 'btn btn--secondary', type: 'button' }, [text('Show QR Code')]);

    btn.addEventListener('click', async () => {
        btn.disabled = true;
        btn.textContent = 'Loading\u2026';
        try {
            const { getAuthToken } = await import('../../api.js');
            const headers = {};
            const t = getAuthToken();
            if (t) headers['Authorization'] = `Bearer ${t}`;
            const resp = await fetch('/api/settings/access-qr', { headers });
            if (!resp.ok) throw new Error(resp.statusText);
            const svg = await resp.text();

            // Build overlay
            const overlay = el('div', { class: 'modal-overlay' });
            // The padding lives on an inner .modal-body, not inline on the
            // card: an inline `padding` beats compact.css's bottom-sheet
            // safe-area inset, so the last row of these dialogs sat under the
            // home indicator on a phone. (V12)
            const card = el('div', {
                class: 'modal-card',
                style: 'max-width:360px; text-align:center;',
            });

            const title = el('h2', { style: 'margin-bottom:0.5rem; font-size:var(--text-lg);' }, [text('Scan to Connect')]);
            const qrContainer = el('div', {
                class: 'settings-qr',
            });
            // Raw SVG markup off an HTTP response — inline SVG is a scripting
            // context, so sanitize rather than assigning innerHTML directly.
            setSanitizedSvg(qrContainer, svg);
            // Make SVG responsive
            const svgEl = qrContainer.querySelector('svg');
            if (svgEl) {
                svgEl.removeAttribute('width');
                svgEl.removeAttribute('height');
                svgEl.style.width = '220px';
                svgEl.style.height = '220px';
            }

            const hint = el('div', {
                style: 'font-family:var(--mono); font-size:var(--text-xs); color:var(--text-dim); margin-top:0.5rem;',
            }, [text('Scan with your phone camera to open the app with auth')]);

            const closeBtn = el('button', {
                class: 'btn btn--primary settings-block-btn',
                type: 'button',
            }, [text('Close')]);

            card.append(el('div', { class: 'modal-body' }, [title, qrContainer, hint, closeBtn]));
            overlay.append(card);
            document.body.append(overlay);

            const close = () => overlay.remove();
            closeBtn.addEventListener('click', close);
            overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
            document.addEventListener('keydown', function esc(e) {
                if (e.key === 'Escape') { close(); document.removeEventListener('keydown', esc); }
            });
        } catch (e) {
            console.error('QR code failed:', e);
        }
        btn.disabled = false;
        btn.textContent = 'Show QR Code';
    });

    return btn;
}

// --- Revoke Remote Access button ---

// --- Token reveal + copy ---

/* Copy with a fallback, because the primary path is not always available where
   it matters most. navigator.clipboard requires a secure context, and a LAN box
   served over a self-signed certificate does not reliably qualify on iOS — the
   exact device this button exists for. execCommand is deprecated and still the
   only thing that works there. */
async function _copyText(value, srcInput) {
    try {
        await navigator.clipboard.writeText(value);
        return true;
    } catch { /* fall through */ }
    try {
        srcInput.removeAttribute('readonly');
        srcInput.select();
        srcInput.setSelectionRange(0, value.length);
        const ok = document.execCommand('copy');
        srcInput.setAttribute('readonly', '');
        return ok;
    } catch {
        return false;
    }
}

/* Shared by "Show Token" and by the confirmation that follows a regenerate —
   after rotating you want the new token in front of you, not a second click
   away. */
function _openTokenOverlay(token, { title, note }) {
    const overlay = el('div', { class: 'modal-overlay' });
    // Wide enough for a 43-char urlsafe token at 16px mono. Narrower and the
    // value scrolls out of sight, which defeats the point of showing it.
    const card = el('div', { class: 'modal-card', style: 'max-width:520px;' });

    const field = el('input', {
        type: 'text',
        readonly: '',
        value: token,
        // 16px is not cosmetic: iOS zooms the page in on focus for any input
        // below it and never zooms back.
        style: 'width:100%; font-family:var(--mono); font-size:16px; padding:0.5rem;'
             + 'background:var(--bg-surface); color:var(--text-bright);'
             + 'border:1px solid var(--border); border-radius:var(--radius);',
    });
    field.addEventListener('focus', () => field.select());

    const copyBtn = el('button', { class: 'btn btn--secondary', type: 'button' }, [text('Copy')]);
    copyBtn.addEventListener('click', async () => {
        const ok = await _copyText(token, field);
        copyBtn.textContent = ok ? 'Copied' : 'Select and copy manually';
        setTimeout(() => { copyBtn.textContent = 'Copy'; }, 2000);
    });

    const closeBtn = el('button', { class: 'btn btn--primary', type: 'button' }, [text('Done')]);

    const row = el('div', { class: 'settings-btn-row' }, [copyBtn, closeBtn]);

    card.append(el('div', { class: 'modal-body' }, [
        el('h2', { style: 'font-size:var(--text-lg); margin-bottom:0.75rem;' }, [text(title)]),
        el('p', {
            style: 'font-family:var(--mono); font-size:var(--text-sm); color:var(--text-dim);'
                 + 'margin-bottom:1rem; line-height:1.5;',
        }, [text(note)]),
        field,
        row,
    ]));
    overlay.append(card);
    document.body.append(overlay);

    const close = () => overlay.remove();
    closeBtn.addEventListener('click', close);
    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    document.addEventListener('keydown', function esc(e) {
        if (e.key === 'Escape') { close(); document.removeEventListener('keydown', esc); }
    });
}

function _buildShowTokenButton() {
    const btn = el('button', { class: 'btn btn--secondary', type: 'button' }, [text('Show Token')]);

    btn.addEventListener('click', async () => {
        btn.disabled = true;
        const label = btn.textContent;
        btn.textContent = 'Loading\u2026';
        try {
            const data = await get('/api/settings/auth-token');
            if (!data.token) {
                notify('error', 'No access token is set — enable Network mode first.');
                return;
            }
            _openTokenOverlay(data.token, {
                title: 'Access Token',
                note: 'Paste this into the sign-in box on another device. Anyone holding it '
                    + 'has full access to this agent — treat it like a password.',
            });
        } catch (e) {
            notify('error', `Could not read the token: ${e.message}`);
        } finally {
            btn.disabled = false;
            btn.textContent = label;
        }
    });

    return btn;
}

// --- Regenerate token (destructive) ---

function _buildRegenerateButton() {
    const btn = el('button', { class: 'btn btn--danger', type: 'button' }, [text('Regenerate Token')]);

    btn.addEventListener('click', () => {
        const overlay = el('div', { class: 'modal-overlay' });
        const card = el('div', { class: 'modal-card', style: 'max-width:380px;' });
        const title = el('h2', {
            style: 'font-size:var(--text-lg); margin-bottom:0.75rem;',
        }, [text('Regenerate access token?')]);
        const body = el('p', {
            style: 'font-family:var(--mono); font-size:var(--text-sm); color:var(--text-dim);'
                 + 'margin-bottom:1.25rem; line-height:1.5;',
        }, [text(
            'Every other signed-in device is signed out immediately — phones, tablets, '
            + 'and any QR link or shared URL you handed out. They will each need the new '
            + 'token to get back in. This browser stays signed in.'
        )]);
        const btnRow = el('div', { class: 'settings-btn-row settings-btn-row--flush' });
        const cancelBtn = el('button', { class: 'btn btn--secondary', type: 'button' }, [text('Cancel')]);
        const confirmBtn = el('button', { class: 'btn btn--danger', type: 'button' }, [text('Regenerate')]);

        btnRow.append(cancelBtn, confirmBtn);
        const cardBody = el('div', { class: 'modal-body' }, [title, body, btnRow]);
        card.append(cardBody);
        overlay.append(card);
        document.body.append(overlay);

        const close = () => overlay.remove();
        cancelBtn.addEventListener('click', close);
        overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
        document.addEventListener('keydown', function esc(e) {
            if (e.key === 'Escape') { close(); document.removeEventListener('keydown', esc); }
        });

        confirmBtn.addEventListener('click', async () => {
            confirmBtn.disabled = true;
            confirmBtn.textContent = 'Regenerating\u2026';
            try {
                const data = await post('/api/settings/auth-token/regenerate');
                // Adopt the new token here first. The old one is dead the moment
                // the server saves it, so without this the browser that pressed
                // the button is the next thing to be signed out.
                if (data.token) setAuthToken(data.token);
                close();
                _openTokenOverlay(data.token, {
                    title: 'New access token',
                    note: 'All other devices are now signed out. Copy this to sign them back '
                        + 'in, or use Show QR Code.',
                });
            } catch (e) {
                confirmBtn.disabled = false;
                confirmBtn.textContent = 'Regenerate';
                let errEl = card.querySelector('.revoke-error');
                if (!errEl) {
                    errEl = el('div', {
                        class: 'revoke-error',
                        role: 'alert',
                        style: 'color:var(--error); font-family:var(--mono);'
                             + 'font-size:var(--text-xs); margin-top:0.75rem;',
                    });
                    // Inside the body, so it inherits the same padding as
                    // everything else in the dialog.
                    cardBody.append(errEl);
                }
                errEl.textContent = `Error: ${e.message}`;
            }
        });
    });

    return btn;
}

// --- Allowed Origins list editor ---

let _corsOrigins = [];

function _buildOriginsEditor(origins) {
    _corsOrigins = [...origins];
    const locked = _isLocked('cors_origins');
    const container = el('div', { id: 'origins-editor', ...(locked ? { class: 'setting-locked' } : {}) });

    function render() {
        clear(container);
        const list = el('div', { style: 'display:flex; flex-direction:column; gap:0.25rem; margin-bottom:0.5rem;' });

        for (let i = 0; i < _corsOrigins.length; i++) {
            const idx = i;
            const row = el('div', {
                style: 'display:flex; align-items:center; gap:0.4rem;',
            });
            const label = el('span', {
                style: 'font-family:var(--mono); font-size:var(--text-sm); color:var(--text); flex:1; '
                     + 'overflow:hidden; text-overflow:ellipsis; white-space:nowrap;',
            }, [text(_corsOrigins[idx])]);
            const removeBtn = el('button', {
                class: 'btn btn--danger btn--icon',
                type: 'button',
                title: 'Remove',
                'aria-label': `Remove the allowed origin ${_corsOrigins[idx]}`,
            }, [text('\u00d7')]);
            removeBtn.addEventListener('click', () => {
                _corsOrigins.splice(idx, 1);
                render();
            });
            row.append(label);
            if (!locked) row.append(removeBtn);
            list.append(row);
        }

        if (_corsOrigins.length === 0) {
            list.append(el('span', {
                style: 'font-family:var(--mono); font-size:var(--text-xs); color:var(--text-faint);',
            }, [text('No custom origins. Defaults to same-origin only.')]));
        }

        // Locked by the server: show the list, offer no edit, say why.
        if (locked) {
            container.append(list, el('span', { class: 'setting-locked-note' }, [text(LOCKED_NOTE)]));
            return;
        }

        const addRow = el('div', { style: 'display:flex; gap:0.4rem;' });
        const input = el('input', {
            type: 'text',
            placeholder: 'https://your-server-ip:8090',
            style: 'flex:1; font-family:var(--mono); font-size:var(--text-sm); '
                 + 'padding:0.3rem 0.5rem; background:var(--bg-surface); border:1px solid var(--border); '
                 + 'border-radius:var(--radius); color:var(--text); outline:none;',
        });
        const addBtn = el('button', { class: 'btn btn--secondary btn--sm', type: 'button' }, [text('Add')]);

        function addOrigin() {
            const val = input.value.trim();
            if (!val) return;
            // Basic validation: must start with http:// or https://
            if (!val.match(/^https?:\/\/.+/)) {
                input.style.borderColor = 'var(--error)';
                setTimeout(() => { input.style.borderColor = ''; }, 1500);
                return;
            }
            // Remove trailing slash for consistency
            const normalized = val.replace(/\/+$/, '');
            if (!_corsOrigins.includes(normalized)) {
                _corsOrigins.push(normalized);
            }
            render();
        }

        addBtn.addEventListener('click', addOrigin);
        input.addEventListener('keydown', (e) => { if (e.key === 'Enter') addOrigin(); });
        addRow.append(input, addBtn);

        container.append(list, addRow);
    }

    render();
    return container;
}

// ---------------------------------------------------------------------------
// Enter sends the message (T5)
//
// Browser-local, like Appearance: it belongs to the keyboard in front of you
// and not to the agent, so it is NOT in the settings payload and NOT in the
// dirty diff — the change takes effect the moment the box is ticked, and
// Save has nothing to do with it. The composer reads the same key and
// listens for the same event.
//
// The default has to differ by device. On a desktop Enter has always sent,
// and Shift+Enter is the newline everyone already knows. On a phone Enter IS
// the on-screen keyboard's newline key — there is a send button an inch away
// — and a message that fires the moment you reach for a second line is the
// single most expensive misfire the composer has.
// ---------------------------------------------------------------------------

const ENTER_SENDS_KEY = 'pernix:enter-sends';

/**
 * @returns {boolean} true when Enter sends and Shift+Enter adds a line;
 *          false when Enter adds a line and Ctrl/Cmd+Enter sends.
 */
export function enterSends() {
    try {
        const raw = localStorage.getItem(ENTER_SENDS_KEY);
        if (raw === '1') return true;
        if (raw === '0') return false;
    } catch { /* private mode, or storage denied — fall through to the default */ }
    return !isTouch();
}

function buildEnterSendsRow() {
    const input = el('input', { type: 'checkbox', id: 'pref-enter-sends' });
    input.checked = enterSends();
    input.addEventListener('change', () => {
        try {
            localStorage.setItem(ENTER_SENDS_KEY, input.checked ? '1' : '0');
        } catch { /* the event still fires: this session gets the new behaviour */ }
        window.dispatchEvent(new CustomEvent('pernix:enter-sends', { detail: input.checked }));
        announce(input.checked
            ? 'Enter sends the message'
            : 'Enter adds a line; Ctrl or Cmd plus Enter sends');
    });

    // Hand-built rather than buildField()'d on purpose: buildField is driven
    // by the server schema, and everything it builds is collected into the
    // save payload by key. This row has no server key to collect.
    return el('div', { class: 'setting-row setting-row-bool', 'data-key': 'enter_sends' }, [
        el('div', { class: 'setting-label-cell' }, [
            el('span', { class: 'setting-label-line' }, [
                el('label', { for: 'pref-enter-sends' }, [text('Enter sends the message')]),
            ]),
            el('span', { class: 'setting-hint' }, [text(
                'Off: Enter adds a line and Ctrl/Cmd+Enter sends. '
                + 'On by default with a mouse, off on touch.')]),
        ]),
        input,
    ]);
}

// The section is named for where its settings LIVE, not for what they do.
// Both of them are localStorage on this device: nothing here is in the
// settings payload, nothing here is in the dirty diff, and Save does not
// touch either one. Under the old "Appearance" heading the Enter-sends row
// looked like one more server preference that had wandered into the wrong
// group — and a preference that quietly does not sync is worse than one that
// says so, because the first you hear of it is the other device behaving
// differently.
function buildThisBrowserSection() {
    // Applied by theme.js, which reads the same key.
    const select = el('select', {
        id: 'setting-appearance',
        'aria-label': 'Appearance',
    }, [
        el('option', { value: 'system' }, [text('System')]),
        el('option', { value: 'dark' }, [text('Dark')]),
        el('option', { value: 'light' }, [text('Light')]),
    ]);
    select.value = getTheme();
    select.addEventListener('change', () => {
        setTheme(select.value);
        announce(`Appearance set to ${select.options[select.selectedIndex].text}`);
    });

    const row = el('div', { class: 'setting-row', 'data-key': 'appearance' }, [
        el('div', { class: 'setting-label-cell' }, [
            el('span', { class: 'setting-label-line' }, [
                el('label', { for: 'setting-appearance' }, [text('Appearance')]),
            ]),
        ]),
        select,
    ]);

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('This browser'),
            buildHelpIcon('Dark is the default. System follows the operating system\'s '
                + 'light/dark setting. Enter sends is on by default with a mouse and '
                + 'off on touch, where Enter is the on-screen keyboard\'s newline key.'),
        ]),
        // Visible, not folded behind "What's this?": it is the reason the
        // section exists, and a reader who has to open it has already made
        // the assumption it is there to correct.
        el('p', { class: 'settings-section-desc' }, [text(
            'Stored in this browser only — not synced to the server or to your '
            + 'other devices, and not part of Save.')]),
        row,
        buildEnterSendsRow(),
    ]);
}

// ---------------------------------------------------------------------------
// Notification tiers, per area
//
// notify_tier_overrides is one dict-valued setting: {area or category: tier}.
// Each area gets a row of its own, and "Default" simply leaves the area out.
// Category-level keys (a full name like "jobs.test_failed") have no row: they are
// carried through a save untouched, so hand-tuning in settings.json survives
// the modal. The default tiers come from the server (GET /api/settings
// notify_areas, built from the registry); the labels are UI copy and live here.
// ---------------------------------------------------------------------------

const NOTIFY_AREA_LABELS = {
    agent: ['Agent messages', 'The agent telling you something with notify_user'],
    external: ['External messages', 'Messages from outside services and integrations'],
    sessions: ['Sessions', 'A turn that ran out of goal budget or errored, or a session busy for over a day'],
    jobs: ['Scheduled jobs', 'Job failures, test runs, and jobs left uncertain by a restart'],
    reminders: ['Reminders and timers', 'A reminder or timer you asked for has come due'],
    skills: ['Skills', 'Rollbacks, auto-applied proposals and skills at their size cap'],
    review: ['Waiting for review', 'The one "N skill proposals wait for your decision" item'],
    dream: ['Dreaming', 'Corrections applied, credential-like text found, and stalled queues'],
    spaces: ['Spaces', 'New space suggestions'],
    system: ['System health', 'Model fallback, embeddings, MCP, search keys, memory and storage size, rejected push'],
};

const NOTIFY_TIER_OPTIONS = [
    { value: '', label: 'Default' },
    { value: 'interrupt', label: 'Interrupt (badge + phone)' },
    { value: 'bell', label: 'Bell (quiet)' },
    { value: 'log', label: 'Log only' },
    { value: 'drop', label: 'Off (don\u2019t record)' },
];

const NOTIFY_TIER_NAMES = { interrupt: 'interrupt', bell: 'bell', log: 'log only', drop: 'off' };

let _notifyAreas = {};  // area -> {default_tiers, categories}, from GET /api/settings

function _stableJson(obj) {
    return JSON.stringify(Object.keys(obj || {}).sort().map(k => [k, obj[k]]));
}

// Only well-formed entries count: a hand-edited settings.json holding a
// tier this client cannot show must not open the modal already dirty.
function _cleanTiers(obj) {
    return Object.fromEntries(Object.entries(obj || {}).filter(([, v]) => v in NOTIFY_TIER_NAMES));
}

function _collectTierOverrides() {
    const areas = Object.keys(_notifyAreas);
    if (!areas.length || !document.getElementById(`setting-notify-tier-${areas[0]}`)) return null;
    const out = {};
    // Category-level overrides have no row; keep them as they are.
    for (const [k, v] of Object.entries(_cleanTiers(_original.notify_tier_overrides))) {
        if (!(k in _notifyAreas)) out[k] = v;
    }
    for (const area of areas) {
        const sel = document.getElementById(`setting-notify-tier-${area}`);
        if (sel && sel.value) out[area] = sel.value;
    }
    return out;
}

function buildNotifyTierRows(settings) {
    _notifyAreas = settings.notify_areas || {};
    const areas = Object.keys(_notifyAreas);
    // An older server publishes no registry: no rows rather than rows that
    // cannot say what Default means.
    if (!areas.length || !('notify_tier_overrides' in settings)) return null;
    const saved = settings.notify_tier_overrides || {};

    const rows = areas.map(area => {
        const [label, blurb] = NOTIFY_AREA_LABELS[area] || [area, ''];
        const info = _notifyAreas[area] || {};
        const defaults = (info.default_tiers || []).map(t => NOTIFY_TIER_NAMES[t] || t).join(' / ');
        const cats = (info.categories || []).filter(c => c in saved);
        let hint = `${blurb ? blurb + '. ' : ''}Default: ${defaults || 'bell'}.`;
        if (cats.length) {
            hint += ` ${cats.length} categor${cats.length === 1 ? 'y here has' : 'ies here have'} a `
                + 'per-category override in settings.json, which wins over this row.';
        }
        const id = `setting-notify-tier-${area}`;
        const select = el('select', { id },
            NOTIFY_TIER_OPTIONS.map(o => el('option', { value: o.value }, [text(o.label)])));
        select.value = saved[area] || '';
        return el('div', { class: 'setting-row', id: `row-notify-tier-${area}`, 'data-key': `notify_tier_overrides ${area}` }, [
            el('div', { class: 'setting-label-cell' }, [
                el('span', { class: 'setting-label-line' }, [el('label', { for: id }, [text(label)])]),
                el('span', { class: 'setting-hint' }, [text(hint)]),
            ]),
            select,
        ]);
    });
    return el('div', { class: 'settings-notify-tiers' }, rows);
}

function buildNotificationsSection() {
    const perm = getPermission();
    const statusText = { granted: 'Enabled', denied: 'Blocked by browser', default: 'Not enabled', unsupported: 'Not supported' }[perm] || perm;
    const statusColor = perm === 'granted' ? 'var(--success)' : perm === 'denied' ? 'var(--error)' : 'var(--text-dim)';

    const statusEl = el('span', { style: `color:${statusColor}; font-size:var(--text-sm);` }, [text(statusText)]);
    const row = el('div', { class: 'setting-row', 'data-key': 'browser_notifications' }, [
        el('div', { class: 'setting-label-cell' }, [
            el('span', { class: 'setting-label-line' }, [el('label', {}, [text('Browser Notifications')])]),
        ]),
        el('div', { style: 'display:flex; align-items:center; gap:0.75rem;' }, [statusEl]),
    ]);

    const children = [el('h3', {}, [text('Notifications'), buildHelpIcon('System notifications let the agent alert you even when this tab is not in focus. Click a notification to jump to the originating session.')]), row];

    if (perm === 'default') {
        const btn = el('button', { class: 'btn btn--secondary settings-block-btn', type: 'button' }, [text('Enable Notifications')]);
        btn.addEventListener('click', async () => {
            const granted = await requestPermission();
            statusEl.textContent = granted ? 'Enabled' : 'Permission denied';
            statusEl.style.color = granted ? 'var(--success)' : 'var(--error)';
            if (granted) btn.remove();
        });
        children.push(btn);
    } else if (perm === 'denied') {
        children.push(el('p', { style: 'font-size:var(--text-sm); color:var(--text-dim); margin-top:0.4rem;' }, [
            text('Notifications are blocked. To enable, click the lock icon in your browser\'s address bar and allow notifications for this site.'),
        ]));
    }

    return el('div', { class: 'settings-section' }, children);
}

function buildSessionCleanupSection() {
    const daysInput = el('input', {
        type: 'number', min: '0', value: '7',
        id: 'setting-cleanup-keep-days',
    });
    const minInput = el('input', {
        type: 'number', min: '0', value: '5',
        id: 'setting-cleanup-keep-min',
    });

    // The preview used to be a reimplementation: fetch a thousand sessions and
    // re-derive the server's selection in the browser. It drifted the moment
    // the server learned to skip anything — a space session, a cron session —
    // and the number it showed was then confidently wrong. Ask the endpoint
    // that does the deleting what it would delete. (Contract: POST with
    // dry_run:true, which selects but removes nothing.)
    const previewEl = el('div', {
        style: 'font-size:var(--text-sm); color:var(--text-dim); margin-top:0.5rem;',
    });
    previewEl.hidden = true;

    function _params() {
        return {
            keep_days: Math.max(0, parseInt(daysInput.value || '0', 10)),
            keep_min: Math.max(0, parseInt(minInput.value || '0', 10)),
        };
    }

    // "Leaving 3 pinned, 47 in spaces and 612 automation sessions alone" —
    // the sentence that explains why the number is smaller than the age
    // cutoff alone would suggest.
    function _skippedSentence(skipped) {
        const parts = [];
        if (skipped?.pinned) parts.push(`${skipped.pinned} pinned`);
        if (skipped?.in_space) parts.push(`${skipped.in_space} in spaces`);
        if (skipped?.other_types) parts.push(`${skipped.other_types} automation session${skipped.other_types === 1 ? '' : 's'}`);
        if (!parts.length) return '';
        const list = parts.length > 1
            ? `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`
            : parts[0];
        return `Leaving ${list} alone.`;
    }

    function _renderPreview(result) {
        clear(previewEl);
        previewEl.hidden = false;
        previewEl.style.color = 'var(--text-dim)';

        const n = result.would_delete || 0;
        previewEl.appendChild(el('div', { style: 'color:var(--text);' }, [
            text(n === 0
                ? `Nothing to prune — no plain chats older than ${result.keep_days} day${result.keep_days === 1 ? '' : 's'} past the keep-${result.keep_min} floor.`
                : `${n} session${n === 1 ? '' : 's'} would be deleted, out of ${result.candidates} older than ${result.keep_days} day${result.keep_days === 1 ? '' : 's'}.`),
        ]));

        const skipped = _skippedSentence(result.skipped);
        if (skipped) previewEl.appendChild(el('div', {}, [text(skipped)]));

        // The titles matter more than the count: recognising one is how you
        // find out the cutoff is wrong before the delete, not after.
        const sample = result.sample || [];
        if (sample.length) {
            previewEl.appendChild(el('ul', {
                style: 'margin:0.35rem 0 0; padding-left:1.1rem; list-style:disc;',
            }, sample.slice(0, 5).map(s => el('li', {}, [
                text(s.title || 'Untitled'),
                el('span', { style: 'color:var(--text-faint);' }, [
                    text(`  ${s.message_count ?? 0} message${s.message_count === 1 ? '' : 's'}`),
                ]),
            ]))));
            if (n > sample.length) {
                previewEl.appendChild(el('div', { style: 'color:var(--text-faint);' }, [
                    text(`…and ${n - sample.length} more.`),
                ]));
            }
        }
    }

    function _renderPreviewError(message) {
        clear(previewEl);
        previewEl.hidden = false;
        previewEl.style.color = 'var(--error)';
        previewEl.appendChild(text(message));
    }

    const previewBtn = el('button', { class: 'btn btn--secondary', type: 'button' }, [text('Preview')]);
    previewBtn.addEventListener('click', async () => {
        previewBtn.disabled = true;
        try {
            _renderPreview(await post('/api/sessions/purge', { ..._params(), dry_run: true }));
        } catch (e) {
            _renderPreviewError(`Preview failed: ${e.message || e}`);
        } finally {
            previewBtn.disabled = false;
        }
    });

    const pruneBtn = el('button', { class: 'btn btn--danger', type: 'button' }, [text('Prune now')]);
    pruneBtn.addEventListener('click', async () => {
        pruneBtn.disabled = true;
        previewBtn.disabled = true;
        try {
            // Always re-run the dry run rather than trusting a stale preview:
            // the inputs may have changed since, and the confirmation names
            // the number it is about to delete.
            const plan = await post('/api/sessions/purge', { ..._params(), dry_run: true });
            _renderPreview(plan);
            const n = plan.would_delete || 0;
            if (!n) return;

            // A browser confirm() cannot say which sessions, cannot be styled
            // to look like a deletion, and on some platforms is suppressed
            // entirely — the one dialog where that matters most. (S2)
            const go = await confirmDanger({
                title: `Delete ${n} session${n === 1 ? '' : 's'}?`,
                body: [
                    `Plain chats older than ${plan.keep_days} day${plan.keep_days === 1 ? '' : 's'} go, `
                    + `except the ${plan.keep_min} most recent of those.`,
                    _skippedSentence(plan.skipped) || 'Nothing is being skipped.',
                    'Their messages go with them, and so do any worker sessions they started. '
                    + 'This cannot be undone.',
                ],
                verb: `Delete ${n}`,
                cancelLabel: 'Keep them',
            });
            if (!go) {
                previewEl.appendChild(el('div', {}, [text('Cancelled — nothing was deleted.')]));
                return;
            }
            const result = await post('/api/sessions/purge', { ..._params(), dry_run: false });
            clear(previewEl);
            previewEl.hidden = false;
            previewEl.style.color = 'var(--success)';
            previewEl.appendChild(text(`Pruned ${result.purged} session${result.purged === 1 ? '' : 's'}.`));
            notify('success', `Pruned ${result.purged} session${result.purged === 1 ? '' : 's'}`);
        } catch (e) {
            _renderPreviewError(`Prune failed: ${e.message || e}`);
            notify('error', 'Prune failed');
        } finally {
            pruneBtn.disabled = false;
            previewBtn.disabled = false;
        }
    });

    const actionRow = el('div', {
        style: 'display:flex; gap:0.5rem; margin-top:0.6rem;',
    }, [previewBtn, pruneBtn]);

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Session cleanup'),
            buildHelpIcon(
                'Permanently delete old plain chats to keep the database tidy. '
                + '"Older than" sets the age cutoff (sessions whose updated_at is past this many days are candidates). '
                + '"Always keep" preserves the N most recent of those candidates as a safety floor. '
                + 'Only ordinary chats are ever eligible: pinned sessions, anything in a space, and every automation '
                + 'session (workers, cron, idle work) are skipped, and each of those has its own retention. '
                + 'Worker sessions cascade with the parent chat that spawned them.'
            ),
        ]),
        el('p', {
            style: 'font-size:var(--text-sm); color:var(--text-dim); margin:0 0 0.6rem;',
        }, [text(
            'This only ever touches plain chats. Pinned sessions, anything filed in a space, and '
            + 'automation sessions are left alone — Preview says how many that is.',
        )]),
        el('div', { class: 'setting-row' }, [
            el('label', { for: 'setting-cleanup-keep-days' }, [text('Older than (days)')]),
            daysInput,
        ]),
        el('div', { class: 'setting-row' }, [
            el('label', { for: 'setting-cleanup-keep-min' }, [text('Always keep (most recent old)')]),
            minInput,
        ]),
        actionRow,
        previewEl,
    ]);
}

// ---------------------------------------------------------------------------
// Storage tab
// ---------------------------------------------------------------------------
//
// Everything that answers "why is this thing so big, and what can I get back"
// in one place. It used to be nowhere: the only cleanup control lived at the
// bottom of Environment & network, under the SSL settings, where the owner of
// the box could not find it and the numbers it was acting on were invisible.

// Session types the ledger has a name for. Anything else — a type added later,
// a hand-written row — renders under its own key rather than being dropped or
// lumped into "other", because a ledger that quietly omits rows is worse than
// one with an unfamiliar word in it.
const SESSION_TYPE_LABELS = {
    normal: 'Plain chats',
    worker: 'Workers',
    cron: 'Scheduled runs',
    snooze: 'Idle work',
    rlm: 'Large-input runs',
    dream: 'Dream sessions',
};

function _typeLabel(key) {
    return SESSION_TYPE_LABELS[key] || (key.charAt(0).toUpperCase() + key.slice(1));
}

// One line of the ledger. `.setting-row` is the settings modal's own
// label-left / value-right row, so the ledger lines up with every other
// control on the page without a stylesheet of its own — and the settings
// search, which walks `.setting-row`, finds these too.
//
// The inline flex overrides compact.css, which stacks `.setting-row` below
// 640px so a full-width input has room to be full-width. A ledger line is a
// label and a number: stacked, every row doubles in height to put "12" on
// its own line under "Total sessions", and a twelve-row ledger stops fitting
// on a phone at all.
function _ledgerRow(label, value, { strong = false, hint = '' } = {}) {
    const left = hint
        ? el('div', {
            class: 'setting-label-cell',
            style: 'flex:1 1 auto; min-width:0; width:auto;',
        }, [
            el('label', {}, [text(label)]),
            el('div', {
                style: 'font-size:var(--text-xs); color:var(--text-faint); overflow-wrap:anywhere;',
            }, [text(hint)]),
        ])
        : el('label', { style: 'flex:1 1 auto; min-width:0;' }, [text(label)]);
    return el('div', {
        class: 'setting-row',
        style: 'flex-direction:row; flex-wrap:nowrap; align-items:baseline; '
            + 'justify-content:space-between; gap:var(--sp-3);',
    }, [
        left,
        el('span', {
            style: 'flex:0 0 auto; white-space:nowrap; font-size:var(--text-sm); '
                + `font-variant-numeric:tabular-nums; color:var(--${strong ? 'text' : 'text-dim'});`
                + (strong ? ' font-weight:500;' : ''),
        }, [text(value)]),
    ]);
}

function _statusLine() {
    const line = el('div', {
        style: 'font-size:var(--text-sm); color:var(--text-dim); margin-top:0.5rem;',
    });
    line.hidden = true;
    return line;
}

function _say(line, message, tone = 'dim') {
    clear(line);
    line.hidden = false;
    line.style.color = tone === 'dim' ? 'var(--text-dim)' : `var(--${tone})`;
    line.appendChild(text(message));
}

function _buildSessionsLedger(sessions) {
    const rows = [_ledgerRow('Total sessions', String(sessions.total ?? 0), { strong: true })];
    // Biggest first. The server sorts by key for a stable payload; here the
    // question is "what is filling this up", and alphabetical order answers
    // a different one.
    const byType = Object.entries(sessions.by_type || {})
        .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    for (const [key, count] of byType) {
        rows.push(_ledgerRow(_typeLabel(key), String(count)));
    }
    rows.push(_ledgerRow('Pinned', String(sessions.pinned ?? 0)));
    rows.push(_ledgerRow('In spaces', String(sessions.in_spaces ?? 0)));
    // null means the schema has no archive column yet — not zero archived.
    // A count, not a link: the archive is a place in the sidebar, and a row
    // that navigates out of Settings from inside a ledger is a trap.
    if (sessions.archived != null) {
        rows.push(_ledgerRow('Archived', String(sessions.archived), {
            hint: 'Out of the sidebar with every message kept — still counted above under their kind',
        }));
    }

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Sessions'),
            buildHelpIcon(
                'Every row in the sessions table, by kind. Pinned, archived and in-a-space are '
                + 'counted again here — they are flags on a session, not kinds of their own. '
                + 'Automation sessions (workers, scheduled runs, idle work) each have their '
                + 'own retention and are never touched by the cleanup below.'
            ),
        ]),
        ...rows,
    ]);
}

// The Archive block: the two knobs, and a way to try each of them.
//
// Both settings are ordinary declarative fields — they are saved by the same
// Save button as everything else on the page — so what this adds is the part a
// settings form cannot do. A retention horizon is a number whose only
// interesting property is which of *your* conversations it catches, and the
// form can only tell you it is between 0 and 3650. Each knob gets a button
// that runs the sweep the setting schedules, against the value in the box
// right now rather than the one on disk: typing 60 and pressing it answers
// "what does 60 do here?" before 60 is committed to anything.
//
// The value is read out of the input at click time for exactly that reason.
// Reading the saved setting instead would make the button answer a question
// about a number the user has already stopped looking at.
function _archiveDays(section, key) {
    const input = section.querySelector(`#setting-${key}`);
    const n = parseInt((input && input.value) || '', 10);
    return Number.isFinite(n) && n > 0 ? n : 0;
}

function _days(n) {
    return `${n} day${n === 1 ? '' : 's'}`;
}

function _chats(n) {
    return `${n} chat${n === 1 ? '' : 's'}`;
}

/** Up to five titles under a preview sentence. The count says how much; the
 *  titles are what tells you the horizon is wrong before you agree to it. */
function _sampleTitles(sample, total) {
    const shown = (sample || []).slice(0, 5);
    if (!shown.length) return [];
    const nodes = [el('ul', {
        style: 'margin:0.35rem 0 0; padding-left:1.1rem; list-style:disc;',
    }, shown.map(s => el('li', {}, [text(s.title || 'Untitled')])))];
    if (total > shown.length) {
        nodes.push(el('div', { style: 'color:var(--text-faint);' }, [
            text(`…and ${total - shown.length} more.`),
        ]));
    }
    return nodes;
}

// Called once, not per render: the declarative section is a single node that
// every refresh re-appends, so appending the controls inside `render` would
// stack a second pair of buttons under it every time an action finished.
// Returns the flash applier the ledger's refresh uses to put an action's
// result back on screen after the rebuild that action triggered.
function _wireArchiveBlock(section, onDone) {
    const status = _statusLine();

    function _preview(message, sample, total) {
        clear(status);
        status.hidden = false;
        status.style.color = 'var(--text-dim)';
        status.appendChild(el('div', { style: 'color:var(--text);' }, [text(message)]));
        for (const node of _sampleTitles(sample, total)) status.appendChild(node);
    }

    const archiveBtn = el('button', {
        class: 'btn btn--secondary settings-block-btn', type: 'button',
    }, [icon('archive', { size: 12 }), text('Archive idle chats now')]);

    archiveBtn.addEventListener('click', async () => {
        const days = _archiveDays(section, 'session_archive_idle_days');
        archiveBtn.disabled = true;
        try {
            if (!days) {
                _say(status, 'Set a number of days above first — 0 means never archive.');
                return;
            }
            // Ask the endpoint that does the archiving what it would archive.
            // The dry run computes exactly the set the real call then takes,
            // so the number in the dialog is a promise and not an estimate.
            const plan = await post('/api/sessions/archive-idle', { days, dry_run: true });
            const n = plan.count || 0;
            if (!n) {
                _say(status, `Nothing to archive — no chat has been idle for more than ${_days(days)}.`);
                return;
            }
            _preview(`${_chats(n)} idle for more than ${_days(days)} would be archived.`, plan.sample, n);
            const go = await confirmDanger({
                title: `Archive ${_chats(n)}?`,
                body: [
                    `Every chat untouched for more than ${_days(days)} leaves the sidebar. `
                    + 'Pinned chats stay; chats in a space are archived too.',
                    'Nothing is deleted. They keep every message, stay searchable, and come '
                    + 'back on one click from Archived in the sidebar.',
                ],
                verb: `Archive ${n}`,
                cancelLabel: 'Leave them',
            });
            if (!go) {
                _say(status, 'Cancelled — nothing was archived.');
                return;
            }
            const result = await post('/api/sessions/archive-idle', { days, dry_run: false });
            notify('success', `Archived ${_chats(result.count || 0)}`);
            onDone({
                archive: {
                    text: `Archived ${_chats(result.count || 0)} idle for more than ${_days(days)}. `
                        + 'Nothing was deleted — they are under Archived in the sidebar.',
                    tone: 'success',
                },
            });
        } catch (e) {
            _say(status, `Could not archive: ${e.message || e}`, 'error');
            notify('error', 'Could not archive the idle chats');
        } finally {
            archiveBtn.disabled = false;
        }
    });

    const pruneBtn = el('button', {
        class: 'btn btn--danger settings-block-btn', type: 'button',
    }, [icon('trash', { size: 12 }), text('Delete archived chats older than…')]);

    pruneBtn.addEventListener('click', async () => {
        const days = _archiveDays(section, 'session_delete_archived_days');
        pruneBtn.disabled = true;
        try {
            if (!days) {
                _say(status, 'Set a number of days above first — 0 keeps archived chats forever.');
                return;
            }
            const plan = await post('/api/storage/prune-archived', { days, dry_run: true });
            const n = plan.count || 0;
            if (!n) {
                _say(status, `Nothing to delete — no chat has been in the archive for more than ${_days(days)}.`);
                return;
            }
            _preview(`${_chats(n)} archived more than ${_days(days)} ago would be deleted.`, plan.sample, n);
            const go = await confirmDanger({
                title: `Delete ${_chats(n)}?`,
                body: [
                    `Every chat that has been in the archive for more than ${_days(days)} is `
                    + 'removed from the database.',
                    'Their messages go with them, and so does anything their workers wrote. '
                    + 'This is the one control here that loses transcripts, and there is no undo.',
                ],
                verb: `Delete ${n}`,
                cancelLabel: 'Keep them',
            });
            if (!go) {
                _say(status, 'Cancelled — nothing was deleted.');
                return;
            }
            const result = await post('/api/storage/prune-archived', { days, dry_run: false });
            notify('success', `Deleted ${_chats(result.count || 0)}`);
            onDone({
                archive: {
                    text: `Deleted ${_chats(result.count || 0)} that had been archived for more than ${_days(days)}.`,
                    tone: 'success',
                },
            });
        } catch (e) {
            _say(status, `Could not delete: ${e.message || e}`, 'error');
            notify('error', 'Could not delete the archived chats');
        } finally {
            pruneBtn.disabled = false;
        }
    });

    // Appended to the declarative section itself rather than wrapped around
    // it: the fields keep their ids, their reset buttons and their place in
    // the Save flow, and the buttons read the inputs sitting directly above
    // them. Re-rendering the ledger re-appends the same node, so an edit the
    // user has not saved yet survives an action that refreshes the numbers.
    section.append(el('div', {
        style: 'display:flex; flex-wrap:wrap; gap:0.5rem;',
    }, [archiveBtn, pruneBtn]), status);

    return (flash) => { if (flash) _say(status, flash.text, flash.tone); };
}

function _buildDatabaseLedger(database, onDone, flash) {
    const status = _statusLine();
    const reclaimable = database.reclaimable_bytes || 0;
    // Carried through the refresh that the action itself triggers. Without
    // this the ledger redraws with new numbers and the sentence explaining
    // where they came from disappears with the old DOM.
    if (flash) _say(status, flash.text, flash.tone);

    const compactBtn = el('button', {
        class: 'btn btn--secondary settings-block-btn', type: 'button',
    }, [icon('refresh', { size: 12 }), text('Compact database')]);

    compactBtn.addEventListener('click', async () => {
        compactBtn.disabled = true;
        _say(status, 'Compacting — this holds the database for a moment…');
        try {
            const result = await post('/api/storage/optimize', {});
            const freed = (result.bytes_before || 0) - (result.bytes_after || 0);
            if (freed > 0) notify('success', `Database compacted — ${formatBytes(freed)} freed`);
            onDone({
                database: {
                    text: freed > 0
                        ? `${formatBytes(freed)} returned to the disk — ${formatBytes(result.bytes_before)} became ${formatBytes(result.bytes_after)}.`
                        : `Nothing to reclaim — the file is still ${formatBytes(result.bytes_after)}.`,
                    tone: freed > 0 ? 'success' : 'dim',
                },
            });
        } catch (e) {
            // 409 is the expected answer while a turn is running, not a
            // failure: say what is in the way, and stay out of the error
            // colour that means something went wrong.
            if (e.status === 409) {
                _say(status, e.detail || 'A turn is running — try again when the agent is idle.', 'warning');
            } else {
                _say(status, `Could not compact: ${e.message || e}`, 'error');
                notify('error', 'Could not compact the database');
            }
        } finally {
            compactBtn.disabled = false;
        }
    });

    const rows = [
        _ledgerRow('Database file', formatBytes(database.bytes), { strong: true, hint: database.path }),
    ];
    if (database.wal_bytes) {
        rows.push(_ledgerRow('Write-ahead log', formatBytes(database.wal_bytes), {
            hint: 'Committed writes not yet folded back into the file',
        }));
    }
    rows.push(_ledgerRow('Reclaimable', formatBytes(reclaimable), {
        hint: 'Free pages inside the file — deleted rows give this up, but only compacting hands it back',
    }));

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Database'),
            buildHelpIcon(
                'Deleting sessions frees pages inside the database file; SQLite reuses them for new '
                + 'rows but never returns them to the filesystem. Compacting rebuilds the file so that '
                + 'space goes back to the disk. It holds a write lock for the whole rebuild, so it is '
                + 'refused while a turn is running.'
            ),
        ]),
        ...rows,
        compactBtn,
        status,
    ]);
}

// One ledger shape, two directories. `data/backups` is where the schedule
// writes; `data/.backups` is where it wrote before the rename, and the manual
// deploy runbook still copies a database and settings file there before every
// deploy — so it is a live directory with nobody's retention applied to it,
// and on a long-running box it can be the bigger of the two. Same
// block, same dry-run-then-confirm flow, its own `dir` on the rotate call:
// the keep count means "the newest N in this directory", never a budget
// pooled across both.
const BACKUPS_BLOCK = {
    primary: {
        title: 'Backups',
        flashKey: 'backups',
        help: 'A snapshot of the database and the memory corpus, taken daily. backup_keep_count '
            + 'sets how many are retained; rotation counts every snapshot in the directory, '
            + 'including ones written under the older naming schemes earlier versions used.',
    },
    legacy: {
        title: 'Pre-deploy copies (legacy)',
        flashKey: 'legacyBackups',
        help: 'The directory backups lived in before it was renamed. Nothing schedules these, but '
            + 'a start-up path that predates the rename still drops a copy of the database and of '
            + 'settings.json here every time the server boots — so it keeps growing, and until now '
            + 'nothing ever swept it. The same keep count applies, counted separately from the '
            + 'directory above.',
    },
};

function _buildBackupsLedger(backups, onDone, flash, which = 'primary') {
    const { title, help, flashKey } = BACKUPS_BLOCK[which] || BACKUPS_BLOCK.primary;
    const status = _statusLine();
    const beyond = backups.beyond_keep || [];
    const beyondBytes = beyond.reduce((n, f) => n + (f.bytes || 0), 0);
    if (flash) _say(status, flash.text, flash.tone);

    const rows = [
        _ledgerRow('Snapshots', String(backups.count ?? 0), { strong: true, hint: backups.dir }),
        _ledgerRow('On disk', formatBytes(backups.bytes)),
        _ledgerRow('Keeping', backups.keep > 0
            ? `the newest ${backups.keep}`
            : 'scheduled backups are off'),
        _ledgerRow('Last backup', backups.last_backup_at
            ? new Date(backups.last_backup_at).toLocaleString()
            : 'never'),
    ];

    const children = [
        el('h3', {}, [text(title), buildHelpIcon(help)]),
        ...rows,
    ];

    if (beyond.length) {
        children.push(el('div', {
            style: 'font-size:var(--text-sm); color:var(--text-dim); margin-top:0.6rem;',
        }, [text(
            `${beyond.length} snapshot${beyond.length === 1 ? ' is' : 's are'} past the keep count, `
            + `holding ${formatBytes(beyondBytes)}:`,
        )]));
        children.push(el('ul', {
            style: 'margin:0.35rem 0 0; padding-left:1.1rem; list-style:disc; '
                + 'font-size:var(--text-sm); color:var(--text-dim); max-height:12rem; overflow-y:auto;',
        }, beyond.map(f => el('li', {}, [
            text(f.name),
            el('span', { style: 'color:var(--text-faint);' }, [text(`  ${formatBytes(f.bytes)}`)]),
        ]))));

        const rotateBtn = el('button', {
            class: 'btn btn--danger settings-block-btn', type: 'button',
        }, [icon('trash', { size: 12 }), text('Rotate now')]);

        rotateBtn.addEventListener('click', async () => {
            rotateBtn.disabled = true;
            try {
                // Ask the server what it would remove before asking the user
                // to agree to it. The list on screen may be a minute old; the
                // dialog names what is about to happen, not what was.
                const plan = await post('/api/storage/backups/rotate', { dry_run: true, dir: which });
                const names = plan.removed || [];
                if (!names.length) {
                    onDone({ [flashKey]: { text: 'Nothing to rotate — every snapshot is within the keep count.' } });
                    return;
                }
                _say(
                    status,
                    `Would remove ${names.length} snapshot${names.length === 1 ? '' : 's'} `
                    + `(${formatBytes(plan.bytes_freed)}): ${names.join(', ')}`,
                );
                const go = await confirmDanger({
                    title: `Delete ${names.length} snapshot${names.length === 1 ? '' : 's'}?`,
                    body: [
                        `${formatBytes(plan.bytes_freed)} goes back to the disk. `
                        + `The newest ${plan.kept} snapshot${plan.kept === 1 ? '' : 's'} stay.`,
                        'These are backups. Deleting them is the one action here that cannot be '
                        + 'undone by taking another one.',
                    ],
                    verb: `Delete ${names.length}`,
                    cancelLabel: 'Keep them',
                });
                if (!go) {
                    _say(status, 'Cancelled — nothing was deleted.');
                    return;
                }
                const result = await post('/api/storage/backups/rotate', { dry_run: false, dir: which });
                notify('success', `Rotated ${result.removed.length} old snapshot${result.removed.length === 1 ? '' : 's'}`);
                onDone({
                    [flashKey]: {
                        text: `Removed ${result.removed.length} snapshot${result.removed.length === 1 ? '' : 's'}, `
                            + `freeing ${formatBytes(result.bytes_freed)}.`,
                        tone: 'success',
                    },
                });
            } catch (e) {
                _say(status, `Could not rotate: ${e.message || e}`, 'error');
                notify('error', 'Could not rotate the backups');
            } finally {
                rotateBtn.disabled = false;
            }
        });
        children.push(rotateBtn);
    }

    children.push(status);
    return el('div', { class: 'settings-section' }, children);
}

// Counters whose name does not derive a readable row on its own. The archive
// pair is here because one of them does not end in `_pruned` at all —
// archiving deletes nothing — and because "Archived sessions", which the
// generic rule would produce for the other, names a population rather than
// the thing that happened to it.
const SWEEP_LABELS = {
    sessions_archived: 'Chats archived',
    archived_sessions_pruned: 'Archived chats deleted',
};

// The workspace is measured once a day by the maintenance tier, not here:
// walking tens of GB on every visit to this tab would be the slowest thing
// on it. So the size says when it was taken.
function _buildWorkspaceLedger(ws) {
    const rows = [];
    if (ws.bytes == null) {
        rows.push(_ledgerRow('Size', 'not measured yet (daily)'));
    } else {
        const over = ws.alert_gb > 0 && ws.bytes > ws.alert_gb * 1024 ** 3;
        rows.push(_ledgerRow('Size', formatBytes(ws.bytes) + (over ? ' — over the alert level' : '')));
        if (ws.measured_at) rows.push(_ledgerRow('Measured', new Date(ws.measured_at * 1000).toLocaleString()));
    }
    rows.push(_ledgerRow('Alert level', ws.alert_gb > 0 ? `${ws.alert_gb} GB` : 'off'));
    const s = ws.last_sweep || {};
    const removed = [
        s.kernels ? `${s.kernels} kernel snapshots` : '',
        s.scratch ? `${s.scratch} scratch entries` : '',
        s.venvs ? `${s.venvs} nested venvs` : '',
        s.cache_bytes ? `${formatBytes(s.cache_bytes)} of download cache` : '',
    ].filter(Boolean);
    rows.push(_ledgerRow('Last sweep removed', removed.length ? removed.join(', ') : 'nothing'));
    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Workspace'),
            buildHelpIcon(
                'The agent\'s working folder. Each day Pernix removes the reproducible parts: old kernel '
                + 'snapshots, stale scratch folders, venvs nested in projects, and oversized pip/uv caches. '
                + 'Work products are never removed; a notice fires when the folder passes the alert level.'
            ),
        ]),
        ...rows,
    ]);
}

function _buildSweepsLedger(sweeps) {
    const rows = Object.entries(sweeps)
        .filter(([key, value]) => value && (SWEEP_LABELS[key] || key.endsWith('_pruned')))
        .map(([key, value]) => _ledgerRow(
            SWEEP_LABELS[key] || _typeLabel(key.replace(/_pruned$/, '').replace(/_/g, ' ')),
            String(value),
        ));
    if (!rows.length) return null;

    return el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Swept automatically'),
            buildHelpIcon(
                'What the idle-time retention sweeps have done since the server started. '
                + 'These run on their own; the counters are here so the manual controls above are '
                + 'read against what is already happening, not instead of it. Archiving is the one '
                + 'row here that deletes nothing.'
            ),
        ]),
        ...rows,
    ]);
}

// `settingSections` are this tab's declarative sections (the archive knobs and
// the backup schedule), passed in rather than concatenated by the caller so
// they can land beside the numbers they configure rather than after all of
// them. Re-appending the same nodes on a refresh is deliberate: they keep
// their ids and any edit the user has not saved yet.
// ---------------------------------------------------------------------------
// Autonomy tab — the one section there with controls of its own
// ---------------------------------------------------------------------------
// Same hook the Storage tab uses: find the section by its `name`, not by the
// heading text a rename would break, and hang the buttons off the section node
// itself so the fields keep their ids, their reset buttons and their place in
// the Save flow.

function buildAutonomyTab(settingSections = []) {
    const suggest = settingSections.find(s => s.dataset && s.dataset.section === 'space-suggest');
    if (suggest) _wireSpaceSuggestBlock(suggest);
    return settingSections;
}

/** "5 chats" / "1 chat" — the count reads in both halves of this block. */
function _suggChats(n) {
    return `${n} chat${n === 1 ? '' : 's'}`;
}

// core.space_suggest reports its refusals as machine tokens, because the
// snooze rung logs them. Scan now is where a person meets one, so this is
// where they become English. An unrecognised token still says something.
const SUGGEST_SKIPS = {
    scan_in_progress: 'a scan is already running',
    interval: 'the last scan was too recent',
    nothing_new: 'too few new chats since the last scan',
    pending_full: 'as many suggestions are already waiting as Pernix will keep',
    too_few_candidates: 'there are not enough ordinary chats in the window to group',
};

function _suggNote(message) {
    return el('div', { class: 'sugg-note' }, [text(message)]);
}

function _wireSpaceSuggestBlock(section) {
    const status = _statusLine();
    const proposals = el('div', { class: 'sugg-scan-out' });
    const declinedHost = el('div', { class: 'sugg-declined' });

    // --- Scan now: a dry run, so the user sees what a scan WOULD propose
    // before anything is stored. Keeping it is a second, separate click.
    const scanBtn = el('button', { class: 'btn btn--secondary settings-block-btn', type: 'button' }, [
        icon('sparkle', { size: 12 }),
        text('Scan now'),
    ]);
    const keepBtn = el('button', { class: 'btn btn--primary settings-block-btn', type: 'button' }, [
        text('Keep these as suggestions'),
    ]);
    keepBtn.hidden = true;

    // Returns the number of groupings on offer, or null when no scan ran —
    // which is what tells the caller whether "this is a dry run" is a
    // sentence worth printing under the button.
    const renderResult = (result) => {
        clear(proposals);
        keepBtn.hidden = true;
        // The scan reports its own refusals rather than throwing them: a
        // window with too few chats in it is an answer, not a failure.
        if (result.skipped) {
            proposals.appendChild(_suggNote(`No scan ran — ${SUGGEST_SKIPS[result.skipped] || result.skipped}.`));
            return null;
        }
        if (result.error) {
            proposals.appendChild(_suggNote(`The scan could not finish — ${result.error}.`));
            return null;
        }
        const kept = result.kept || [];
        const scanned = result.scanned || 0;
        proposals.appendChild(_suggNote(kept.length
            ? `${_suggChats(scanned)} read. ${kept.length} would be suggested — nothing is stored yet.`
            : `${_suggChats(scanned)} read. Nothing came through the gate.`));
        for (const c of kept) {
            const files = Object.keys(c.directives || {});
            proposals.appendChild(el('div', { class: 'sugg-prop' }, [
                el('div', { class: 'sugg-prop-head' }, [
                    el('span', { class: 'sugg-prop-label' }, [text(c.label || c.topic_key || 'Untitled')]),
                    el('span', { class: 'sugg-prop-kind' }, [
                        text(c.kind === 'existing' ? 'move into an existing space' : 'new space'),
                    ]),
                    el('span', { class: 'sugg-prop-count' }, [text(_suggChats((c.session_ids || []).length))]),
                ]),
                c.why ? el('div', { class: 'sugg-prop-why' }, [text(c.why)]) : null,
                files.length
                    ? el('div', { class: 'sugg-prop-files' }, [text(`drafts ${files.join(', ')}`)])
                    : null,
            ]));
        }
        keepBtn.hidden = kept.length === 0;
        return kept.length;
    };

    scanBtn.addEventListener('click', async () => {
        scanBtn.disabled = true;
        keepBtn.hidden = true;
        _say(status, 'Scanning — one background-model call…');
        try {
            const kept = renderResult(await post('/api/space-suggestions/scan', { dry_run: true }));
            // A scan that never ran has already said so in its own sentence;
            // "this is a dry run" under that would be answering nothing.
            if (kept === null) status.hidden = true;
            else _say(status, 'This is a dry run: nothing has been stored.');
        } catch (e) {
            clear(proposals);
            _say(status, `Could not scan: ${e.message || e}`, 'error');
        } finally {
            scanBtn.disabled = false;
        }
    });

    keepBtn.addEventListener('click', async () => {
        keepBtn.disabled = true;
        _say(status, 'Storing…');
        try {
            const result = await post('/api/space-suggestions/scan', { dry_run: false });
            const kept = (result.kept || []).length;
            renderResult(result);
            keepBtn.hidden = true;
            _say(status, kept
                ? `${kept} suggestion${kept === 1 ? '' : 's'} waiting under your spaces in the sidebar.`
                : 'Nothing was stored.', kept ? 'success' : 'dim');
            if (kept) notify('success', `${kept} space suggestion${kept === 1 ? '' : 's'} added to the sidebar`);
            // The rows live in the sidebar, which is not this modal.
            window.dispatchEvent(new CustomEvent('pernix:sessions-changed'));
        } catch (e) {
            _say(status, `Could not store: ${e.message || e}`, 'error');
        } finally {
            keepBtn.disabled = false;
        }
    });

    // --- Declined: what the scan is not allowed to propose any more, and the
    // one control that takes that back.
    const renderDeclined = async () => {
        clear(declinedHost);
        declinedHost.appendChild(el('h4', { class: 'sugg-declined-title' }, [text('Declined')]));
        let rows = [];
        try {
            const data = await get('/api/space-suggestions?status=rejected');
            rows = data.suggestions || [];
        } catch (e) {
            declinedHost.appendChild(_suggNote(`Could not read the declined list — ${e.message || e}`));
            return;
        }
        if (!rows.length) {
            declinedHost.appendChild(_suggNote('Nothing declined.'));
        }
        for (const r of rows) {
            const clearBtn = el('button', { class: 'btn btn--secondary btn--sm', type: 'button' }, [text('Clear')]);
            clearBtn.addEventListener('click', async () => {
                clearBtn.disabled = true;
                try {
                    await del(`/api/space-suggestions/${r.id}`);
                    await renderDeclined();
                } catch (e) {
                    clearBtn.disabled = false;
                    notify('error', `Could not clear “${r.label}” — ${e.message || e}`);
                }
            });
            const when = _suggDate(r.resolved_at);
            declinedHost.appendChild(el('div', { class: 'sugg-declined-row' }, [
                el('span', { class: 'sugg-declined-label' }, [
                    text(r.label + (r.existing_space ? ` → ${r.existing_space.label}` : '')),
                ]),
                el('span', { class: 'sugg-declined-meta' }, [
                    text(`${when ? `declined ${when} · ` : ''}${_suggChats((r.session_ids || []).length)}`),
                ]),
                clearBtn,
            ]));
        }
        if (rows.length) {
            const allBtn = el('button', { class: 'btn btn--secondary btn--sm', type: 'button' }, [text('Clear all')]);
            allBtn.addEventListener('click', async () => {
                allBtn.disabled = true;
                try {
                    await del('/api/space-suggestions?status=rejected');
                    await renderDeclined();
                } catch (e) {
                    allBtn.disabled = false;
                    notify('error', `Could not clear the declined list — ${e.message || e}`);
                }
            });
            declinedHost.appendChild(el('div', { class: 'sugg-declined-all' }, [allBtn]));
        }
        declinedHost.appendChild(_suggNote('Cleared topics can be suggested again.'));
    };

    // Appended to the declarative section itself, once — `renderDeclined`
    // replaces the contents of its own host rather than the block, so a
    // refresh never stacks a second pair of buttons under the fields.
    section.append(
        el('div', { style: 'display:flex; flex-wrap:wrap; gap:0.5rem;' }, [scanBtn, keepBtn]),
        status,
        proposals,
        declinedHost,
    );
    renderDeclined();
}

function _suggDate(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function buildStorageTab(settingSections = []) {
    // Built async into a host, the way the Security tab is: the tab bodies are
    // assembled synchronously when the modal opens, and this one needs a
    // round trip before it has anything true to say.
    const host = el('div', {}, [
        el('div', { class: 'settings-tab-loading' }, [text('Loading…')]),
    ]);

    // The archive knobs go directly under the sessions ledger, because the
    // Archived row there is the number they move; everything else on this tab
    // is placed by the block it belongs to. Wired once — `render` re-appends
    // the same node, and wiring inside it would stack the buttons.
    const archiveSection = settingSections.find(s => s.dataset && s.dataset.section === 'archive') || null;
    const otherSections = settingSections.filter(s => s !== archiveSection);
    const applyArchiveFlash = archiveSection ? _wireArchiveBlock(archiveSection, f => render(f)) : null;

    // `flash` is how an action's own result survives the refresh it triggers:
    // archiving, rotating and compacting all change the numbers, so the ledger
    // has to be rebuilt, and rebuilding it would otherwise throw away the
    // sentence saying what just happened.
    async function render(flash) {
        let data;
        try {
            data = await get('/api/storage');
        } catch (e) {
            clear(host);
            host.appendChild(el('div', { class: 'settings-load-error', role: 'alert' }, [
                el('strong', {}, [text('Storage could not be read.')]),
                el('p', {}, [text(e.message || String(e))]),
            ]));
            for (const section of settingSections) host.appendChild(section);
            host.appendChild(buildSessionCleanupSection());
            return;
        }
        clear(host);
        host.appendChild(_buildSessionsLedger(data.sessions || {}));
        if (archiveSection) {
            host.appendChild(archiveSection);
            applyArchiveFlash(flash?.archive);
        }
        host.appendChild(_buildDatabaseLedger(data.database || {}, render, flash?.database));
        host.appendChild(_buildBackupsLedger(data.backups || {}, render, flash?.backups));
        // Null on every instance that has never run a version old enough to
        // have written to data/.backups — which is most of them, and they get
        // no block at all rather than an empty one about a path they do not have.
        if (data.legacy_backups) {
            host.appendChild(_buildBackupsLedger(data.legacy_backups, render, flash?.legacyBackups, 'legacy'));
        }
        if (data.workspace) host.appendChild(_buildWorkspaceLedger(data.workspace));
        for (const section of otherSections) host.appendChild(section);
        const sweeps = data.sweeps ? _buildSweepsLedger(data.sweeps) : null;
        if (sweeps) host.appendChild(sweeps);
        host.appendChild(buildSessionCleanupSection());
        // The tab can land after the user has already started searching.
        if (_searchQuery) _applySettingsFilter(_searchQuery);
    }

    render();
    return host;
}

async function buildSecurityTab(settings) {
    // Warning block
    const warningBlock = el('div', { class: 'security-warning-block' }, [
        el('div', { class: 'security-warning-title' }, [text('⚠  Danger Zone — Read Before Enabling')]),
        el('ul', { class: 'security-warning-list' }, [
            el('li', {}, [text('Bypasses the dangerous-tool confirmation gate for every tool call in every session.')]),
            el('li', {}, [text('Shell commands, file writes, and network requests execute without asking for approval.')]),
            el('li', {}, [text('Workers and cron jobs are fully exempt — there is no human in the loop.')]),
            el('li', {}, [text('A prompt injection or a misbehaving agent loop can cause irreversible damage silently.')]),
            el('li', {}, [text('Only enable if you fully trust the current task context. Disable it when done.')]),
        ]),
    ]);

    // Run Dangerously — read-only status badge (only settable via --dangerous at startup)
    const isEnabled = !!settings.auto_approve_dangerous;
    const statusBadge = el('span', {
        style: 'font-size:var(--text-xs); font-weight:500; padding:2px 10px; border-radius:3px; '
             + (isEnabled
                 ? 'background:color-mix(in srgb,var(--error) 15%,var(--bg)); color:var(--error); border:1px solid var(--error);'
                 : 'background:var(--bg-surface); color:var(--text-faint); border:1px solid var(--border);'),
    }, [text(isEnabled ? 'ENABLED' : 'DISABLED')]);
    const toggleSection = el('div', { class: 'settings-section' }, [
        el('h3', {}, [
            text('Execution Mode'),
            buildHelpIcon(
                'Run Dangerously bypasses the dangerous-tool approval gate entirely. '
                + 'This setting can only be activated by starting the server with the '
                + '--dangerous flag: python run.py --dangerous. '
                + 'It cannot be changed while the server is running to prevent a rogue '
                + 'process or prompt injection from elevating its own privileges.'
            ),
        ]),
        el('div', { class: 'setting-row' }, [
            el('div', {}, [
                el('label', {}, [text('Run Dangerously')]),
                el('div', { style: 'font-size:var(--text-xs); color:var(--text-faint); margin-top:2px;' }, [
                    text('Set at startup only: python run.py --dangerous'),
                ]),
            ]),
            statusBadge,
        ]),
    ]);

    // Approved Scopes section
    const scopesContainer = el('div', {});
    async function renderScopes() {
        clear(scopesContainer);
        let data = {};
        try { data = await get('/api/settings/tool-approvals'); } catch { /* ignore */ }
        const tools = Object.keys(data);
        const clearBtn = el('button', { class: 'btn btn--secondary btn--sm', type: 'button' }, [text('Clear all')]);
        clearBtn.disabled = tools.length === 0;
        clearBtn.addEventListener('click', async () => {
            // Unprompted, one click wiped every scope the user had ever
            // approved and said nothing either way — including when the
            // request failed, because the bare fetch() carried no auth header
            // and its rejection was swallowed. (S10)
            const scopeCount = tools.reduce((n, t) => n + (data[t] || []).length, 0);
            const go = await confirmDanger({
                title: 'Clear every remembered approval?',
                body: [
                    `${scopeCount} approved scope${scopeCount === 1 ? '' : 's'} across `
                    + `${tools.length} tool${tools.length === 1 ? '' : 's'} will be forgotten.`,
                    'The agent will stop and ask you again the next time it needs any of them — '
                    + 'which is the point, but it cannot be undone.',
                ],
                verb: 'Clear all',
                cancelLabel: 'Keep them',
            });
            if (!go) return;
            clearBtn.disabled = true;
            try {
                await del('/api/settings/tool-approvals');
                notify('success', 'Remembered approvals cleared');
                await renderScopes();
            } catch (e) {
                clearBtn.disabled = false;
                notify('error', `Could not clear the remembered approvals: ${e.message || e}`);
            }
        });
        scopesContainer.appendChild(el('div', { class: 'settings-section' }, [
            el('h3', {}, [
                text('Remembered Approvals'),
                buildHelpIcon(
                    'Scopes approved via approve_dangerous_tool() are persisted here so the '
                    + 'agent does not need to ask again for previously approved actions. '
                    + 'Clear all to require re-confirmation for every dangerous action.'
                ),
            ]),
            tools.length === 0
                ? el('div', { class: 'security-scopes-list' }, [
                    el('div', { class: 'security-scopes-empty' }, [text('No remembered approvals.')]),
                  ])
                : el('div', { class: 'security-scopes-list' }, tools.map(toolName =>
                    el('div', { class: 'security-scopes-tool' }, [
                        el('div', { class: 'security-scopes-tool-name' }, [text(toolName)]),
                        ...data[toolName].map(scope =>
                            el('div', { class: 'security-scopes-scope' }, [text('• ' + scope)])
                        ),
                    ])
                )),
            el('div', { style: 'margin-top:var(--sp-2); display:flex; justify-content:flex-end;' }, [clearBtn]),
        ]));
    }
    await renderScopes();

    return el('div', {}, [warningBlock, toggleSection, scopesContainer]);
}

// ---------------------------------------------------------------------------
// Search / filter
//
// With 100+ controls spread over six tabs, "where is that setting" is the
// dominant cost of this modal. Typing a query drops the tab boundary and
// filters every section at once; clearing it restores the tab you were on.
// ---------------------------------------------------------------------------

let _searchQuery = '';
let _changedOnly = false;  // the "Changed from default" box beside the search

// Never offered by the "Changed from default" filter: the push keys are
// generated per install, and the curated model lists may be filled from the
// environment, so "not the default" says nothing about a choice made here.
// Write-only and API-key rows are skipped by type (the server redacts them).
const CHANGED_FILTER_EXCLUDED = new Set([
    'vapid_private_key',
    'vapid_public_key',
    'vapid_subject',
    'openrouter_models',
    'openai_models',
]);

/** Does this row hold a value other than the server's default? */
function _rowChanged(row) {
    const key = row.dataset.key;
    if (!key || CHANGED_FILTER_EXCLUDED.has(key)) return false;
    const field = allSettingFields().find(f => f.key === key);
    if (!field || _UNPUBLISHED_TYPES.has(field.type)) return false;
    const rec = _schemaFor(key);
    const input = document.getElementById(`setting-${key}`);
    if (!rec || !input) return false;
    return !_isAtDefault(field, rec, input);
}

function _sectionTitle(section) {
    const h3 = section.querySelector('h3');
    if (!h3) return '';
    // Direct text nodes only. The section help tooltip lives inside the
    // heading, and its paragraph-long description would match almost anything.
    return Array.from(h3.childNodes)
        .filter(n => n.nodeType === Node.TEXT_NODE)
        .map(n => n.textContent)
        .join(' ');
}

// Blocks that are not settings sections — the Security tab's Danger Zone
// banner, the tab wrappers' loose children — have no rows to match, so they
// would sit in the results under every query. Hide them while filtering.
function _filterStrayBlocks(body, active) {
    const walk = (parent) => {
        for (const child of parent.children) {
            if (child.classList.contains('settings-section')) continue;
            if (child.querySelector('.settings-section')) {
                child.classList.remove('filtered-out');
                walk(child);
                continue;
            }
            child.classList.toggle('filtered-out', active);
        }
    };
    for (const tab of body.querySelectorAll('.tab-content')) walk(tab);
}

function _applySettingsFilter(query) {
    const changed = query !== _searchQuery;
    _searchQuery = query;
    const card = _overlay?.querySelector('.modal-card');
    const body = _overlay?.querySelector('.modal-body');
    if (!card || !body) return;

    const q = query.trim().toLowerCase();
    const active = !!q || _changedOnly;
    card.classList.toggle('settings-search-active', active);
    // The result set is a different document; keeping the old offset lands the
    // user in the middle of it (or past its end) with no visible matches.
    if (changed) body.scrollTop = 0;

    const countEl = document.getElementById('settings-search-count');
    const sections = body.querySelectorAll('.settings-section');
    _filterStrayBlocks(body, active);

    if (!active) {
        for (const section of sections) {
            section.classList.remove('filtered-out');
            for (const row of section.querySelectorAll('.setting-row')) row.classList.remove('filtered-out');
        }
        _restoreFolds(body);
        if (countEl) countEl.textContent = '';
        return;
    }

    let rowHits = 0;
    let sectionHits = 0;
    for (const section of sections) {
        const titleHit = !!q && _sectionTitle(section).toLowerCase().includes(q);
        let hitsHere = 0;
        const ownHits = new Set();
        for (const row of section.querySelectorAll('.setting-row')) {
            // Rows a conditional already hid (voice engine, SSL mode, network
            // off) stay hidden — the filter must not resurrect them.
            if (row.style.display === 'none') continue;
            const own = !q || `${row.dataset.key || ''} ${row.textContent}`.toLowerCase().includes(q);
            const hit = (titleHit || own) && (!_changedOnly || _rowChanged(row));
            row.classList.toggle('filtered-out', !hit);
            if (hit) hitsHere++;
            if (hit && own) ownHits.add(row);
        }
        _foldFilter(section, ownHits);
        // With "Changed from default" on, a title hit alone shows nothing.
        const show = (titleHit && !_changedOnly) || hitsHere > 0;
        section.classList.toggle('filtered-out', !show);
        if (show) sectionHits++;
        rowHits += hitsHere;
    }

    if (countEl) {
        countEl.textContent = rowHits
            ? `${rowHits} setting${rowHits === 1 ? '' : 's'}`
            : sectionHits
                ? `${sectionHits} section${sectionHits === 1 ? '' : 's'}`
                : 'No matches';
    }
}

// A fold that holds a row matching the query in its own text opens (and is
// marked as opened by the search); a fold with no visible row is hidden so a
// bare "Advanced" line never sits in the results. A section-title hit shows
// the fold's rows without forcing it open.
function _foldFilter(section, ownHits) {
    for (const fold of section.querySelectorAll('details.settings-advanced')) {
        const rows = [...fold.querySelectorAll('.setting-row')];
        const visible = rows.some(r => !r.classList.contains('filtered-out') && r.style.display !== 'none');
        fold.classList.toggle('filtered-out', !visible);
        if (rows.some(r => ownHits.has(r)) && !fold.open) {
            fold.open = true;
            fold.dataset.searchOpened = '1';
        }
    }
}

// Clearing the filter puts every fold back the way the user had it: a fold
// the search opened closes again, one the user opened stays open.
function _restoreFolds(body) {
    for (const fold of body.querySelectorAll('details.settings-advanced')) {
        fold.classList.remove('filtered-out');
        if (fold.dataset.searchOpened) {
            fold.open = false;
            delete fold.dataset.searchOpened;
        }
    }
}

function buildSearchBar() {
    const input = el('input', {
        type: 'search',
        id: 'settings-search',
        class: 'settings-search-input',
        placeholder: 'Search settings…',
        'aria-label': 'Search all settings',
        autocomplete: 'off',
        title: 'Searches every tab at once. Matches setting names, hints, and the '
             + 'security / autonomy / restart / locked markers.',
    });
    const count = el('span', {
        id: 'settings-search-count',
        class: 'settings-search-count',
        role: 'status',
        'aria-live': 'polite',
    });
    input.addEventListener('input', () => _applySettingsFilter(input.value));
    const changed = el('input', { type: 'checkbox', id: 'settings-changed-only' });
    changed.checked = _changedOnly;
    changed.addEventListener('change', () => {
        _changedOnly = changed.checked;
        _applySettingsFilter(input.value);
    });
    const changedLabel = el('label', {
        class: 'settings-changed-toggle',
        for: 'settings-changed-only',
        title: 'Show only the settings whose value differs from the default.',
    }, [changed, text('Changed from default')]);
    return el('div', { class: 'settings-search' }, [input, changedLabel, count]);
}

// One "General" tab held twenty-one sections; four specialist tabs held the
// rest. Finding a setting meant knowing which subsystem owned it, then
// scrolling past every other subsystem to reach it. The tabs below group by
// what someone came to DO. Every field still appears exactly once — the
// grouping is a `tab` key on each section, so a field cannot be listed twice
// or dropped by an edit to one list. (S6)
// `short` is the label the strip falls back to on a narrow window. Six
// goal-named tabs are ~800px of text; a 900px-wide window gives the card 810
// and the strip scrolled the last tab half off the edge. Each short form is
// the first word of its full name, so the accessible name (which stays the
// full label, always) still contains the visible text — WCAG 2.5.3.
const SETTINGS_TABS = [
    { key: 'providers',    label: 'Providers & models',   short: 'Providers' },
    { key: 'agent',        label: 'Agent behaviour',      short: 'Agent' },
    { key: 'autonomy',     label: 'Autonomy & idle work', short: 'Autonomy' },
    { key: 'tools',        label: 'Tools & safety',       short: 'Tools' },
    { key: 'integrations', label: 'Integrations',         short: 'Integrations' },
    { key: 'environment',  label: 'Environment & network', short: 'Network' },
    { key: 'storage',      label: 'Storage',              short: 'Storage' },
];

// Deep links from elsewhere in the app (openSettings({tab:'security'}) in
// file-panel.js, anything a bookmark or a doc still names) keep working.
const SETTINGS_TAB_ALIASES = {
    general: 'providers',
    models: 'providers',
    network: 'environment',
    security: 'tools',
};

function _resolveSettingsTab(key) {
    if (!key) return null;
    if (SETTINGS_TABS.some(t => t.key === key)) return key;
    return SETTINGS_TAB_ALIASES[key] || null;
}

// Activate a tab by key, alias included. Safe to call before or after the
// modal is in the document.
function _activateSettingsTab(key) {
    const resolved = _resolveSettingsTab(key);
    if (!resolved) return false;
    const btn = _overlay?.querySelector(`.tab-btn[data-tab="${resolved}"]`);
    if (!btn) return false;
    btn.click();
    return true;
}

// The Advanced fold: a native <details>, so it opens from the keyboard and is
// announced as expandable with no script. Closed by default. The search opens
// it when a row inside matches, and an invalid row inside opens it so the
// reason Save is disabled is never hidden.
function _buildAdvancedFold(rows) {
    return el('details', { class: 'settings-advanced' }, [
        el('summary', { class: 'settings-advanced-summary' }, [text(`Advanced (${rows.length})`)]),
        ...rows,
    ]);
}

/** Open the Advanced fold that holds this row, if any. */
function _openFoldOf(row) {
    const fold = row?.closest?.('details.settings-advanced');
    if (fold && !fold.open) fold.open = true;
}

function _buildSettingsSection(section, settings) {
    const known = section.fields.filter(_serverKnows);
    // A section whose every control belongs to a release this server does not
    // have yet is a heading over nothing. Drop it whole.
    if (!known.length) return null;
    // Rows flagged `advanced` go into one fold per section, after the
    // section's main rows and before anything the section builds itself.
    const fields = known.filter(f => !f.advanced).map(f => buildField(f, settings[f.key]));
    const advanced = known.filter(f => f.advanced).map(f => buildField(f, settings[f.key]));
    if (advanced.length) fields.push(_buildAdvancedFold(advanced));
    const heading = [text(section.title)];
    if (section.description) heading.push(buildHelpIcon(section.description));
    // `data-section` is a handle for a tab that has to place one of its
    // sections somewhere specific — matching on the rendered heading text
    // would tie the layout to a label the next rename breaks.
    return el('div', { class: 'settings-section', ...(section.name ? { 'data-section': section.name } : {}) }, [
        // `term` carries the internal name of a section the UI renamed for
        // humans, so searching for "MCP" still lands. (N9)
        el('h3', section.term ? { title: section.term } : {}, heading),
        ...(section.description ? [buildSectionDesc(section.description)] : []),
        ...fields,
        ...(section.extra ? [section.extra(settings)].filter(Boolean) : []),
    ]);
}

function buildTabs(settings) {
    const sectionsFor = key => SECTIONS
        .filter(s => s.tab === key)
        .map(s => _buildSettingsSection(s, settings))
        .filter(Boolean);

    // The Security content is built async; it lands in Tools & safety, which
    // is where the rest of the sandbox lives.
    const securityHost = el('div', {}, [
        el('div', { class: 'settings-tab-loading' }, [text('Loading\u2026')]),
    ]);
    buildSecurityTab(settings).then(content => {
        clear(securityHost);
        securityHost.appendChild(content);
        // The tab arrives after the user may already be searching.
        if (_searchQuery) _applySettingsFilter(_searchQuery);
    });

    const bodies = {
        // "This browser" leads: the settings a first-time user reaches for
        // first, and the only ones that change nothing about the agent.
        providers: [buildThisBrowserSection(), buildModelsTab(), ...sectionsFor('providers')],
        agent: sectionsFor('agent'),
        autonomy: buildAutonomyTab(sectionsFor('autonomy')),
        tools: [...sectionsFor('tools'), securityHost],
        integrations: [buildNotificationsSection(), ...sectionsFor('integrations')],
        environment: [
            buildEnvTab(settings),
            buildNetworkTab(settings),
            ...sectionsFor('environment'),
        ],
        // Session cleanup used to sit at the bottom of this list, below the
        // SSL settings. It is a storage control, and it now lives with the
        // numbers it acts on. The tab places its own declarative sections,
        // so they land beside the ledger they configure rather than after
        // everything else.
        storage: [buildStorageTab(sectionsFor('storage'))],
    };

    const tabs = [];
    const contents = [];
    SETTINGS_TABS.forEach((t, i) => {
        const first = i === 0;
        tabs.push(el('button', {
            class: `tab-btn${first ? ' active' : ''}`,
            'data-tab': t.key,
            type: 'button',
            // Both labels ship; CSS picks one by width. The accessible name
            // and the tooltip stay the full one either way, so a narrow
            // window never costs a screen reader (or a hovering mouse) the
            // name the docs and the settings search use.
            'aria-label': t.label,
            title: t.label,
        }, [
            el('span', { class: 'tab-label-full' }, [text(t.label)]),
            el('span', { class: 'tab-label-short', 'aria-hidden': 'true' }, [text(t.short)]),
        ]));
        contents.push(el('div', {
            class: `tab-content${first ? ' active' : ''}`,
            'data-tab': t.key,
        }, bodies[t.key]));
    });

    const tabBar = el('div', { class: 'tab-bar settings-tab-bar' }, tabs);
    // Seven tabs never fit a phone. The strip has always scrolled; now it says
    // so, and the tab you pick is brought into view rather than left half
    // off the edge you tapped it at. (P8)
    const revealTab = bindStripScroll(tabBar, tabs[0]);

    tabs.forEach((tab, i) => {
        tab.addEventListener('click', () => {
            tabs.forEach(t => t.classList.remove('active'));
            contents.forEach(c => c.classList.remove('active'));
            tab.classList.add('active');
            contents[i].classList.add('active');
            revealTab(tab);
            // The body is one shared scroller. Without this, switching tabs
            // lands you partway down (or past the end of) the new one.
            const body = _overlay?.querySelector('.modal-body');
            if (body) body.scrollTop = 0;
        });
    });

    return { tabBar, contents };
}

// ---------------------------------------------------------------------------
// Modal lifecycle
// ---------------------------------------------------------------------------

// /api/settings failing made the status bar's Settings button do nothing at
// all — no modal, no message, no way to try again, and no way to tell a dead
// server from a dead button. Render the shell with the reason and a Retry
// instead. (F2)
function _openLoadFailure(message, opts) {
    const retryBtn = el('button', { class: 'btn btn-primary' }, [text('Retry')]);
    const card = el('div', { class: 'modal-card' }, [
        el('div', { class: 'modal-header' }, [
            el('h2', {}, [text('Settings')]),
            el('button', {
                class: 'modal-close',
                title: 'Close',
                'aria-label': 'Close settings',
                onClick: closeSettings,
            }, [text('\u00d7')]),
        ]),
        el('div', { class: 'modal-body' }, [
            el('div', { class: 'settings-load-error', role: 'alert' }, [
                el('strong', {}, [text('Settings could not be loaded.')]),
                el('p', {}, [text(message)]),
                el('p', {}, [text(
                    'Nothing has been changed. The server may be restarting, or the '
                    + 'request may have been rejected — retry once it is back.',
                )]),
            ]),
        ]),
        el('div', { class: 'modal-footer' }, [
            el('button', { class: 'btn btn-secondary', onClick: closeSettings }, [text('Close')]),
            retryBtn,
        ]),
    ]);
    retryBtn.addEventListener('click', () => {
        closeSettings();
        openSettings(opts);
    });

    _overlay = el('div', { class: 'modal-overlay' }, [card]);
    _overlay.addEventListener('click', (e) => { if (e.target === _overlay) closeSettings(); });
    document.body.appendChild(_overlay);
    _closeOverlay = openOverlay(card, { onClose: closeSettings, initialFocus: retryBtn });
    announce('Settings could not be loaded', { assertive: true });
}

export async function openSettings(opts = {}) {
    if (_overlay) {
        // Already open — just switch to the requested tab if specified
        if (opts.tab) _activateSettingsTab(opts.tab);
        return;
    }

    let settings;
    try {
        // One schema fetch per open. A failure is survivable: every control
        // still renders, just without its default line or range check.
        const [s, m, ev, om, sc] = await Promise.all([
            get('/api/settings'),
            get('/api/models'),
            get('/api/env-vars').catch(() => ({ vars: [] })),
            get('/api/models/ollama').catch(() => ({ models: [] })),
            get('/api/settings/schema').catch(() => ({ fields: {} })),
        ]);
        settings = s;
        _availableModels = (m.models || []).sort((a, b) => a.id.localeCompare(b.id));
        _envVarNames = ev.vars || [];
        _ollamaModels = om.models || [];
        _ollamaError = om.error || '';
        _schema = sc.fields || {};
        _invalidKeys.clear();
    } catch (e) {
        _openLoadFailure(e.message || String(e), opts);
        return;
    }
    _original = { ...settings };

    // Initialize model list from settings
    const modelIds = settings.openrouter_models || [];
    _models = (Array.isArray(modelIds) ? modelIds : []).map(id => ({ id, valid: null, info: null }));
    const oaIds = settings.openai_models;
    _openaiModels = (Array.isArray(oaIds) ? oaIds : []).map(id => ({ id, valid: null, info: null }));

    const { tabBar, contents } = buildTabs(settings);
    const statusEl = el('span', { class: 'save-status', role: 'status' });

    const card = el('div', { class: 'modal-card settings-card' }, [
        el('div', { class: 'modal-header' }, [
            el('h2', {}, [text('Settings')]),
            el('button', {
                class: 'modal-close',
                title: 'Close',
                'aria-label': 'Close settings',
                onClick: closeSettings,
            }, [text('\u00d7')]),
        ]),
        tabBar,
        buildSearchBar(),
        el('div', { class: 'modal-body' }, contents),
        el('div', { class: 'modal-footer' }, [
            statusEl,
            el('button', { class: 'btn btn-secondary', onClick: closeSettings }, [text('Cancel')]),
            el('button', {
                class: 'btn btn-primary',
                id: 'settings-save-btn',
                onClick: async () => {
                    // A pending auto-clear from the previous save would wipe
                    // whatever this one has to say a couple of seconds later.
                    clearTimeout(_statusTimer);
                    const changes = collectChanges();

                    // Handle API keys separately — never part of normal settings
                    const apikeyFields = SECTIONS.flatMap(s => s.fields.filter(f => f.type === 'apikey'));
                    const apikeyChanges = [];
                    for (const f of apikeyFields) {
                        const inp = document.getElementById(`setting-${f.key}`);
                        const val = inp ? inp.value.trim() : '';
                        if (val) apikeyChanges.push({ field: f, input: inp, value: val });
                    }

                    if (Object.keys(changes).length === 0 && apikeyChanges.length === 0) {
                        statusEl.className = 'save-status status-muted';
                        statusEl.textContent = 'No changes';
                        announce('No changes to save');
                        return;
                    }
                    try {
                        const saved = [];

                        // Save API keys via dedicated endpoint
                        for (const { field: f, input: inp, value: val } of apikeyChanges) {
                            await post('/api/settings/apikey', { key: f.envKey, value: val });
                            inp.value = '';
                            inp.placeholder = '••••••••';
                            _original[f.key + '_set'] = true;
                            saved.push(f.label);
                        }

                        let result = {};
                        const requested = Object.keys(changes);
                        if (requested.length > 0) {
                            result = await post('/api/settings', changes);
                            saved.push(...(result.updated || []));
                        }

                        // Handle SSL validation errors
                        if (result.ssl_errors && result.ssl_errors.length > 0) {
                            statusEl.className = 'save-status status-error';
                            statusEl.textContent = result.ssl_errors.join('; ');
                            announce(statusEl.textContent, { assertive: true });
                            return;
                        }

                        // A locked key or a bad value refuses the whole save
                        // with a 400; an unknown key is skipped and the server
                        // reports only what it accepted. Anything we asked for
                        // and did not get back never happened — say so, and put
                        // the control back to the value the server actually holds
                        // instead of leaving a number on screen that isn't real.
                        const accepted = new Set(result.updated || []);
                        const rejected = requested.filter(k => !accepted.has(k));
                        for (const key of rejected) _revertField(key);

                        // Blank write-only inputs whose value the server took.
                        for (const f of allSettingFields()) {
                            if (f.type !== 'certpath' && f.type !== 'writeonly') continue;
                            if (!accepted.has(f.key)) continue;
                            const inp = document.getElementById(`setting-${f.key}`);
                            if (!inp) continue;
                            _original[f.key + '_set'] = true;
                            inp.value = '';
                            inp.placeholder = _writeOnlyPlaceholder(f.key);
                        }

                        // Only accepted keys become the new baseline; merging the
                        // whole request would make the next diff think a rejected
                        // value had stuck.
                        for (const key of accepted) {
                            if (key in changes) _original[key] = changes[key];
                        }

                        // Live features (voice mic button) re-check their
                        // config on this instead of holding stale state.
                        window.dispatchEvent(new CustomEvent('pernix:settings-saved', { detail: { saved } }));

                        // If a curated model list changed, refresh model dropdowns
                        if (accepted.has('openrouter_models') || accepted.has('openai_models')) {
                            try {
                                const m = await get('/api/models');
                                _availableModels = (m.models || []).sort((a, b) => a.id.localeCompare(b.id));
                                _rebuildModelSelects();
                            } catch (e) {
                                console.warn('Failed to refresh models after save:', e);
                            }
                        }

                        if (rejected.length > 0) {
                            statusEl.className = 'save-status status-error';
                            statusEl.textContent =
                                `Rejected by the server and reverted: ${rejected.map(_labelFor).join(', ')}. `
                                + 'The value was out of range or the field is edit-locked.';
                            announce(statusEl.textContent, { assertive: true });
                            return;
                        }

                        // restart_required only covers the network group; every
                        // other badged field is read once at startup.
                        const restarts = restartKeys();
                        const needsRestart = [...accepted].filter(k => restarts.has(k));
                        if (result.restart_required || needsRestart.length > 0) {
                            _restartRequired = true;
                            _showRestartButton(needsRestart.map(_labelFor).join(', ') || 'network changes');
                        } else {
                            statusEl.className = 'save-status';
                            statusEl.textContent = `Saved: ${saved.join(', ')}`;
                            announce(statusEl.textContent);
                            _statusTimer = setTimeout(() => { statusEl.textContent = ''; }, 3000);
                        }
                    } catch (e) {
                        statusEl.className = 'save-status status-error';
                        statusEl.textContent = `Error: ${e.message}`;
                        announce(statusEl.textContent, { assertive: true });
                    }
                },
            }, [text('Save')]),
        ]),
    ]);

    // Mousedown guard: prevent accidental close when dragging from inside card to overlay
    let _mouseDownTarget = null;
    _overlay = el('div', { class: 'modal-overlay' }, [card]);
    _overlay.addEventListener('mousedown', (e) => { _mouseDownTarget = e.target; });
    _overlay.addEventListener('click', (e) => {
        if (e.target === _overlay && _mouseDownTarget === _overlay) closeSettings();
        _mouseDownTarget = null;
    });

    document.body.appendChild(_overlay);
    // Focus trap + inert + focus restore. Esc keeps this modal's own rule
    // (back out of the search before closing the whole thing).
    _closeOverlay = openOverlay(card, { onClose: _onEsc });

    // If a specific tab was requested, activate it now that the DOM is live.
    if (opts.tab) _activateSettingsTab(opts.tab);

    // Wire network section visibility toggles (must be after DOM append)
    _wireNetworkSection();
    _wireVoiceSection();
    _refreshValidationUI();

    // Validate models after modal is visible
    const listEl = document.getElementById('or-model-list');
    if (_models.length > 0 && listEl) {
        validateAllModels(listEl);
    }
}

// Everything typed into this modal lives in the DOM until Save, so every
// dismissal — the ×, Cancel, the backdrop, Escape — is a discard. (S2)
function _hasUnsavedChanges() {
    if (!_overlay) return false;
    if (Object.keys(collectChanges()).length > 0) return true;
    // API keys never reach collectChanges(): the server only ever reports
    // whether one is set, so there is nothing to diff a typed key against.
    return SECTIONS.some(section => section.fields.some(f =>
        f.type === 'apikey'
        && (document.getElementById(`setting-${f.key}`)?.value || '').trim() !== ''
    ));
}

// Async because the question is a real dialog now, and every caller — the ×,
// Cancel, the backdrop, Escape — raises the intent and lets this finish it.
// None of them reads the return value, so none of them needed changing.
export async function closeSettings() {
    if (_hasUnsavedChanges()) {
        // window.confirm() was the last one left in the app: unstyled,
        // unreadable on a phone, and blocking the event loop while an SSE
        // stream runs behind it. (N6, and app.js's /clear for the reasoning.)
        //
        // Nothing re-enters here while the dialog is up: openOverlay() makes
        // the settings modal inert behind it and only routes Escape to the
        // topmost overlay, so the × cannot be clicked and Escape cancels the
        // question rather than asking it again.
        const discard = await confirmDanger({
            title: 'Discard unsaved settings changes?',
            body: [
                'Nothing in Settings has been saved yet — every change since it opened, typed API keys included, is thrown away.',
                'Keep editing and use Save to keep them.',
            ],
            verb: 'Discard',
            cancelLabel: 'Keep editing',
        });
        // Cancel leaves the modal exactly as it was, edits and all. `_overlay`
        // is re-checked because the await is a gap: something else may have
        // torn the modal down while the question was on screen.
        if (!discard || !_overlay) return;
    }
    if (_closeOverlay) { _closeOverlay(); _closeOverlay = null; }
    if (_overlay) {
        document.body.removeChild(_overlay);
        _overlay = null;
    }
    _models = [];
    _openaiModels = [];
    _availableModels = [];
    _envVarNames = [];
    _envDenylist = [];
    _envAllowlist = [];
    _corsOrigins = [];
    _restartRequired = false;
    _searchQuery = '';
    _changedOnly = false;
    _schema = {};
    _invalidKeys.clear();
    clearTimeout(_statusTimer);
}

// Called by openOverlay() on Escape.
function _onEsc() {
    // Escape backs out of the search first — closing the whole modal because
    // the user wanted to clear a filter loses every unsaved edit.
    const search = document.getElementById('settings-search');
    if (search && search.value) {
        search.value = '';
        _applySettingsFilter('');
        return;
    }
    closeSettings();
}
