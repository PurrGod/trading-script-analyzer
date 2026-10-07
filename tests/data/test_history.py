"""Tests for src/data/history.py — chunked fetching and caching."""

from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from src.data.history import (
    INTERVAL_LIMITS,
    _standardize_df,
    available_intervals,
    fetch_cached,
    fetch_extended,
    interval_limits,
)


# ======================================================================
# Helpers
# ======================================================================


def _make_yf_df(n=10):
    """Simulate a yfinance download response."""
    ts = pd.date_range("2024-01-02 09:30", periods=n, freq="1min", tz="US/Eastern")
    return pd.DataFrame(
        {"Open": [100.0 + i for i in range(n)],
         "High": [100.5 + i for i in range(n)],
         "Low": [99.5 + i for i in range(n)],
         "Close": [100.2 + i for i in range(n)],
         "Volume": [1000000] * n},
        index=ts,
    )


# ======================================================================
# Tests
# ======================================================================


class TestStandardizeDF:
    """Tests for _standardize_df()."""

    def test_lowercase_columns(self):
        df = _make_yf_df()
        result = _standardize_df(df)
        assert list(result.columns) == ["open", "high", "low", "close", "volume"]

    def test_multiindex_columns(self):
        df = _make_yf_df()
        arrays = [("Open", "SPY"), ("High", "SPY"), ("Low", "SPY"), ("Close", "SPY"), ("Volume", "SPY")]
        df.columns = pd.MultiIndex.from_tuples(arrays)
        result = _standardize_df(df)
        assert list(result.columns) == ["open", "high", "low", "close", "volume"]

    def test_empty_df(self):
        result = _standardize_df(pd.DataFrame())
        assert result.empty

    def test_timezone_handling(self):
        df = _make_yf_df()
        result = _standardize_df(df)
        # Should be timezone-naive after processing
        assert result.index.tz is None
        # Should contain market hours
        assert result.index[0].hour < 16


class TestIntervalLimits:
    """Tests for interval_limits()."""

    def test_known_intervals(self):
        assert interval_limits("1m")["max_days"] == 30
        assert interval_limits("5m")["max_days"] == 60
        assert interval_limits("1h")["max_days"] == 730
        assert interval_limits("1d")["max_days"] == 9999

    def test_unknown_interval_defaults(self):
        limits = interval_limits("7m")
        assert limits["max_days"] == 9999

    def test_available_intervals(self):
        intervals = available_intervals()
        assert "1m" in intervals
        assert "1h" in intervals
        assert "1d" in intervals


class TestFetchExtended:
    """Tests for fetch_extended()."""

    @pytest.mark.asyncio
    async def test_returns_empty_on_failure(self):
        """When all intervals fail, returns empty DataFrame."""
        with patch("src.data.history.yf.download", side_effect=Exception("fail")):
            result = await fetch_extended("SPY", "2024-01-01", "2024-01-02", "1m")
            assert result.empty

    @pytest.mark.asyncio
    async def test_returns_data_on_success(self):
        """When download succeeds, returns standardized DataFrame."""
        mock_df = _make_yf_df()
        with patch("src.data.history.yf.download", return_value=mock_df):
            result = await fetch_extended("SPY", "2024-01-01", "2024-01-02", "1m")
            assert not result.empty
            assert "open" in result.columns

    @pytest.mark.asyncio
    async def test_falls_back_to_longer_interval(self):
        """When 1m returns empty (within limit), 5m is tried next."""
        call_log = []

        def mock_download(symbol, **kwargs):
            call_log.append(kwargs.get("interval"))
            if kwargs.get("interval") == "1m":
                return pd.DataFrame()  # empty, triggers fallback
            return _make_yf_df()

        with patch("src.data.history.yf.download", side_effect=mock_download):
            result = await fetch_extended("SPY", "2024-01-01", "2024-01-08", "1m")
            assert not result.empty
            assert "1m" in call_log
            assert "5m" in call_log  # fell back


class TestFetchCached:
    """Tests for fetch_cached()."""

    @pytest.mark.asyncio
    async def test_cache_hit_avoids_network(self, tmp_path):
        """Second call uses cache, no network call."""
        cache_dir = str(tmp_path / ".cache_test")

        mock_df = _make_yf_df()
        df = _standardize_df(mock_df)

        with patch("src.data.history.fetch_extended", AsyncMock(return_value=df)) as mock_fetch:
            # First call — should download
            result1 = await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1m", cache_dir)
            assert not result1.empty
            assert mock_fetch.call_count == 1

            # Second call — should use cache
            result2 = await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1m", cache_dir)
            assert not result2.empty
            assert mock_fetch.call_count == 1  # still 1

    @pytest.mark.asyncio
    async def test_force_refresh_bypasses_cache(self, tmp_path):
        """force_refresh=True always re-downloads."""
        cache_dir = str(tmp_path / ".cache_test2")
        mock_df = _make_yf_df()
        df = _standardize_df(mock_df)

        with patch("src.data.history.fetch_extended", AsyncMock(return_value=df)) as mock_fetch:
            await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1m", cache_dir)
            await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1m", cache_dir, force_refresh=True)
            assert mock_fetch.call_count == 2

    @pytest.mark.asyncio
    async def test_different_params_different_cache(self, tmp_path):
        """Different intervals get different cache files."""
        cache_dir = str(tmp_path / ".cache_test3")
        mock_df = _make_yf_df()
        df = _standardize_df(mock_df)

        with patch("src.data.history.fetch_extended", AsyncMock(return_value=df)) as mock_fetch:
            await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1m", cache_dir)
            await fetch_cached("SPY", "2024-01-01", "2024-01-02", "1h", cache_dir)
            assert mock_fetch.call_count == 2  # different cache keys