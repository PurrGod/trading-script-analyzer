"""Integration tests for the SignalDetector.

Validates that the detector runs without crashing, returns proper
Signal objects, handles edge cases, and correctly filters signals
based on indicator conditions.
"""

import numpy as np
import pandas as pd
import pytest

from src.engine.signal_detector import SignalDetector
from src.engine.types import SignalType


def _make_ohlcv_df(open_, high, low, close, volume, n_bars=100):
    """Create an OHLCV DataFrame with a DatetimeIndex."""
    if isinstance(volume, int):
        volume = [volume] * n_bars
    ts = pd.date_range(start="2024-01-02 09:30", periods=n_bars, freq="1min", tz="UTC")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=ts,
    )


class TestSignalDetectorSmoke:
    """Smoke tests: verify the detector runs without crashing."""

    def test_random_data_no_crash(self):
        """Random OHLCV data -> evaluate returns a list, no exceptions."""
        detector = SignalDetector()
        rng = np.random.default_rng(42)
        close = 100 + np.cumsum(rng.normal(0, 2, 100))
        open_ = (close - rng.uniform(0, 1, 100)).tolist()
        high = (close + rng.uniform(0, 1, 100)).tolist()
        low = (close - rng.uniform(0, 1, 100)).tolist()
        volume = rng.integers(500_000, 3_000_000, 100).tolist()

        df = _make_ohlcv_df(open_=open_, high=high, low=low, close=close.tolist(), volume=volume)
        signals = detector.evaluate(df, "SPY")
        assert isinstance(signals, list)

    def test_insufficient_bars(self):
        """Fewer than 100 bars -> returns empty list."""
        detector = SignalDetector()
        rng = np.random.default_rng(42)
        close = 100 + np.cumsum(rng.normal(0, 2, 50))
        open_ = (close - rng.uniform(0, 1, 50)).tolist()
        high = (close + rng.uniform(0, 1, 50)).tolist()
        low = (close - rng.uniform(0, 1, 50)).tolist()
        volume = rng.integers(500_000, 3_000_000, 50).tolist()

        df = _make_ohlcv_df(open_=open_, high=high, low=low, close=close.tolist(), volume=volume, n_bars=50)
        signals = detector.evaluate(df, "SPY")
        assert signals == []

    def test_returns_signal_objects_with_proper_fields(self):
        """If a signal fires, it has the correct fields."""
        detector = SignalDetector()
        rng = np.random.default_rng(42)
        close = np.linspace(100, 500, 100) + rng.normal(0, 10, 100)
        open_ = (close - rng.uniform(0, 1, 100)).tolist()
        high = (close + rng.uniform(0, 1, 100)).tolist()
        low = (close - rng.uniform(0, 1, 100)).tolist()
        volume = [5_000_000] * 100

        df = _make_ohlcv_df(open_=open_, high=high, low=low, close=close.tolist(), volume=volume)
        signals = detector.evaluate(df, "SPY")

        for signal in signals:
            assert signal.symbol == "SPY"
            assert signal.signal_type in SignalType
            assert signal.entry_price > 0
            assert signal.indicator_snapshot

    def test_no_signal_on_flat_data(self):
        """Perfectly flat data (no movement) should not fire any signals."""
        detector = SignalDetector()
        price = 100.0
        open_ = [price] * 100
        high = [price + 0.1] * 100
        low = [price - 0.1] * 100
        close = [price] * 100
        volume = [1_000_000] * 100

        df = _make_ohlcv_df(open_=open_, high=high, low=low, close=close, volume=volume)
        signals = detector.evaluate(df, "SPY")
        assert len(signals) == 0