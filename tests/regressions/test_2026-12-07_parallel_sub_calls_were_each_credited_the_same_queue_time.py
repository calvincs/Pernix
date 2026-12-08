"""Regression — 2026-12-07, parallel sub-calls were each credited the same queue time.

The RLM run clock gives back the time a call spends queued for a local LLM
slot. It added each call's wait when the call ended. Eight sub-calls that
queued for the same 60 s were credited 480 s, so a run that fans out could
stretch its deadline far past the time it had actually lost (up to the hard
ceiling of three budgets).

The credit is now the wall-clock union: time during which at least one of
the run's calls was queued.
"""

from __future__ import annotations

import pytest

from core.extensions.rlm.engine import RunClock
from core.llm import semaphore as semmod


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 5_000.0}
    monkeypatch.setattr(semmod.time, "monotonic", lambda: now["t"])
    return now


def test_calls_queued_at_the_same_time_are_credited_once(clock):
    run = RunClock(900.0)
    run.start()
    meters = [run.new_meter() for _ in range(8)]
    for m in meters:
        run.track(m)
        m.begin()
    clock["t"] += 60.0
    # Live queue time already extends the deadline, by 60 s, not 480.
    assert run.deadline() == pytest.approx(5_000.0 + 900.0 + 60.0)
    for m in meters:
        m.end()
        run.untrack(m)
    assert run.credit == pytest.approx(60.0)
    assert run.deadline() == pytest.approx(5_000.0 + 900.0 + 60.0)


def test_overlapping_waits_count_their_union_and_separate_waits_add_up(clock):
    run = RunClock(900.0)
    run.start()
    a, b, c = run.new_meter(), run.new_meter(), run.new_meter()
    for m in (a, b, c):
        run.track(m)
    a.begin()  # a: 0..40
    clock["t"] += 20
    b.begin()  # b: 20..70
    clock["t"] += 20
    a.end()
    run.untrack(a)
    clock["t"] += 30
    b.end()
    run.untrack(b)
    assert run.credit == pytest.approx(70.0)  # union of 0..40 and 20..70
    clock["t"] += 100  # nobody queued: model time, no credit
    c.begin()  # c: 170..180
    clock["t"] += 10
    assert run.credit == pytest.approx(80.0)  # the live wait counts at once
    c.end()
    run.untrack(c)
    assert run.credit == pytest.approx(80.0)
    assert run.deadline() == pytest.approx(5_000.0 + 900.0 + 80.0)


def test_the_hard_ceiling_still_holds(clock):
    run = RunClock(100.0)
    run.start()
    m = run.new_meter()
    run.track(m)
    m.begin()
    clock["t"] += 10_000
    assert run.deadline() == run.hard_deadline() == pytest.approx(5_000.0 + 300.0)


def test_a_meter_from_elsewhere_is_still_credited_on_its_own(clock):
    run = RunClock(900.0)
    run.start()
    m = semmod.SlotWaitMeter()
    run.track(m)
    m.begin()
    clock["t"] += 30
    assert run.deadline() == pytest.approx(5_000.0 + 900.0 + 30.0)
    m.end()
    run.untrack(m)
    assert run.credit == pytest.approx(30.0)
