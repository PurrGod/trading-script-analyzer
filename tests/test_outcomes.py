"""Forward-return / MFE / MAE labelling — the roadmap step #1 contract.

These tests pin the labelling arithmetic, because a wrong label silently
poisons every downstream factor validation. Each case states the bar path and
the expected excursion, so a regression shows as a number, not a review.
"""
import numpy as np
import pandas as pd
import pytest

from src.engine.outcomes import (
    DEFAULT_HORIZON,
    compute_outcome,
    is_call,
    resolve_signal,
)


def bars(highs, lows, closes):
    """Forward bars with no timestamp semantics — the collector slices, this
    only needs the three price columns."""
    return pd.DataFrame({
        "high": highs, "low": lows, "close": closes,
    })


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("signal_type,expected", [
    ("CALL_FADE", True), ("CALL_BREAKOUT", True),
    ("PUT_FADE", False), ("PUT_BREAKOUT", False),
])
def test_direction_from_signal_type(signal_type, expected):
    assert is_call(signal_type) is expected


# ---------------------------------------------------------------------------
# Call labelling
# ---------------------------------------------------------------------------


def test_call_mfe_mae_and_direction():
    o = compute_outcome(
        "CALL_BREAKOUT", 100.0,
        highs=np.array([101.0, 103.0, 102.0]),
        lows=np.array([99.5, 100.0, 98.0]),
        closes=np.array([100.5, 102.0, 99.0]),
        atr=1.0,
    )
    assert o.resolved
    assert o.bars_available == 3
    assert o.mfe_atr == 3.0       # high 103 vs entry 100, 1 ATR
    assert o.mae_atr == 2.0       # low 98 vs entry 100
    assert o.bars_to_mfe == 1
    assert o.bars_to_mae == 2
    assert o.exit_price == 99.0
    assert o.return_bps == pytest.approx(-100.0, abs=1e-6)  # -1% = -100 bps


def test_put_mfe_mae_is_mirrored():
    o = compute_outcome(
        "PUT_BREAKOUT", 100.0,
        highs=np.array([100.5, 101.0, 100.0]),
        lows=np.array([99.0, 97.0, 98.0]),
        closes=np.array([99.5, 97.5, 98.5]),
        atr=1.0,
    )
    assert o.mfe_atr == 3.0       # favourable for a put is DOWN: 97
    assert o.mae_atr == 1.0       # adverse is UP: 101
    assert o.bars_to_mfe == 1
    # Direction-corrected: for a PUT, price 100 -> 98.5 is a GAIN of +150 bps.
    assert o.return_bps == pytest.approx(150.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Target / stop
# ---------------------------------------------------------------------------


def test_target_and_stop_touch_detection():
    # Entry 100, ATR 1 -> target 101.5, stop 99.0 for a call.
    o = compute_outcome(
        "CALL_BREAKOUT", 100.0,
        highs=np.array([100.2, 101.6, 101.0]),
        lows=np.array([99.4, 99.6, 98.9]),
        closes=np.array([100.0, 101.0, 99.0]),
        atr=1.0,
    )
    assert o.target_hit and o.bars_to_target == 1
    assert o.stop_hit and o.bars_to_stop == 2


def test_no_touch_when_levels_unreached():
    o = compute_outcome(
        "CALL_BREAKOUT", 100.0,
        highs=np.array([100.5, 100.6]),
        lows=np.array([99.8, 99.9]),
        closes=np.array([100.2, 100.3]),
        atr=1.0,
    )
    assert not o.target_hit and not o.stop_hit
    assert o.bars_to_target is None and o.bars_to_stop is None


# ---------------------------------------------------------------------------
# Unresolved must not read as flat
# ---------------------------------------------------------------------------


def test_no_forward_bars_is_unresolved_not_zero():
    o = compute_outcome(
        "CALL_BREAKOUT", 100.0,
        highs=np.array([]), lows=np.array([]), closes=np.array([]),
    )
    assert o.resolved is False
    assert o.return_bps is None and o.mfe_atr is None and o.mae_atr is None
    assert o.bars_available == 0


def test_atr_fallback_to_points_when_missing():
    o = compute_outcome(
        "CALL_BREAKOUT", 100.0,
        highs=np.array([102.0]), lows=np.array([99.0]), closes=np.array([101.0]),
        atr=None,
    )
    # 2 points of favourable excursion, scale 1.0
    assert o.mfe_atr == 2.0
    assert o.mae_atr == 1.0


def test_nonpositive_entry_is_unresolved():
    o = compute_outcome(
        "CALL_BREAKOUT", 0.0,
        highs=np.array([1.0]), lows=np.array([1.0]), closes=np.array([1.0]),
    )
    assert o.resolved is False


# ---------------------------------------------------------------------------
# resolve_signal slicing
# ---------------------------------------------------------------------------


def test_resolve_signal_slices_forward_only():
    frame = pd.DataFrame({
        "high":  [100, 101, 102, 103, 104],
        "low":   [99, 99, 99, 99, 99],
        "close": [100, 101, 102, 103, 104],
    })
    # entry at index 1 (price 101); forward bars are 102,103,104
    o = resolve_signal("CALL_BREAKOUT", 101.0, frame, 1, horizon=3, atr=1.0)
    assert o.bars_available == 3
    assert o.mfe_price == 104.0   # not 101 from the entry bar
    assert o.mfe_atr == 3.0


def test_resolve_signal_at_last_bar_is_unresolved():
    frame = pd.DataFrame({
        "high": [100, 101], "low": [99, 99], "close": [100, 101],
    })
    o = resolve_signal("CALL_BREAKOUT", 101.0, frame, 1, horizon=30)
    assert o.resolved is False
    assert o.bars_available == 0


def test_resolve_signal_partial_window_resolves():
    frame = pd.DataFrame({
        "high": [100, 101, 102], "low": [99, 99, 99], "close": [100, 101, 102],
    })
    o = resolve_signal("CALL_BREAKOUT", 100.0, frame, 0, horizon=30)
    assert o.resolved
    assert o.bars_available == 2   # only 2 forward bars, still resolved


def test_default_horizon_is_thirty():
    assert DEFAULT_HORIZON == 30
