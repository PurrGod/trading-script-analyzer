"""Tests for src/engine/regime.py — including transition detection."""

import numpy as np
import pandas as pd
import pytest

from src.engine.regime import (
    MarketRegime,
    detect_regime,
    efficiency_ratio,
    should_trade,
)


def _df(closes):
    idx = pd.date_range("2024-01-02 09:30", periods=len(closes), freq="1min")
    return pd.DataFrame({"close": closes}, index=idx)


class TestEfficiencyRatio:
    def test_perfect_trend(self):
        """Monotonic series → ER = 1.0."""
        closes = np.linspace(100, 200, 100)
        assert efficiency_ratio(_df(closes)) == pytest.approx(1.0, abs=0.01)

    def test_pure_chop(self):
        """Alternating up/down → ER near 0."""
        closes = np.array([100 + (1 if i % 2 == 0 else -1) for i in range(100)])
        assert efficiency_ratio(_df(closes)) < 0.1

    def test_short_series(self):
        assert efficiency_ratio(_df([100.0])) == 0.0


class TestPrimaryRegimes:
    def test_trending_up(self):
        closes = np.linspace(100, 130, 100)
        assert detect_regime(_df(closes)) == MarketRegime.TRENDING_UP

    def test_trending_down(self):
        closes = np.linspace(130, 100, 100)
        assert detect_regime(_df(closes)) == MarketRegime.TRENDING_DOWN

    def test_choppy(self):
        closes = np.array([100 + (0.5 if i % 2 == 0 else 0) for i in range(100)])
        assert detect_regime(_df(closes)) == MarketRegime.CHOPPY

    def test_short_window_is_choppy(self):
        assert detect_regime(_df(np.linspace(100, 110, 30))) == MarketRegime.CHOPPY


class TestTransition:
    def test_transition_on_uptrend_break(self):
        """Front half trends up hard, back half gives it back → TRANSITIONING."""
        front = np.linspace(100, 120, 50)          # strong uptrend
        back = np.linspace(120, 102, 50)            # full reversal (round trip)
        closes = np.concatenate([front, back])
        assert detect_regime(_df(closes)) == MarketRegime.TRANSITIONING

    def test_transition_on_downtrend_break(self):
        """Front half trends down, back half rallies back → TRANSITIONING."""
        front = np.linspace(120, 100, 50)
        back = np.linspace(100, 118, 50)
        closes = np.concatenate([front, back])
        assert detect_regime(_df(closes)) == MarketRegime.TRANSITIONING

    def test_uptrend_continuation_is_not_transition(self):
        """A clean uptrend throughout → TRENDING_UP, not transitioning."""
        closes = np.linspace(100, 140, 100)
        assert detect_regime(_df(closes)) == MarketRegime.TRENDING_UP

    def test_mild_chop_is_not_transition(self):
        """Low-conviction noise → CHOPPY, not transitioning."""
        rng = np.random.default_rng(0)
        closes = 100 + rng.normal(0, 0.3, 100).cumsum()
        assert detect_regime(_df(closes)) == MarketRegime.CHOPPY


class TestShouldTrade:
    def test_off_allows_all(self):
        for sig in ["CALL_FADE", "PUT_FADE", "CALL_BREAKOUT", "PUT_BREAKOUT"]:
            assert should_trade(sig, MarketRegime.TRANSITIONING, "off")

    def test_transition_blocks_breakouts_in_trend_mode(self):
        assert should_trade("CALL_BREAKOUT", MarketRegime.TRANSITIONING, "trend") is False
        assert should_trade("PUT_BREAKOUT", MarketRegime.TRANSITIONING, "trend") is False

    def test_transition_allows_fades_in_trend_mode(self):
        assert should_trade("CALL_FADE", MarketRegime.TRANSITIONING, "trend") is True
        assert should_trade("PUT_FADE", MarketRegime.TRANSITIONING, "trend") is True

    def test_transition_blocks_breakouts_in_breakout_only(self):
        assert should_trade("CALL_BREAKOUT", MarketRegime.TRANSITIONING, "breakout-only") is False