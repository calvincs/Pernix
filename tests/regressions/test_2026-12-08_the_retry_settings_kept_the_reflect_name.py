"""Regression — 2026-12-08, the retry settings kept the reflect name.

The check-retry cap was still called reflect_max_retries[_worker] after the
LLM reflect grade it once capped was removed. It is now check_max_retries
and check_max_retries_worker. A saved file with the old names keeps its
values (a saved 0 still turns retries off) whatever its settings_version,
the next save writes only the new names, and a settings POST from a tab
loaded before the rename is saved under the new name.
"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import config
from config import Settings, settings


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", path)
    return path


def test_the_old_names_are_gone_from_settings():
    names = set(vars(Settings()))
    assert {"check_max_retries", "check_max_retries_worker"} <= names
    assert not {"reflect_max_retries", "reflect_max_retries_worker"} & names


@pytest.mark.parametrize("version", [0, 1])
def test_a_saved_old_name_is_read_under_the_new_name(settings_path, version, caplog):
    settings_path.write_text(
        json.dumps({"settings_version": version, "reflect_max_retries": 0, "reflect_max_retries_worker": 4})
    )
    with caplog.at_level(logging.INFO, logger="pernix.config"):
        s = Settings.load()
    assert s.check_max_retries == 0
    assert s.check_max_retries_worker == 4
    assert sum("reflect_max_retries " in r.getMessage() for r in caplog.records) == 1
    s.save()
    saved = json.loads(settings_path.read_text())
    assert saved["check_max_retries"] == 0 and saved["check_max_retries_worker"] == 4
    assert "reflect_max_retries" not in saved and "reflect_max_retries_worker" not in saved


def test_the_new_name_wins_when_both_are_saved(settings_path):
    settings_path.write_text(json.dumps({"settings_version": 1, "reflect_max_retries": 5, "check_max_retries": 1}))
    assert Settings.load().check_max_retries == 1


async def test_a_post_of_the_old_name_is_saved_under_the_new_name(settings_path, monkeypatch):
    from api.routers import health

    monkeypatch.setattr(settings, "check_max_retries", settings.check_max_retries)
    app = FastAPI()
    app.include_router(health.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/settings", json={"reflect_max_retries": 3})
    assert resp.status_code == 200
    assert settings.check_max_retries == 3
    assert json.loads(settings_path.read_text())["check_max_retries"] == 3
