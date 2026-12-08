"""RLM sub-call concurrency was a setting unrelated to the model's slots.

rlm_max_concurrent_subcalls (3) was used whatever the sub-call provider
could serve, so on a one-slot server a run queued two calls behind itself,
and on a wide provider it left slots idle. A run now takes the capacity of
the sub-call provider's slot scheduler, capped at 4, and falls back to 3
when that cannot be read.
"""

from types import SimpleNamespace

import pytest

import core.extensions.rlm as rlm
from core.extensions.rlm import _subcall_concurrency


def _client(capacity):
    sem = SimpleNamespace(capacity=capacity)
    router = SimpleNamespace(get_provider=lambda model: SimpleNamespace(name="p"), get_semaphore=lambda p: sem)
    return SimpleNamespace(router=router)


@pytest.mark.parametrize("capacity,expected", [(1, 1), (3, 3), (8, 4)])
def test_concurrency_follows_the_provider_capacity(capacity, expected):
    assert _subcall_concurrency(_client(capacity), "m") == expected


def test_a_lookup_error_falls_back_to_three():
    def boom(model):
        raise RuntimeError("no provider")

    client = SimpleNamespace(router=SimpleNamespace(get_provider=boom, get_semaphore=lambda p: None))
    assert _subcall_concurrency(client, "m") == 3
    assert _subcall_concurrency(object(), "m") == 3
    assert _subcall_concurrency(_client(0), "m") == 3


def test_the_cap_is_read_at_call_time(monkeypatch):
    monkeypatch.setattr(rlm, "RLM_SUBCALL_CONCURRENCY_MAX", 2)
    assert _subcall_concurrency(_client(8), "m") == 2


def test_the_setting_is_not_read():
    import inspect

    assert "rlm_max_concurrent_subcalls" not in inspect.getsource(rlm)
