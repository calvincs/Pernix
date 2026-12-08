"""Settings still typed a floor of 60 beside the snooze cycle time limit.

The server takes 30 seconds as the floor for `snooze_max_cycle_seconds`
(`_SETTING_BOUNDS` in api/routers/health.py) and publishes it through the
settings schema. The row in `settings.js` kept its own `min: 60`, which is
what the browser enforced whenever the schema did not load: a value of 45
was then refused in the browser and accepted by the server.

The row now carries no bound of its own; the schema's range is the only one.
"""

from __future__ import annotations

import re
from pathlib import Path

SETTINGS_JS = Path(__file__).resolve().parents[2] / "static/js/components/modals/settings.js"


def test_the_cycle_row_carries_no_client_floor():
    line = next(ln for ln in SETTINGS_JS.read_text().splitlines() if "key: 'snooze_max_cycle_seconds'" in ln)
    assert not re.search(r"\bmin:\s*\d", line), line


def test_the_server_still_publishes_the_floor():
    from api.routers.health import _SETTING_BOUNDS

    assert "snooze_max_cycle_seconds" in _SETTING_BOUNDS
