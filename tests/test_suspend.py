"""lbot/suspend.py: the per-loop stall detector."""
from __future__ import annotations

import pytest

from lbot.suspend import SuspendDetector


class Clocks:
    def __init__(self):
        self.w, self.m = 1_000_000.0, 50.0

    def step(self, wall: float, mono: float | None = None):
        self.w += wall
        self.m += wall if mono is None else mono


def det(c: Clocks, expected=1.0, threshold=30.0) -> SuspendDetector:
    return SuspendDetector(expected, threshold, wall=lambda: c.w, mono=lambda: c.m)


def test_first_check_only_starts_the_clocks():
    c = Clocks()
    d = det(c)
    assert d.check() is None


def test_normal_ticks_are_quiet():
    c = Clocks()
    d = det(c)
    d.check()
    for _ in range(100):
        c.step(1.0)
        assert d.check() is None
    assert d.count == 0


def test_windows_style_sleep_both_clocks_jump():
    # Windows / Python 3.12: GetTickCount64 counts sleep, so monotonic jumps with the wall clock
    c = Clocks()
    d = det(c)
    d.check()
    c.step(39.7 * 3600)
    g = d.check()
    assert g is not None and g.seconds == pytest.approx(39.7 * 3600)
    assert abs(g.clock_jump_s) < 1e-6
    assert d.count == 1 and d.longest_s == pytest.approx(39.7 * 3600)


def test_linux_style_suspend_only_wall_jumps():
    # Linux: CLOCK_MONOTONIC stops while suspended
    c = Clocks()
    d = det(c)
    d.check()
    c.step(4.46 * 3600, mono=1.0)
    g = d.check()
    assert g is not None
    assert g.seconds == pytest.approx(4.46 * 3600)
    assert g.clock_jump_s == pytest.approx(4.46 * 3600 - 1.0)


def test_ram_stall_just_over_threshold():
    c = Clocks()
    d = det(c, expected=1.0, threshold=30.0)
    d.check()
    c.step(30.5)                      # 29.5 s late: not yet
    assert d.check() is None
    c.step(31.5)                      # 30.5 s late
    assert d.check() is not None


def test_wall_clock_moved_back_is_reported():
    c = Clocks()
    d = det(c)
    d.check()
    c.step(-120.0, mono=1.0)
    g = d.check()
    assert g is not None and g.clock_jump_s == pytest.approx(-121.0)


def test_reset_forgets_a_deliberate_pause():
    c = Clocks()
    d = det(c)
    d.check()
    c.step(600.0)
    d.reset()
    assert d.check() is None


def test_bad_arguments():
    with pytest.raises(ValueError):
        SuspendDetector(-1.0)
    with pytest.raises(ValueError):
        SuspendDetector(1.0, 0.0)
