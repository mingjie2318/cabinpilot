from __future__ import annotations

import pytest

from cabinpilot.runtime.budget import Budget, BudgetExceeded, BudgetKind, BudgetTracker


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def test_steps_budget():
    tracker = BudgetTracker(Budget(max_steps=2), clock=FakeClock())
    tracker.start_step()
    tracker.start_step()
    with pytest.raises(BudgetExceeded) as exc:
        tracker.start_step()
    assert exc.value.kind is BudgetKind.STEPS


def test_token_budget():
    tracker = BudgetTracker(Budget(max_tokens=100), clock=FakeClock())
    tracker.record_usage(prompt_tokens=90, completion_tokens=30)
    with pytest.raises(BudgetExceeded) as exc:
        tracker.check()
    assert exc.value.kind is BudgetKind.TOKENS
    assert exc.value.used == 120


def test_wall_clock_budget():
    clock = FakeClock()
    tracker = BudgetTracker(Budget(wall_clock_s=1.0), clock=clock)
    clock.advance(1.5)
    with pytest.raises(BudgetExceeded) as exc:
        tracker.check()
    assert exc.value.kind is BudgetKind.WALL_CLOCK
    assert tracker.remaining_s() == 0.0


def test_snapshot_reports_usage():
    tracker = BudgetTracker(Budget(), clock=FakeClock())
    tracker.start_step()
    tracker.record_usage(10, 5)
    assert tracker.snapshot()["steps"] == 1
    assert tracker.snapshot()["tokens"] == 15
