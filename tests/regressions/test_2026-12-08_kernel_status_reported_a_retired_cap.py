"""2026-12-08: the kernel cap is derived from the worker limit, but the
status endpoint still reported the retired setting as its "max"."""

import inspect

import pytest

from api.routers import sessions as sessions_router
from config import settings


def test_the_route_does_not_read_the_setting():
    assert "kernel_max_concurrent" not in inspect.getsource(sessions_router)


@pytest.mark.asyncio
async def test_max_follows_the_worker_limit(monkeypatch):
    monkeypatch.setattr(settings, "session_kernel_enabled", False)
    monkeypatch.setattr(settings, "max_concurrent_workers", 9)
    assert (await sessions_router.kernel_status())["max"] == 11
    monkeypatch.setattr(settings, "max_concurrent_workers", 0)
    assert (await sessions_router.kernel_status())["max"] == 3
