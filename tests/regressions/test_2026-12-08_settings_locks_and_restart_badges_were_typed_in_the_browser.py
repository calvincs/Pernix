"""Settings decided which rows were locked and which needed a restart by itself.

`settings.js` carried a hand-written `LOCKED_KEYS` set and a `restart` prose
string per field. The server already publishes a `locked` flag per schema
record and is gaining a `restart_kind` ("", "server", "router", "tools"), so
the two lists could disagree: a key the server locks rendered as editable and
its save was dropped, and a restart badge could outlive the restart.

The modal now reads `locked` and `restart_kind` from the schema and falls back
to the hard-coded values only when the schema does not publish them. A locked
row is disabled and shows the lock note; the origins editor and the model-role
toggles honour the same flag.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SETTINGS_JS = Path(__file__).resolve().parents[2] / "static/js/components/modals/settings.js"
NODE = shutil.which("node")
requires_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _src() -> str:
    return SETTINGS_JS.read_text()


def _function(name: str) -> str:
    lines = _src().split("\n")
    start = next(i for i, ln in enumerate(lines) if re.match(rf"^(async\s+)?function {name}\s*\(", ln))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


def _const_block(name: str) -> str:
    src = _src()
    i = src.index(f"const {name} = ")
    j = src.index(";\n", i)
    return "var " + src[i + 6 : j + 1]


def _run(script: str):
    prelude = "\n".join(
        [
            _const_block("LOCKED_KEYS"),
            _const_block("RESTART_KIND_NOTES"),
            "var _schema = {};",
            _function("_schemaFor"),
            _function("_isLocked"),
            _function("_restartNote"),
        ]
    )
    out = subprocess.run([NODE, "-e", prelude + "\n" + script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@requires_node
def test_the_schema_flag_decides_the_lock():
    r = _run("""
        _schema = { trust_local_requests: { locked: true }, shell_security_mode: { locked: false },
                    auto_backup_failover: { locked: false } };
        console.log(JSON.stringify({
            trust: _isLocked('trust_local_requests'),
            shell: _isLocked('shell_security_mode'),
            failover: _isLocked('auto_backup_failover'),
        }));
    """)
    assert r == {"trust": True, "shell": False, "failover": False}


@requires_node
def test_without_the_schema_the_fallback_matches_todays_server():
    r = _run("""
        console.log(JSON.stringify({
            shell: _isLocked('shell_security_mode'),
            auth: _isLocked('auth_token'),
            failover: _isLocked('auto_backup_failover'),
            webhook: _isLocked('notify_webhook_url'),
            stdio: _isLocked('mcp_stdio_enabled'),
        }));
    """)
    # Failover toggle and webhook URL stay editable; the fallback carries the
    # server's whole lock list, so an older schema still shows stdio locked.
    assert r == {"shell": True, "auth": True, "failover": False, "webhook": False, "stdio": True}


@requires_node
def test_restart_kind_picks_the_badge_text_and_falls_back_to_the_field():
    r = _run("""
        _schema = { a: { restart_kind: 'router' }, b: { restart_kind: 'tools' }, c: { restart_kind: 'server' },
                    d: { restart_kind: '' } };
        console.log(JSON.stringify({
            a: _restartNote({ key: 'a' }),
            b: _restartNote({ key: 'b' }),
            c: _restartNote({ key: 'c' }),
            d: _restartNote({ key: 'd', restart: 'old prose' }),
            e: _restartNote({ key: 'e', restart: 'old prose' }),
            f: _restartNote({ key: 'f' }),
        }));
    """)
    assert r["a"].startswith("Applies after a restart (provider slots)")
    assert r["b"].startswith("Applies after a restart (tool set)")
    assert r["c"].startswith("Needs a server restart")
    assert r["d"] == ""  # the schema says no restart
    assert r["e"] == "old prose"  # no schema record: today's prose
    assert r["f"] == ""


def test_no_reader_of_the_hard_coded_set_is_left_outside_the_fallback():
    src = _src()
    uses = [m.start() for m in re.finditer(r"LOCKED_KEYS\.has\(", src)]
    assert len(uses) == 1 and src.index("function _isLocked") < uses[0]


def test_locked_list_editors_and_role_toggles_honour_the_flag():
    src = _src()
    assert "const locked = _isLocked('cors_origins');" in _function("_buildOriginsEditor")
    collect = _function("collectChanges")
    assert "!_isLocked('cors_origins')" in collect
    assert collect.count("_isLocked(field.key)") >= 2  # section rows and model-role rows
    assert "_restartNote(field)" in _function("_buildLabelCell")
    assert "_restartNote(field)" in _function("restartKeys")
    assert src.count("restart_kind") >= 2
