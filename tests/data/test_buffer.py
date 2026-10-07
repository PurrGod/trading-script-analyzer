"""Tests for the RollingOHLCVBuffer.

Validates the fixed-size rolling window that maintains the last 100 bars
per symbol in memory.
"""

from datetime import datetime, timezone

import pandas as pd
import pytest

from src.data.buffer import BUFFER_SIZE, RollingOHLCVBuffer
from src.data.types import Bar


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bar(
    symbol: str = "SPY",
    price: float = 500.0,
    minute_offset: int = 0,
    volume: int = 1_000_000,
) -> Bar:
    """Create a single Bar for testing."""
    ts = datetime(2024, 1, 2, 9, 30, tzinfo=timezone.utc) + pd.Timedelta(
        minutes=minute_offset
    )
    return Bar(
        symbol=symbol,
        timestamp=ts,
        open=price,
        high=price + 0.5,
        low=price - 0.5,
        close=price + 0.1,
        volume=volume,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestRollingOHLCVBuffer:
    """Unit tests for the rolling buffer."""

    def test_append_and_is_ready(self):
        """Buffer reports ready only after BUFFER_SIZE bars are appended."""
        buf = RollingOHLCVBuffer()

        for i in range(BUFFER_SIZE - 1):
            buf.append(_make_bar(price=500.0 + i))
        assert buf.is_ready("SPY") is False

        buf.append(_make_bar(price=600.0))
        assert buf.is_ready("SPY") is True

    def test_buffer_capped_at_maxlen(self):
        """Buffer never exceeds BUFFER_SIZE bars per symbol."""
        buf = RollingOHLCVBuffer()

        for i in range(150):
            buf.append(_make_bar(price=500.0 + i))

        df = buf.to_dataframe("SPY")
        assert df is not None
        assert len(df) == BUFFER_SIZE
        assert df.iloc[-1]["close"] == 500.0 + 149 + 0.1
        assert df.iloc[0]["close"] == 500.0 + 50 + 0.1

    def test_to_dataframe_structure(self):
        """DataFrame has correct columns and index."""
        buf = RollingOHLCVBuffer()
        for i in range(BUFFER_SIZE):
            buf.append(_make_bar(price=500.0 + i, minute_offset=i))

        df = buf.to_dataframe("SPY")
        assert df is not None
        assert list(df.columns) == ["open", "high", "low", "close", "volume"]
        assert isinstance(df.index, pd.DatetimeIndex)
        assert len(df) == BUFFER_SIZE

    def test_to_dataframe_none_for_unknown_symbol(self):
        """to_dataframe() returns None for a symbol with no bars."""
        buf = RollingOHLCVBuffer()
        assert buf.to_dataframe("UNKNOWN") is None

    def test_get_latest(self):
        """get_latest() returns the most recently appended bar."""
        buf = RollingOHLCVBuffer()
        bar1 = _make_bar(price=500.0)
        bar2 = _make_bar(price=501.0)
        buf.append(bar1)
        buf.append(bar2)

        latest = buf.get_latest("SPY")
        assert latest is not None
        assert latest.close == bar2.close

    def test_get_latest_none_for_unknown(self):
        """get_latest() returns None for unknown symbol."""
        buf = RollingOHLCVBuffer()
        assert buf.get_latest("QQQ") is None

    def test_multiple_symbols(self):
        """Buffer tracks multiple symbols independently."""
        buf = RollingOHLCVBuffer()

        for i in range(50):
            buf.append(_make_bar(symbol="SPY", price=500.0 + i))
        for i in range(100):
            buf.append(_make_bar(symbol="QQQ", price=400.0 + i))

        assert buf.is_ready("SPY") is False
        assert buf.is_ready("QQQ") is True
        assert buf.symbol_count() == 2

    def test_clear_specific_symbol(self):
        """clear(symbol) removes only that symbol."""
        buf = RollingOHLCVBuffer()
        for _ in range(10):
            buf.append(_make_bar(symbol="SPY"))
        for _ in range(10):
            buf.append(_make_bar(symbol="QQQ"))

        buf.clear("SPY")
        assert buf.to_dataframe("SPY") is None
        assert buf.to_dataframe("QQQ") is not None
        assert buf.symbol_count() == 1

    def test_clear_all(self):
        """clear() without argument removes all symbols."""
        buf = RollingOHLCVBuffer()
        for _ in range(10):
            buf.append(_make_bar(symbol="SPY"))
        for _ in range(10):
            buf.append(_make_bar(symbol="QQQ"))

        buf.clear()
        assert buf.to_dataframe("SPY") is None
        assert buf.to_dataframe("QQQ") is None
        assert buf.symbol_count() == 0

    def test_symbol_count(self):
        """symbol_count() returns correct number of tracked symbols."""
        buf = RollingOHLCVBuffer()
        assert buf.symbol_count() == 0
        buf.append(_make_bar(symbol="SPY"))
        assert buf.symbol_count() == 1
        buf.append(_make_bar(symbol="QQQ"))
        assert buf.symbol_count() == 2

    def test_bar_properties(self):
        """Bar dataclass properties work correctly."""
        green = Bar(
            symbol="SPY",
            timestamp=datetime.now(timezone.utc),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=1000,
        )
        red = Bar(
            symbol="SPY",
            timestamp=datetime.now(timezone.utc),
            open=100.5,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1000,
        )
        assert green.is_green is True
        assert green.is_red is False
        assert red.is_green is False
        assert red.is_red is True
        assert green.range == 2.0