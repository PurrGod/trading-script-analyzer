"""Alpaca WebSocket + REST client for live 1-minute OHLCV streaming.

Handles connection lifecycle, auto-reconnect with exponential backoff,
and REST fallback polling when the WebSocket is unavailable.

Converts Alpaca's native Bar model into our internal Bar dataclass
before placing it on the output queue.
"""

import asyncio
from datetime import datetime, timezone
from typing import List

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.live import StockDataStream
from alpaca.data.models import Bar as AlpacaBar
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from src.config import settings
from src.data.types import Bar
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Reconnection constants
# ---------------------------------------------------------------------------

INITIAL_BACKOFF = 1.0
"""Seconds to wait before the first reconnection attempt."""

MAX_BACKOFF = 30.0
"""Maximum seconds between reconnection attempts."""

BACKOFF_MULTIPLIER = 2.0
"""Factor by which backoff increases after each failed attempt."""

REST_POLL_INTERVAL = 60.0
"""Seconds between REST polling requests when WebSocket is down."""

REST_FALLBACK_THRESHOLD = 10.0
"""Seconds of WebSocket downtime before activating REST fallback."""


class AlpacaDataClient:
    """Async client for Alpaca Market Data API.

    Streams 1-minute bars via WebSocket with automatic reconnection.
    Falls back to REST polling if the WebSocket stays disconnected.

    Usage::

        queue = asyncio.Queue()
        client = AlpacaDataClient(queue)
        await client.connect()
        await client.subscribe(["SPY", "QQQ"])
        # Bars appear on queue as Bar dataclass instances
        ...
        await client.disconnect()
    """

    def __init__(self, output_queue: asyncio.Queue):
        """
        Args:
            output_queue: asyncio.Queue where received Bar objects are placed.
        """
        self._output_queue = output_queue
        self._subscribed_symbols: List[str] = []
        self._running = False

        # Connection state
        self._ws_connected = False
        self._last_ws_event: float = 0.0
        self._disconnect_since: float | None = None

        # Lazy-initialized alpaca clients
        self._ws_stream: StockDataStream | None = None
        self._rest_client: StockHistoricalDataClient | None = None

        # Background tasks
        self._ws_task: asyncio.Task | None = None
        self._rest_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Open WebSocket connection and begin listening for bars.

        Implements exponential backoff on disconnect:
        1s → 2s → 4s → 8s → max 30s.

        Also starts a health-monitoring task that activates REST polling
        if the WebSocket is disconnected for more than 10 seconds.
        """
        if self._running:
            logger.warning("client_already_connected")
            return

        self._running = True
        logger.info("alpaca_client_connecting")

        # Initialize alpaca clients
        self._ws_stream = StockDataStream(
            api_key=settings.alpaca_api_key,
            secret_key=settings.alpaca_secret_key,
        )
        self._rest_client = StockHistoricalDataClient(
            api_key=settings.alpaca_api_key,
            secret_key=settings.alpaca_secret_key,
        )

        # Re-subscribe if symbols were set before connect
        if self._subscribed_symbols:
            self._subscribe_ws_handlers()

        # Launch background tasks
        self._ws_task = asyncio.create_task(self._ws_connect_loop(), name="ws_loop")
        self._rest_task = asyncio.create_task(self._rest_fallback_loop(), name="rest_loop")

        logger.info("alpaca_client_connected")

    async def subscribe(self, symbols: List[str]) -> None:
        """Subscribe to 1-minute bar updates for the given symbols.

        Can be called before or after connect(). If the client is already
        connected, handlers are registered immediately.

        Args:
            symbols: List of ticker symbols (e.g., ['SPY', 'QQQ']).
        """
        self._subscribed_symbols = list(symbols)
        logger.info("alpaca_client_subscribing", symbols=symbols)

        if self._ws_stream is not None:
            self._subscribe_ws_handlers()

    async def disconnect(self) -> None:
        """Gracefully close the WebSocket connection and stop all tasks."""
        self._running = False
        logger.info("alpaca_client_disconnecting")

        # Cancel background tasks
        for task in (self._ws_task, self._rest_task):
            if task and not task.done():
                task.cancel()

        # Stop WebSocket stream
        if self._ws_stream is not None:
            try:
                await asyncio.to_thread(self._ws_stream.stop)
            except Exception:
                logger.warning("ws_stop_error", exc_info=True)

        logger.info("alpaca_client_disconnected")

    # ------------------------------------------------------------------
    # WebSocket connection loop with exponential backoff
    # ------------------------------------------------------------------

    async def _ws_connect_loop(self) -> None:
        """Maintain WebSocket connection with exponential backoff reconnection."""
        backoff = INITIAL_BACKOFF

        while self._running:
            try:
                logger.info("ws_connecting", backoff=backoff)
                self._ws_connected = True
                self._disconnect_since = None
                self._last_ws_event = asyncio.get_event_loop().time()

                # run() blocks until the stream stops (disconnect or error)
                await asyncio.to_thread(self._ws_stream.run)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("ws_unexpected_error")

            # --- Reconnection logic ---
            self._ws_connected = False
            self._disconnect_since = asyncio.get_event_loop().time()

            if not self._running:
                break

            logger.warning("ws_disconnected_reconnecting", backoff=backoff)
            await asyncio.sleep(backoff)

            # Exponential backoff with cap
            backoff = min(backoff * BACKOFF_MULTIPLIER, MAX_BACKOFF)

        self._ws_connected = False

    # ------------------------------------------------------------------
    # REST polling fallback
    # ------------------------------------------------------------------

    async def _rest_fallback_loop(self) -> None:
        """Monitor WebSocket health and poll REST API when WS is down.

        Activates when the WebSocket has been disconnected for more than
        REST_FALLBACK_THRESHOLD seconds. Polls every REST_POLL_INTERVAL
        seconds for each subscribed symbol.
        """
        while self._running:
            await asyncio.sleep(REST_POLL_INTERVAL)

            if not self._running:
                break

            # Only activate if WS has been down long enough
            if self._ws_connected:
                continue

            now = asyncio.get_event_loop().time()
            if self._disconnect_since is None:
                continue

            downtime = now - self._disconnect_since
            if downtime < REST_FALLBACK_THRESHOLD:
                continue

            logger.info("rest_poll_activated", downtime=downtime)
            await self._poll_rest_bars()

    async def _poll_rest_bars(self) -> None:
        """Fetch latest 1-minute bars via REST for each subscribed symbol."""
        if self._rest_client is None or not self._subscribed_symbols:
            return

        for symbol in self._subscribed_symbols:
            try:
                request = StockBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=TimeFrame.Minute,
                    limit=1,  # Just the latest bar
                )
                bar_set = await asyncio.to_thread(
                    self._rest_client.get_stock_bars, request
                )

                # bar_set is a dict[str, list[Bar]] keyed by symbol
                bars = bar_set.get(symbol, [])
                for alpaca_bar in bars:
                    bar = self._alpaca_bar_to_internal(alpaca_bar)
                    await self._output_queue.put(bar)

            except Exception:
                logger.warning("rest_poll_error", symbol=symbol, exc_info=True)
                await asyncio.sleep(1)  # brief pause between symbols on error

    # ------------------------------------------------------------------
    # WebSocket handlers
    # ------------------------------------------------------------------

    def _subscribe_ws_handlers(self) -> None:
        """Register bar handler callbacks for all subscribed symbols."""
        if self._ws_stream is None:
            return

        # Build a tuple of symbols for the *symbols parameter
        self._ws_stream.subscribe_bars(
            self._on_ws_bar,
            *self._subscribed_symbols,
        )
        logger.debug("ws_handlers_registered", symbols=self._subscribed_symbols)

    async def _on_ws_bar(self, alpaca_bar: AlpacaBar | dict) -> None:
        """Callback invoked by alpaca-py when a new bar arrives via WebSocket.

        Converts the Alpaca Bar model into our internal Bar dataclass
        and pushes it onto the output queue.

        Args:
            alpaca_bar: Raw bar from Alpaca (model or dict).
        """
        bar = self._alpaca_bar_to_internal(alpaca_bar)
        await self._output_queue.put(bar)
        self._last_ws_event = asyncio.get_event_loop().time()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _alpaca_bar_to_internal(alpaca_bar: AlpacaBar | dict) -> Bar:
        """Convert an Alpaca Bar (model or dict) to our internal Bar dataclass.

        Alpaca's Bar model has a custom __init__ that only accepts
        (symbol, raw_data), so dict inputs are handled directly without
        trying to construct the AlpacaBar model first.

        Args:
            alpaca_bar: Bar from alpaca-py — either a Pydantic model instance
                        or a raw dict from the WebSocket.

        Returns:
            Our internal Bar dataclass.
        """
        if isinstance(alpaca_bar, dict):
            ts = alpaca_bar["timestamp"]
            if isinstance(ts, str):
                from datetime import datetime as dt

                ts = dt.fromisoformat(ts.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)

            return Bar(
                symbol=alpaca_bar["symbol"],
                timestamp=ts,
                open=alpaca_bar["open"],
                high=alpaca_bar["high"],
                low=alpaca_bar["low"],
                close=alpaca_bar["close"],
                volume=int(alpaca_bar["volume"]),
            )

        # AlpacaBar model instance
        ts = alpaca_bar.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)

        return Bar(
            symbol=alpaca_bar.symbol,
            timestamp=ts,
            open=alpaca_bar.open,
            high=alpaca_bar.high,
            low=alpaca_bar.low,
            close=alpaca_bar.close,
            volume=int(alpaca_bar.volume),
        )