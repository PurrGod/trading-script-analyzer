"""Confirmed range breakout over completed bars, distinct from squeeze signals.

This is a price-pattern definition, not a demonstrated trading edge. The caller
must exclude unfinished bars; an intrabar last price is not a completed close.

A confirmed breakout is:

    the level       the prior N-bar high (up) / low (down) — the range boundary
    the break       a close beyond the level, the FIRST such close
    the confirm     the next K-1 closes ALSO beyond the level (default K=2)
    the entry       the level itself, for a RETEST entry (low extension — the
                    opposite of chasing the impulse)
    the stop        back inside the range (the level, minus an ATR buffer)
    the target      the next GEX level beyond (passed in), else None

The dataclass's entry is a proposed retest level, not an assumed filled order.
The live runner reports the confirming closed candle's close as a price
reference. Research must model an executable subsequent entry separately.
Additional closes trade delay against failed-break rejection; neither a cheap
delay nor an improvement in performance is assumed.

Direction policy: the level and the closes decide direction; the GEX is used
only for the target (where the move is likely to stall), never asserted as a
direction. Pure function over closed bars, so it is safe to recompute every poll.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

LOOKBACK = 20        # bars defining the range boundary
CONFIRM_BARS = 2     # consecutive closes beyond the level required
ATR_STOP = 0.5       # stop buffer beyond the level, in ATR


@dataclass(frozen=True)
class ConfirmedBreakout:
    """A held range break. direction: 'up' | 'down'."""

    direction: str
    level: float
    confirm_bars: int
    break_index: int          # index (in the passed frame) of the first break
    entry: float              # the level, for a retest entry
    stop: float
    target: float | None
    atr: float | None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "direction": self.direction, "level": self.level,
            "confirm_bars": self.confirm_bars, "entry": self.entry,
            "stop": self.stop, "target": self.target, "atr": self.atr,
            "notes": self.notes,
        }


def confirmed_breakout(bars: pd.DataFrame, *, lookback: int = LOOKBACK,
                       confirm: int = CONFIRM_BARS,
                       atr: float | None = None,
                       target_up: float | None = None,
                       target_down: float | None = None) -> ConfirmedBreakout | None:
    """Return a confirmed breakout that completed on the LAST bar, or None.

    `bars` must have high/low/close columns. The level is the prior `lookback`
    highs/lows EXCLUDING the bars that form the break, so the level is a real
    boundary, not the break itself.
    """
    # Need `lookback` range bars + `confirm` break bars; the bar before the
    # first break is the last range bar, so it is already inside the window.
    if bars is None or len(bars) < lookback + confirm:
        return None
    if not {"high", "low", "close"}.issubset(bars.columns):
        return None

    close = pd.to_numeric(bars["close"], errors="coerce").to_numpy(dtype=float)
    high = pd.to_numeric(bars["high"], errors="coerce").to_numpy(dtype=float)
    low = pd.to_numeric(bars["low"], errors="coerce").to_numpy(dtype=float)
    if not (np.isfinite(close[-confirm - 1:]).all()
            and np.isfinite(high).all() and np.isfinite(low).all()):
        return None

    n = len(close)
    # The window of bars that define the range = the `lookback` bars before the
    # first break bar.
    first_break = n - confirm            # index of the earliest confirming bar
    win_lo = first_break - lookback
    if win_lo < 0:
        return None
    level_up = float(high[win_lo:first_break].max())
    level_dn = float(low[win_lo:first_break].min())

    def ok_up() -> bool:
        # first break crossed up, and every confirming bar stayed up
        return (close[first_break - 1] <= level_up
                and all(close[j] > level_up for j in range(first_break, n)))

    def ok_down() -> bool:
        return (close[first_break - 1] >= level_dn
                and all(close[j] < level_dn for j in range(first_break, n)))

    scale = atr if (isinstance(atr, (int, float)) and atr and atr > 0) else None
    buffer = (scale * ATR_STOP) if scale else max(0.05, level_up * 0.0004)

    if ok_up():
        return ConfirmedBreakout(
            direction="up", level=round(level_up, 4), confirm_bars=confirm,
            break_index=first_break, entry=round(level_up, 4),
            stop=round(level_up - buffer, 4),
            target=round(target_up, 2) if target_up else None, atr=scale,
            notes=[f"{confirm} closes above the {lookback}-bar high "
                   f"{level_up:.2f} — enter on the retest of the level"],
        )
    if ok_down():
        return ConfirmedBreakout(
            direction="down", level=round(level_dn, 4), confirm_bars=confirm,
            break_index=first_break, entry=round(level_dn, 4),
            stop=round(level_dn + buffer, 4),
            target=round(target_down, 2) if target_down else None, atr=scale,
            notes=[f"{confirm} closes below the {lookback}-bar low "
                   f"{level_dn:.2f} — enter on the retest of the level"],
        )
    return None
