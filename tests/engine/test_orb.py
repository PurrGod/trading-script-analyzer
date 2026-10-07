"""Tests for Opening Range Breakout logic."""

import numpy as np
import pandas as pd

from src.engine.orb import CALL, PUT, detect_breakout, opening_range, trade_status


def _df(prices, start="2026-10-06 09:30"):
    idx = pd.date_range(start, periods=len(prices), freq="1min")
    p = np.array(prices, dtype=float)
    return pd.DataFrame({"open": p, "high": p + 0.1, "low": p - 0.1,
                         "close": p, "volume": 1000.0}, index=idx)


def test_opening_range_basic():
    # 15 flat-ish bars then whatever
    prices = [100, 100.2, 100.5, 101.0, 100.8, 100.3, 99.8, 100.0, 100.4, 100.6,
              100.2, 100.1, 100.3, 100.5, 100.7]
    df = _df(prices)
    rng = opening_range(df, or_minutes=15)
    assert rng is not None
    assert rng.high == max(prices) + 0.1
    assert rng.low == min(prices) - 0.1
    assert rng.width > 0


def test_breakout_up():
    prices = [100 + 0.05 * i for i in range(15)]  # range 100..100.7
    prices += [100.5, 100.4, 101.5, 101.6]        # bar 17 closes above range high
    df = _df(prices)
    rng = opening_range(df, 15)
    tr = detect_breakout(df, rng, 15)
    assert tr is not None and tr.direction == CALL
    assert tr.entry == 101.5
    assert tr.stop == rng.low
    assert tr.target > tr.entry


def test_breakout_down():
    prices = [100 + 0.05 * i for i in range(15)]
    prices += [100.3, 100.2, 99.0, 98.9]
    df = _df(prices)
    rng = opening_range(df, 15)
    tr = detect_breakout(df, rng, 15)
    assert tr is not None and tr.direction == PUT
    assert tr.entry == 99.0
    assert tr.stop == rng.high


def test_no_breakout():
    prices = [100 + 0.01 * i for i in range(15)] + [100.2, 100.15, 100.1]
    df = _df(prices)
    rng = opening_range(df, 15)
    assert detect_breakout(df, rng, 15) is None


def test_trade_status_target_hit():
    prices = [100 + 0.05 * i for i in range(15)] + [100.5, 101.5, 110.0]
    df = _df(prices)
    rng = opening_range(df, 15)
    tr = detect_breakout(df, rng, 15)
    # a later huge bar blows through the target
    later = _df(prices + [120.0], start="2026-10-06 09:30")
    assert trade_status(later, tr) == "TARGET"


def test_trade_status_stopped():
    prices = [100 + 0.05 * i for i in range(15)] + [100.5, 101.5, 101.5]
    df = _df(prices)
    rng = opening_range(df, 15)
    tr = detect_breakout(df, rng, 15)
    dropped = _df(prices + [90.0], start="2026-10-06 09:30")
    assert trade_status(dropped, tr) == "STOPPED"
