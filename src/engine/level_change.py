"""Level-change tags for the GEX ladder: is a strike building or fading?

A level's value says where it is; its direction of change says whether it is
still doing something. This module turns a strike's change over a window into
one of four states, using the vocabulary in README.md:

    DEEPEN  negative strike, magnitude growing   (a pit gaining fuel)
    FILL    negative strike, magnitude shrinking (a pit running out)
    BUILD   positive strike, magnitude growing   (a wall gaining weight)
    MELT    positive strike, magnitude shrinking (a wall losing weight)

Two guards keep the tags usable live:

- A magnitude floor: strikes below FLOOR are noise and are never tagged.
- Confirmation: the vendor publishes the ladder about once a minute, so one
  reading is one step of noise. A tag changes only after CONFIRM consecutive
  updates agree. Measured on the 2026-11-02 archive, a 5-minute window flips
  about 10-13 times an hour raw and about 3-4 times an hour confirmed.
"""
from __future__ import annotations

import math

THRESH = 0.25e9
"""Minimum change over the window, in vendor units, before a tag fires (0.25bn)."""

FLOOR = 0.25e9
"""Strikes smaller than this (in absolute terms) are not tagged (0.25bn)."""

CONFIRM = 3
"""Consecutive ladder updates that must agree before a tag changes."""

NEUTRAL = "-"


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def raw_tag(total, change) -> str:
    """The unconfirmed state for one strike from its total and window change."""
    if not _finite(total) or not _finite(change) or abs(total) < FLOOR:
        return NEUTRAL
    if abs(change) < THRESH:
        return NEUTRAL
    growing = (change > 0) == (total > 0)
    if total < 0:
        return "DEEPEN" if growing else "FILL"
    return "BUILD" if growing else "MELT"


class LevelTagger:
    """Confirms tags across ladder updates. Call `update` once per new ladder."""

    def __init__(self, confirm: int = CONFIRM):
        self.confirm = max(1, int(confirm))
        self.state: dict[float, str] = {}
        self._cand: dict[float, str] = {}
        self._run: dict[float, int] = {}

    def update(self, readings: dict[float, tuple[float, float | None]]) -> dict[float, str]:
        """`readings` maps strike -> (total, change over window). Returns confirmed tags."""
        for strike in list(self.state):
            if strike not in readings:
                self.state.pop(strike, None)
                self._cand.pop(strike, None)
                self._run.pop(strike, None)

        for strike, (total, change) in readings.items():
            raw = raw_tag(total, change)
            current = self.state.get(strike, NEUTRAL)
            if raw == current:
                self._cand.pop(strike, None)
                self._run.pop(strike, None)
                continue
            if self._cand.get(strike) == raw:
                self._run[strike] = self._run.get(strike, 0) + 1
            else:
                self._cand[strike] = raw
                self._run[strike] = 1
            if self._run[strike] >= self.confirm:
                self.state[strike] = raw
                self._cand.pop(strike, None)
                self._run.pop(strike, None)
        return {s: self.state.get(s, NEUTRAL) for s in readings}


def migrating_pit(tags: dict[float, str], change: dict[float, float],
                  price: float, state: str = "DEEPEN") -> tuple[float, float] | None:
    """The below-price strike with the largest confirmed move in `state`.

    Returns (strike, change) or None. The pit that is deepening fastest is the
    likely next target; the one that is filling is where a move is running out.
    """
    if not _finite(price):
        return None
    cands = [(s, change[s]) for s, t in tags.items()
             if t == state and s < price and s in change and _finite(change[s])]
    if not cands:
        return None
    if state == "DEEPEN":
        return min(cands, key=lambda x: x[1])      # most negative = deepest growth
    return max(cands, key=lambda x: x[1])          # FILL: most positive = most filled
