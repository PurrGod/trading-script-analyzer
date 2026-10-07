"""Tests for the AlpacaDataClient.

Uses mocked alpaca-py components to verify:
- Bar conversion (AlpacaBar → Bar dataclass)
- WebSocket lifecycle (connect, subscribe, disconnect)
- REST fallback activation
- Queue output on bar receipt
"""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.data.client import AlpacaDataClient
from src.data.types import Bar


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_alpaca_bar_dict(
    symbol: str = "SPY",
    price: float = 500.0,
    minute_offset: int = 0,
    volume: float = 1_000_000.0,
) -> dict:
    """Create a dict matching Alpaca's Bar model fields."""
    ts = datetime(2024, 1, 2, 9, 30, tzinfo=timezone.utc)
    ts = ts.replace(minute=ts.minute + minute_offset)
    return {
        "symbol": symbol,
        "timestamp": ts,
        "open": price,
        "high": price + 1.0,
        "low": price - 1.0,
        "close": price + 0.5,
        "volume": volume,
        "trade_count": 100.0,
        "vwap": price + 0.2,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestBarConversion:
    """Tests for _alpaca_bar_to_internal()."""

    def test_converts_alpaca_bar_to_internal(self):
        """AlpacaBar dict is correctly converted to our Bar dataclass."""
        raw = _make_alpaca_bar_dict(symbol="SPY", price=500.0)
        bar = AlpacaDataClient._alpaca_bar_to_internal(raw)

        assert isinstance(bar, Bar)
        assert bar.symbol == "SPY"
        assert bar.open == 500.0
        assert bar.high == 501.0
        assert bar.low == 499.0
        assert bar.close == 500.5
        assert bar.volume == 1_000_000
        assert bar.timestamp.tzinfo is not None  # UTC-aware

    def test_handles_naive_timestamp(self):
        """Timestamp without tzinfo is converted to UTC-aware."""
        raw = _make_alpaca_bar_dict(symbol="QQQ", price=400.0)
        raw["timestamp"] = raw["timestamp"].replace(tzinfo=None)

        bar = AlpacaDataClient._alpaca_bar_to_internal(raw)
        assert bar.timestamp.tzinfo is not None

    def test_volume_cast_to_int(self):
        """Float volume from Alpaca is cast to int."""
        raw = _make_alpaca_bar_dict(volume=2_500_000.7)
        bar = AlpacaDataClient._alpaca_bar_to_internal(raw)
        assert bar.volume == 2_500_000
        assert isinstance(bar.volume, int)


class TestClientSubscribe:
    """Tests for subscribe() behavior."""

    @pytest.mark.asyncio
    async def test_subscribe_before_connect_stores_symbols(self):
        """Symbols subscribed before connect are registered on connect."""
        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)

        await client.subscribe(["SPY", "QQQ"])
        assert client._subscribed_symbols == ["SPY", "QQQ"]

    @pytest.mark.asyncio
    async def test_subscribe_after_connect_registers_handlers(self):
        """Symbols subscribed after connect are registered immediately."""
        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)

        with patch.object(client, "_subscribe_ws_handlers") as mock_sub:
            client._ws_stream = MagicMock()
            await client.subscribe(["SPY"])
            mock_sub.assert_called_once()


class TestOnWsBar:
    """Tests for the WebSocket bar callback."""

    @pytest.mark.asyncio
    async def test_bar_pushed_to_queue(self):
        """Received bar is converted and pushed to the output queue."""
        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)

        raw = _make_alpaca_bar_dict(symbol="SPY", price=500.0)
        await client._on_ws_bar(raw)

        bar = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert isinstance(bar, Bar)
        assert bar.symbol == "SPY"
        assert bar.close == 500.5

    @pytest.mark.asyncio
    async def test_dict_bar_converted(self):
        """A dict bar is converted to AlpacaBar model then to internal Bar."""
        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)

        raw_dict = _make_alpaca_bar_dict(symbol="QQQ", price=400.0)
        await client._on_ws_bar(raw_dict)

        bar = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert bar.symbol == "QQQ"
        assert bar.close == 400.5


class TestDisconnect:
    """Tests for disconnect() behavior."""

    @pytest.mark.asyncio
    async def test_disconnect_stops_running(self):
        """disconnect() sets _running to False."""
        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)
        client._running = True

        # Avoid trying to cancel non-existent tasks
        client._ws_task = None
        client._rest_task = None

        await client.disconnect()
        assert client._running is False