"""Tests for supply/demand level detection (src/engine/levels.py)."""

import numpy as np

from src.engine.levels import DEMAND, SUPPLY, detect_levels, level_confluence


def _mk(highs, lows=None):
    highs = np.asarray(highs, dtype=float)
    lows = highs - 1.0 if lows is None else np.asarray(lows, dtype=float)
    return highs, lows


def test_detects_supply_and_demand():
    # Rally to 100 then drop ~7 -> supply at 100; dip to 90 then rally -> demand.
    highs = [95, 96, 97, 98, 99, 100, 99, 98, 97, 96, 95, 94, 93, 92, 91, 90, 91, 92, 93, 94, 95, 96, 97, 98]
    h, l = _mk(highs)
    levels = detect_levels(h, l, atr=1.0, left=2, right=2, min_reversal_atr=1.5)
    kinds = {lv.kind for lv in levels}
    assert SUPPLY in kinds and DEMAND in kinds
    assert any(abs(lv.price - 100.0) < 1e-9 for lv in levels)
    assert any(abs(lv.price - 89.0) < 1e-9 for lv in levels)


def test_confluence_alignment():
    highs = [95, 96, 97, 98, 99, 100, 99, 98, 97, 96, 95, 94, 93, 92, 91, 90, 91, 92, 93, 94, 95, 96, 97, 98]
    h, l = _mk(highs)
    levels = detect_levels(h, l, atr=1.0, left=2, right=2, min_reversal_atr=1.5)

    # PUT near the supply level (100) -> aligned
    assert level_confluence(levels, 100.0, is_call=False, tol=0.5)[0] is True
    # PUT far from any supply -> not aligned
    assert level_confluence(levels, 95.0, is_call=False, tol=0.5)[0] is False
    # CALL near the demand level (89) with a wider tolerance -> aligned
    assert level_confluence(levels, 89.2, is_call=True, tol=0.5)[0] is True
    # A CALL is NOT satisfied by a supply level
    assert level_confluence(levels, 100.0, is_call=True, tol=0.5)[0] is False


def test_min_reversal_filters_weak_swings():
    # With a high threshold, no swing is "significant" enough -> no levels.
    highs = [10, 11, 12, 11, 10, 11, 12, 11, 10, 11, 12, 11, 10]
    h, l = _mk(highs)
    assert detect_levels(h, l, atr=1.0, left=1, right=1, min_reversal_atr=5.0) == []
    assert len(detect_levels(h, l, atr=1.0, left=1, right=1, min_reversal_atr=0.5)) > 0


def test_no_lookahead_at_window_edge():
    # A peak on the final bar cannot be confirmed (no right bars) -> not a level.
    highs = [10, 11, 12, 13, 14, 15]
    h, l = _mk(highs)
    levels = detect_levels(h, l, atr=0.5, left=2, right=2, min_reversal_atr=0.5)
    assert not any(lv.price == 15.0 for lv in levels)


def test_empty_and_invalid_atr():
    h, l = _mk([1, 2, 3])
    assert detect_levels(h, l, atr=1.0) == []
    h2, l2 = _mk([1, 2, 3, 4, 5, 6, 5, 4, 3, 2, 1])
    assert detect_levels(h2, l2, atr=0.0) == []
