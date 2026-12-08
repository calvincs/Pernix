"""Settings showed rows for limits that no longer do anything, at full height.

`tool_timeout`, `llm_session_timeout`, `rlm_max_iterations` and
`rlm_max_concurrent_subcalls` had rows (and a paragraph for the session
clock) while the code that read them was going away, and every timeout and
size cap sat beside the settings people actually change, under labels such as
"Max Tool Rounds" that described a hard stop which is now a progress check.

The layout is now: the three provider concurrency fields, the paid spend alert
and the worker count stay in the main rows with plain labels; the limits are
flagged `advanced: true`; the four dead rows are gone.
"""

from __future__ import annotations

import re
from pathlib import Path

SETTINGS_JS = Path(__file__).resolve().parents[2] / "static/js/components/modals/settings.js"

MAIN = {
    "llm_max_concurrent": "Ollama: requests at once",
    "openai_max_concurrent": "OpenAI-compatible: requests at once",
    "openrouter_max_concurrent": "OpenRouter: requests at once",
    "paid_spend_alert_usd": "Paid spend alert (USD per day)",
    "max_concurrent_workers": "Workers at once",
}
ADVANCED = {
    "shell_timeout",
    "max_tool_rounds",
    "rlm_timeout_seconds",
    "rlm_max_subcalls",
    "rlm_max_depth",
    "scout_timeout",
    "scout_max_rounds",
    "mcp_call_timeout",
    "mcp_connect_timeout",
    "mcp_idle_seconds",
    "mcp_max_servers",
    "mcp_max_tools_per_server",
    "mcp_refresh_interval_s",
    "browser_timeout",
    "shell_address_space_limit_bytes",
    "shell_fsize_limit_bytes",
    "max_file_write_size",
    "max_edit_read_size",
    "max_fetch_size",
    "snooze_max_cycle_seconds",
    "forced_followup_max_per_turn",
    "fallback_burn_min_tokens",
    "notify_webhook_timeout",
    "view_prune_pressure",
    "view_prune_keep_recent",
    "view_prune_min_chars",
}
REMOVED = {"tool_timeout", "llm_session_timeout", "rlm_max_iterations", "rlm_max_concurrent_subcalls"}


def _record(key: str) -> str:
    """The text of one field literal, from `{ key: '<key>'` (or `key: '<key>'`
    on its own line) to the closing brace of that literal."""
    src = SETTINGS_JS.read_text()
    m = re.search(rf"\{{\s*key: '{key}',", src)
    assert m, f"no row for {key}"
    depth, i = 0, m.start()
    while True:
        ch = src[i]
        depth += ch == "{"
        depth -= ch == "}"
        i += 1
        if depth == 0:
            return src[m.start() : i]


def test_main_rows_have_plain_labels_and_stay_out_of_the_fold():
    for key, label in MAIN.items():
        rec = _record(key)
        assert f"label: '{label}'" in rec, key
        assert "advanced: true" not in rec, key
        assert "hint:" in rec, key


def test_limits_are_in_the_advanced_fold():
    for key in ADVANCED:
        assert "advanced: true" in _record(key), key
    assert "label: 'Progress check every (steps)'" in _record("max_tool_rounds")


def test_dead_rows_are_gone():
    src = SETTINGS_JS.read_text()
    for key in REMOVED:
        assert f"key: '{key}'" not in src, key
    assert "Session LLM Timeout" not in src


def test_the_spend_stop_is_not_built():
    assert "paid_spend_stop_usd" not in SETTINGS_JS.read_text()
