"""Tests for src/engine/timeframe.py — HTF trend without look-ahead."""

import numpy as np
import pandas as pd
import pytest

from src.engine.timeframe import add_htf_columns, htf_trend, resample_ohlcv


def _make_1m_df(n_bars=200, start=500.0, uptrend=True):
    """Synthetic 1-min OHLCV DataFrame."""
    idx = pd.date_range("2024-01-02 09:30", periods=n_bars, freq="1min")
    rng = np.random.default_rng(42)
    trend = np.linspace(0, 10, n_bars) if uptrend else np.linspace(10, 0, n_bars)
    close = start + trend + rng.normal(0, 1, n_bars)
    return pd.DataFrame(
        {"open": close - 0.1, "high": close + 0.5, "low": close - 0.5,
         "close": close, "volume": np.full(n_bars, 1000000)},
        index=idx,
    )


class TestResample:
    def test_resample_5min(self):
        df = _make_1m_df(200)
        r = resample_ohlcv(df, "5min")
        assert len(r) >= 30
        assert all(c in r.columns for c in ["open", "high", "low", "close", "volume"])

    def test_minute_start_does_not_leak_into_closed_bucket(self):
        df = _make_1m_df(10)
        old = resample_ohlcv(df, "5min").loc[pd.Timestamp("2024-01-02 09:35")].copy()
        df.loc["2024-01-02 09:35", ["high", "close"]] = 9999.
        assert resample_ohlcv(df, "5min").loc[pd.Timestamp("2024-01-02 09:35")].equals(old)

    def test_partial_htf_candles_are_not_returned(self):
        df = _make_1m_df(4)
        assert resample_ohlcv(df, "5min").empty


class TestHTFTrend:
    def test_returns_labels(self):
        df = _make_1m_df(300)
        trend = htf_trend(df, "15min")
        assert len(trend) == len(df)
        assert set(trend.unique()).issubset({"up", "down", "flat"})

    def test_no_look_ahead(self):
        """Early bars should be 'flat' — no closed HTF bar yet."""
        df = _make_1m_df(300)
        trend = htf_trend(df, "15min")
        assert (trend.iloc[:10] == "flat").all()

    def test_uptrend_predominantly_up(self):
        df = _make_1m_df(400)
        trend = htf_trend(df, "5min")
        later = trend.iloc[250:]  # 50 complete five-minute bars for SMA warm-up
        up_frac = (later == "up").sum() / len(later)
        assert up_frac > 0.5

    def test_dwntrend_predminantly_down(self):
        df = _make_1m_df(400, uptrend=False)
        trend = htf_trend(df, "5min")
        later = trend.iloc[250:]
        down_frac = (later == "down").sum() / len(later)
        assert down_frac > 0.5

    def test_add_htf_columns(self):
        df = _make_1m_df(300)
        result = add_htf_columns(df)
        assert "htf_5m_trend" in result.columns
        assert "htf_15m_trend" in result.columns
        assert len(result) == len(df)

    def test_15m_warmup_requires_more_than_490_minute_bars(self):
        df = _make_1m_df(1200)
        short = add_htf_columns(df.tail(490))
        full = add_htf_columns(df).tail(490)
        assert not short["htf_15m_ready"].any()
        assert full["htf_15m_ready"].iloc[-1]
        assert full["htf_15m_trend"].iloc[-1] == "up"
