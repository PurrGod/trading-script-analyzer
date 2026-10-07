"""Tests for momentum-state detector (src/engine/momentum.py)."""

import numpy as np

from src.engine.momentum import momentum_state


def test_building_up():
    """Higher highs/higher lows, above EMA, close near highs → building_up."""
    c = np.linspace(770, 775, 40)
    o = c - 0.20
    h = c + 0.10
    l = c - 0.30         # close near high = bullish conviction
    state, _ = momentum_state(o, h, l, c, atr=1.0, ema9=c[-1] - 0.5)
    assert state == "building_up"


def test_building_down():
    c = np.linspace(780, 770, 40)
    o = c + 0.20
    h = c + 0.30
    l = c - 0.10         # close near low = bearish conviction
    state, det = momentum_state(o, h, l, c, atr=1.0, ema9=c[-1] + 0.5)
    assert det["above_ema"] == False
    assert det["hhll"] == "down"
    assert state in ("building_down", "reversal_down_weak")


def test_balanced_is_consolidation():
    c = np.array([770.0, 770.05, 769.95, 770.0] * 10)[:40]
    state, det = momentum_state(c, c + 0.1, c - 0.1, c, atr=0.3, ema9=770.0)
    assert state in ("consolidation", "consolidation_squeeze")
    assert abs(det["conviction"]) < 0.4


def test_too_few_bars():
    state, _ = momentum_state(np.arange(10.0), np.arange(10.0)+0.1,
                              np.arange(10.0)-0.1, np.arange(10.0), atr=0.5)
    assert state == "consolidation"


def test_squeeze_detected():
    # tight 15-bar range + low ATR → squeeze
    c = np.array([770.0 + 0.02 * (i % 3) for i in range(40)])  # tiny oscillation
    state, det = momentum_state(c, c + 0.05, c - 0.05, c, atr=0.8, ema9=770.0)
    assert state == "consolidation_squeeze" or det.get("squeeze") is True