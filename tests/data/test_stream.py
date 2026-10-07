"""Integration tests for the DataStreamManager.

Verifies the bar flow from client → buffer → output queue using a real
rolling buffer and a mock Alpaca client that simulates bar delivery.
"""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from src.data.buffer import BUFFER_SIZE
from src.data.stream import DataStreamManager
from src.data.types import Bar


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bar(symbol: str = "SPY", price: float = 500.0, minute_offset: int = 0) -> Bar:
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
        volume=1_000_000,
    )


async def _feed_bars(manager: DataStreamManager, bars: list[Bar], delay: float = 0.0):
    """Feed bars into the manager's internal bar queue."""
    for bar in bars:
        await manager._bar_queue.put(bar)
        if delay:
            await asyncio.sleep(delay)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDataStreamManager:
    """Integration tests for DataStreamManager."""

    @pytest.mark.asyncio
    async def test_bars_flow_to_output_when_buffer_ready(self):
        """After BUFFER_SIZE bars for one symbol, a (symbol, DataFrame) is emitted."""
        manager = DataStreamManager(seed_buffer=False)
        manager._client.connect = AsyncMock()
        manager._client.subscribe = AsyncMock()
        manager._client.disconnect = AsyncMock()

        await manager.start()

        # Feed exactly 100 bars
        bars = [_make_bar(symbol="SPY", price=500.0 + i, minute_offset=i) for i in range(BUFFER_SIZE)]
        feed_task = asyncio.create_task(_feed_bars(manager, bars))

        # Read from output queue
        symbol, df = await asyncio.wait_for(manager.output_queue.get(), timeout=5.0)

        assert symbol == "SPY"
        assert isinstance(df, pd.DataFrame)
        assert len(df) == BUFFER_SIZE
        assert df.iloc[-1]["close"] == 500.0 + BUFFER_SIZE - 1 + 0.1

        await manager.stop()
        feed_task.cancel()

    @pytest.mark.asyncio
    async def test_no_output_before_buffer_ready(self):
        """Output queue stays empty until BUFFER_SIZE bars are accumulated."""
        manager = DataStreamManager(seed_buffer=False)
        manager._client.connect = AsyncMock()
        manager._client.subscribe = AsyncMock()
        manager._client.disconnect = AsyncMock()

        await manager.start()

        # Feed only 50 bars (not enough)
        bars = [_make_bar(symbol="SPY", price=500.0 + i) for i in range(50)]
        await _feed_bars(manager, bars)

        # Small delay to let processing happen
        await asyncio.sleep(0.1)

        assert manager.output_queue.empty()

        await manager.stop()

    @pytest.mark.asyncio
    async def test_multiple_symbols_independent(self):
        """SPY and QQQ buffers emit independently when each reaches 100."""
        manager = DataStreamManager(seed_buffer=False)
        manager._client.connect = AsyncMock()
        manager._client.subscribe = AsyncMock()
        manager._client.disconnect = AsyncMock()

        await manager.start()

        # Interleave SPY and QQQ bars
        spy_bars = [_make_bar(symbol="SPY", price=500.0 + i, minute_offset=i) for i in range(BUFFER_SIZE)]
        qqq_bars = [_make_bar(symbol="QQQ", price=400.0 + i, minute_offset=i) for i in range(BUFFER_SIZE)]

        all_bars = []
        for i in range(BUFFER_SIZE):
            all_bars.append(spy_bars[i])
            all_bars.append(qqq_bars[i])

        feed_task = asyncio.create_task(_feed_bars(manager, all_bars))

        # Should get two outputs
        outputs = []
        for _ in range(2):
            out = await asyncio.wait_for(manager.output_queue.get(), timeout=5.0)
            outputs.append(out)

        symbols = {out[0] for out in outputs}
        assert symbols == {"SPY", "QQQ"}

        for symbol, df in outputs:
            assert len(df) == BUFFER_SIZE

        await manager.stop()
        feed_task.cancel()

    @pytest.mark.asyncio
    async def test_stop_cleans_up(self):
        """stop() sets _running to False and calls client.disconnect()."""
        manager = DataStreamManager(seed_buffer=False)
        manager._client.connect = AsyncMock()
        manager._client.subscribe = AsyncMock()
        manager._client.disconnect = AsyncMock()

        await manager.start()
        await manager.stop()

        assert manager._running is False
        manager._client.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_bar_counts_tracked(self):
        """Bar counts are tracked per symbol."""
        manager = DataStreamManager(seed_buffer=False)
        manager._client.connect = AsyncMock()
        manager._client.subscribe = AsyncMock()
        manager._client.disconnect = AsyncMock()

        await manager.start()

        bars = [_make_bar(symbol="SPY") for _ in range(10)]
        bars += [_make_bar(symbol="QQQ") for _ in range(5)]
        await _feed_bars(manager, bars)
        await asyncio.sleep(0.1)

        counts = manager.bar_counts
        assert counts["SPY"] == 10
        assert counts["QQQ"] == 5

        await manager.stop()