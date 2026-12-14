"""Unit tests for the scheduler loop limits and interval sleep."""

from __future__ import annotations

import pytest

from clk_harness.orchestration import scheduler as scheduler_mod
from clk_harness.orchestration.scheduler import Scheduler


class FakeTime:
    """A manually advanced clock, so the tests never really sleep."""

    def __init__(self):
        self.now = 0.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch):
    ft = FakeTime()
    monkeypatch.setattr(scheduler_mod, "time", ft)
    return ft


def test_loop_stops_when_fn_returns_false(fake_time):
    calls = []

    def fn(i):
        calls.append(i)
        return i < 3

    assert Scheduler(interval_s=0).loop(fn) == 3
    assert calls == [1, 2, 3]
    assert fake_time.slept == []


def test_loop_stops_at_max_iterations(fake_time):
    calls = []
    out = Scheduler(interval_s=0).loop(lambda i: calls.append(i) or True, max_iterations=4)
    assert out == 4
    assert calls == [1, 2, 3, 4]


def test_loop_sleeps_the_interval_between_iterations(fake_time):
    calls = []

    def fn(i):
        calls.append(i)
        return i < 3

    assert Scheduler(interval_s=0.5).loop(fn) == 3
    assert calls == [1, 2, 3]
    assert fake_time.slept == [0.5, 0.5]


def test_loop_stops_when_the_budget_is_exhausted(fake_time):
    calls = []
    out = Scheduler(interval_s=0.2, budget_s=0.5).loop(lambda i: calls.append(i) or True)
    assert out == 4
    assert calls == [1, 2, 3, 4]
    assert fake_time.slept == [0.2, 0.2, 0.2]


def test_loop_ends_on_an_exception_and_returns_the_count(fake_time):
    seen = []

    def fn(i):
        seen.append(i)
        if i == 2:
            raise RuntimeError("boom")
        return True

    assert Scheduler(interval_s=0).loop(fn) == 2
    assert seen == [1, 2]


def test_loop_logs_the_exception(fake_time, monkeypatch):
    logged = []
    monkeypatch.setattr(scheduler_mod, "log_exception", lambda *args: logged.append(args))

    def fn(i):
        raise RuntimeError("boom")

    assert Scheduler(interval_s=0).loop(fn) == 1
    assert logged
