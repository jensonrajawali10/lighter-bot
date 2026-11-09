"""Suspend / stall detector shared by the market maker and the pair bot.

A laptop sleep, a hibernate or a RAM stall freezes every loop of the process at once, so comparing one loop's
heartbeat with another loop's (what the pair bot did before, lbot/strategies/delta_neutral.py) misses long sleeps:
both loops wake together and neither looks late. Here each loop measures its OWN gap, the time since its previous
check, on both clocks:

- Windows, Python 3.12: time.monotonic() is GetTickCount64, which keeps counting through sleep, so both clocks
  show the gap.
- Linux: CLOCK_MONOTONIC stops during suspend, so only the wall clock shows it.

The detector takes the larger of the two gaps as the stall, and reports a wall/monotonic divergence separately (a
suspend that monotonic did not count, or someone moving the wall clock).

Usage (one detector per loop, checked once per iteration):

    det = SuspendDetector(expected_s=tick_s, threshold_s=30.0)
    gap = det.check()
    if gap is not None:      # the loop was frozen for gap.seconds
        ...reconcile with the venue, alert, never apply one funding poll across the whole gap...
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Gap:
    wall_s: float            # wall-clock seconds since the previous check
    mono_s: float            # monotonic seconds since the previous check
    started_wall: float      # wall-clock time of the previous check (the last moment the loop ran)

    @property
    def seconds(self) -> float:
        """How long the loop was away, whichever clock saw more of it."""
        return max(self.wall_s, self.mono_s)

    @property
    def clock_jump_s(self) -> float:
        """Wall minus monotonic: about 0 on Windows, the suspend length on Linux, or a manual clock change."""
        return self.wall_s - self.mono_s

    def describe(self) -> str:
        return (f"loop frozen {self.seconds:.0f} s (wall {self.wall_s:.0f} s, monotonic {self.mono_s:.0f} s)")


class SuspendDetector:
    """check() returns a Gap when the time since the previous check exceeds expected_s + threshold_s on either
    clock, or when the two clocks disagree by more than threshold_s; otherwise None. The first call only
    starts the clocks."""

    def __init__(self, expected_s: float, threshold_s: float = 30.0, *,
                 wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        if expected_s < 0 or threshold_s <= 0:
            raise ValueError("expected_s must be >= 0 and threshold_s > 0")
        self.expected_s = float(expected_s)
        self.threshold_s = float(threshold_s)
        self._wall, self._mono = wall, mono
        self._last: tuple[float, float] | None = None
        self.count = 0                      # gaps seen so far
        self.longest_s = 0.0                # the longest gap seen so far

    def reset(self) -> None:
        """Forget the previous check (after a deliberate pause, so the pause is not reported as a stall)."""
        self._last = None

    def check(self) -> Gap | None:
        w, m = self._wall(), self._mono()
        last, self._last = self._last, (w, m)
        if last is None:
            return None
        dw, dm = w - last[0], m - last[1]
        late = max(dw, dm) - self.expected_s > self.threshold_s
        diverged = abs(dw - dm) > self.threshold_s
        if not (late or diverged):
            return None
        gap = Gap(wall_s=dw, mono_s=dm, started_wall=last[0])
        self.count += 1
        self.longest_s = max(self.longest_s, gap.seconds)
        return gap
