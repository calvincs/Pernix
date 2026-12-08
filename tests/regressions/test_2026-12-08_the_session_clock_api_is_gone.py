"""The scheduler's session clock and its client wrappers are gone.

The clock (llm_session_timeout, 0 = off by default) counted wall-clock time
from a session's first LLM slot and refused later acquires once it ran out.
Its API (remaining/extend/ensure/renew/reset and the timeout error) had no
caller left once the top-ups were removed. No source module may reach for it
again. The field itself is deleted too; only config.py still names it, in
the list of removed keys load() warns about.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLOCK_API = re.compile(
    r"extend_session_budget|ensure_session_budget|renew_phase_budget|phase_budget_ceiling"
    r"|reset_session_budget|session_seconds_remaining|LLMSessionTimeoutError"
    r"|MAX_SESSION_WALL_CLOCK_S|_session_first_active|_session_timeout_override"
)
# config.py names the key only in _REMOVED_KEYS (the load-time notice).
FIELD_HOLDERS = {"config.py"}


def _sources():
    for top in ("core", "sessions", "api", "db", "tools"):
        yield from (ROOT / top).rglob("*.py")
    yield ROOT / "config.py"
    yield ROOT / "server.py"


def test_no_source_reads_the_session_clock_api():
    offenders = []
    for path in _sources():
        if not path.exists():
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if CLOCK_API.search(code):
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert offenders == []


def test_only_the_field_holders_name_the_setting():
    offenders = []
    for path in _sources():
        if not path.exists():
            continue
        rel = str(path.relative_to(ROOT))
        if rel in FIELD_HOLDERS:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "llm_session_timeout" in line.split("#", 1)[0]:
                offenders.append(f"{rel}:{n}")
    assert offenders == []


def test_the_scheduler_has_no_clock():
    from core.llm import client, semaphore
    from core.llm.semaphore import SessionAwareLLMScheduler

    sem = SessionAwareLLMScheduler(max_concurrent=1)
    for name in ("session_seconds_remaining", "extend_session_budget", "ensure_session_budget", "renew_phase_budget"):
        assert not hasattr(sem, name)
        assert not hasattr(client, name)
    assert not hasattr(client, "reset_session_budget")
    assert not hasattr(semaphore, "LLMSessionTimeoutError")
    with pytest.raises(TypeError):
        SessionAwareLLMScheduler(max_concurrent=1, session_timeout=1800.0)


def test_the_slot_wait_meter_survives():
    from core.llm import client
    from core.llm.semaphore import SessionAwareLLMScheduler

    assert client.slot_wait_seconds("") == 0.0
    assert SessionAwareLLMScheduler(max_concurrent=1).waiting_seconds("nobody") == 0.0


def test_config_names_the_key_only_as_removed():
    import config

    src = (ROOT / "config.py").read_text(encoding="utf-8")
    assert "llm_session_timeout: int" not in src
    assert "llm_session_timeout" in config._REMOVED_KEYS
