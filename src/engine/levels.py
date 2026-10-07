"""Supply / demand level detection — the testable version of "supply zones".

A *supply* level is a swing high that was followed by a significant drop:
sellers overwhelmed buyers there, so traders expect rejection on a retest.
A *demand* level is the mirror (a swing low followed by a significant rally).

This module turns the discretionary "draw a rectangle where price reversed"
idea into a numeric, falsifiable flag that the backtester can measure.

All detection is strictly backward-looking: a swing is only confirmed once
`right` bars have printed after it, so there is no lookahead bias.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

SUPPLY = "supply"
DEMAND = "demand"


@dataclass(frozen=True)
class Level:
    """A prior rejection level."""

    price: float
    kind: str        # "supply" (resistance) or "demand" (support)
    strength: float  # size of the reversal, in ATR multiples


def detect_levels(
    high,
    low,
    atr: float,
    left: int = 3,
    right: int = 3,
    min_reversal_atr: float = 1.0,
    max_levels: int = 12,
) -> List[Level]:
    """Find supply/demand levels in a window of OHLC bars.

    Args:
        high / low: price arrays for the lookback window.
        atr: ATR to scale the significance threshold (use the 5-min ATR).
        left / right: fractal half-width. A swing high needs `left` lower
            highs before it and `right` lower highs after it.
        min_reversal_atr: minimum reversal after the swing (in ATR) for the
            level to count as a real rejection.
        max_levels: keep only the strongest N levels.

    Returns:
        List of Level, strongest first.
    """
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    n = len(high)
    levels: List[Level] = []

    if n < left + right + 2 or not np.isfinite(atr) or atr <= 0:
        return levels

    from numpy.lib.stride_tricks import sliding_window_view

    w = left + right + 1
    span = right * 3

    # Centered rolling extremes for swing detection (vectorized).
    hi_win = sliding_window_view(high, w).max(axis=1)   # k -> max(high[k:k+w])
    lo_win = sliding_window_view(low, w).min(axis=1)
    c_hi = np.full(n, -np.inf)
    c_lo = np.full(n, np.inf)
    c_hi[left : left + len(hi_win)] = hi_win
    c_lo[left : left + len(lo_win)] = lo_win

    # Forward extremes after each bar: fmin[j] = min(low[j+1 : j+1+span]).
    fmin = np.full(n, np.inf)
    fmax = np.full(n, -np.inf)
    if n > span:
        fw_low = sliding_window_view(low, span).min(axis=1)    # k -> min(low[k:k+span])
        fw_high = sliding_window_view(high, span).max(axis=1)
        fmin[0 : n - span] = fw_low[1 : n - span + 1]
        fmax[0 : n - span] = fw_high[1 : n - span + 1]

    for j in range(left, n - right):
        hi_j = high[j]
        lo_j = low[j]

        # ---- swing high → supply ----
        if hi_j >= c_hi[j]:
            drop = hi_j - fmin[j]
            if drop >= min_reversal_atr * atr:
                levels.append(Level(float(hi_j), SUPPLY, round(drop / atr, 3)))

        # ---- swing low → demand ----
        if lo_j <= c_lo[j]:
            rise = fmax[j] - lo_j
            if rise >= min_reversal_atr * atr:
                levels.append(Level(float(lo_j), DEMAND, round(rise / atr, 3)))

    levels.sort(key=lambda lv: lv.strength, reverse=True)
    return levels[:max_levels]


def level_confluence(
    levels: List[Level],
    price: float,
    is_call: bool,
    tol: float,
) -> Tuple[bool, Optional[Level]]:
    """Is `price` within `tol` of an aligned rejection level?

    Aligned means: a PUT (bearish) signal near a *supply* level, or a CALL
    (bullish) signal near a *demand* level. Returns (flag, nearest level).
    """
    want = DEMAND if is_call else SUPPLY
    best: Optional[Tuple[float, Level]] = None
    for lv in levels:
        if lv.kind != want:
            continue
        d = abs(price - lv.price)
        if d <= tol and (best is None or d < best[0]):
            best = (d, lv)
    if best is None:
        return False, None
    return True, best[1]
