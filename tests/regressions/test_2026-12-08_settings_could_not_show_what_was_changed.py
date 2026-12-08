"""Settings had no way to list the values that differ from their defaults.

With two hundred settings across seven tabs, finding what an install had
changed meant opening every tab and reading every default line. A
"Changed from default" box now sits beside the search. It narrows the same
filter to rows whose control differs from the schema default (`_isAtDefault`)
and combines with a query. It never offers the push keys, write-only and
API-key rows, or the model lists that may be filled from the environment.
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


@requires_node
def test_only_rows_off_their_default_count_as_changed():
    code = "\n".join(
        [
            _const_block("CHANGED_FILTER_EXCLUDED"),
            _const_block("_UNPUBLISHED_TYPES"),
            "var _schema = {};",
            _function("_schemaFor"),
            _function("_controlValue"),
            _function("_parseJsonField"),
            _function("_isAtDefault"),
            _function("_rowChanged"),
            r"""
            const FIELDS = [
              { key: 'shell_timeout', type: 'number' }, { key: 'scout_enabled', type: 'bool' },
              { key: 'notify_webhook_url', type: 'writeonly' }, { key: 'vapid_subject', type: 'text' },
              { key: 'unknown', type: 'number' },
            ];
            function allSettingFields() { return FIELDS; }
            _schema = { shell_timeout: { default: 600 }, scout_enabled: { default: true },
                        notify_webhook_url: { default: '' }, vapid_subject: { default: 'x' } };
            const inputs = {
              'setting-shell_timeout': { value: '900' }, 'setting-scout_enabled': { checked: true },
              'setting-notify_webhook_url': { value: 'typed' }, 'setting-vapid_subject': { value: 'y' },
              'setting-unknown': { value: '5' },
            };
            var document = { getElementById: id => inputs[id] || null };
            const r = k => _rowChanged({ dataset: { key: k } });
            const out = { timeout: r('shell_timeout'), scout: r('scout_enabled'), webhook: r('notify_webhook_url'),
                          vapid: r('vapid_subject'), unknown: r('unknown') };
            inputs['setting-shell_timeout'].value = '600';
            out.back = r('shell_timeout');
            console.log(JSON.stringify(out));
            """,
        ]
    )
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r == {
        "timeout": True,
        "scout": False,
        "webhook": False,
        "vapid": False,
        "unknown": False,
        "back": False,
    }


def test_the_box_sits_beside_the_search_and_drives_the_filter():
    bar = _function("buildSearchBar")
    assert "id: 'settings-changed-only'" in bar
    assert "Changed from default" in bar
    filt = _function("_applySettingsFilter")
    assert "_changedOnly" in filt and "_rowChanged(row)" in filt
    excluded = _const_block("CHANGED_FILTER_EXCLUDED")
    for key in ("vapid_private_key", "vapid_public_key", "openrouter_models", "openai_models"):
        assert f"'{key}'" in excluded
