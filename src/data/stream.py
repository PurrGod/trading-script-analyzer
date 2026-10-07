"""Data stream manager — orchestrates live data ingestion and buffer management.

Connects the Alpaca client to the rolling buffer, producing ready-to-consume
pandas DataFrames for downstream indicator calculations.

Design:
    ┌──────────────┐     ┌──────────────┐     ┌──────────────────┐
    │ AlpacaClient │ ──▶ │  asyncio.    │ ──▶ │ RollingOHLCV     │
    │  (WS + REST) │     │  Queue[Bar]  │     │ Buffer (100 bar) │
    └──────────────┘     └──────────────┘     └────────┬─────────┘
                                                       │
                                            is_ready()? ▼
                                 ┌──────────────────────────┐
                                 │ asyncio.Queue[           │
                                 │   (symbol, DataFrame) ]  │
                                 └──────────────────────────┘
"""

import asyncio

import pandas as pd

from src.config import settings
from src.data.buffer import BUFFER_SIZE, RollingOHLCVBuffer
from src.data.client import AlpacaDataClient
from src.data.types import Bar
from src.logging_config import get_logger

logger = get_logger(__name__)

# How long to wait for a bar before checking shutdown flag
BAR_TIMEOUT_SECONDS = 5.0


class DataStreamManager:
    """Orchestrates live market data ingestion.

    Responsibilities:
    1. Initialize Alpaca client and per-symbol rolling buffers.
    2. Subscribe to configured symbols.
    3. Consume bars from the client, append to buffer.
    4. When a buffer reaches 100 bars, emit a (symbol, DataFrame) tuple.
    5. Graceful startup and shutdown.
    """

    def __init__(self, seed_buffer: bool = True):
        # Internal plumbing
        self._bar_queue: asyncio.Queue = asyncio.Queue()
        self._output_queue: asyncio.Queue = asyncio.Queue()
        self._seed_buffer_enabled = seed_buffer

        # Components
        self._client = AlpacaDataClient(output_queue=self._bar_queue)
        self._buffer = RollingOHLCVBuffer()

        # State
        self._running = False
        self._tasks: list[asyncio.Task] = []

        # Stats
        self._bar_count: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the data pipeline.

        1. Connect to Alpaca WebSocket.
        2. Subscribe to symbols from config.
        3. Launch the bar processing loop in the background.
        """
        if self._running:
            logger.warning("stream_already_running")
            return

        self._running = True
        logger.info("data_stream_starting", symbols=settings.symbols)

        await self._client.connect()
        await self._client.subscribe(list(settings.symbols))

        # Seed the rolling buffer with recent historical bars so the
        # indicator engine can fire signals IMMEDIATELY instead of waiting
        # ~100 minutes for the buffer to fill from live bars alone.
        if self._seed_buffer_enabled:
            await self._seed_buffer()

        # Launch bar processing as a background task
        task = asyncio.create_task(self._process_bars(), name="process_bars")
        self._tasks.append(task)

        logger.info("data_stream_started", symbols=settings.symbols)

    async def _seed_buffer(self) -> None:
        """Pre-fill the rolling buffer with the most recent 1-min bars.

        Fetches ~100 recent bars per symbol via yfinance and appends them
        to the buffer so `is_ready()` is True from the first live bar.
        Failures are non-fatal (falls back to live warm-up).
        """
        import yfinance as yf

        for symbol in settings.symbols:
            try:
                df = await asyncio.to_thread(
                    lambda s=symbol: yf.download(
                        s, period="2d", interval="1m",
                        auto_adjust=True, progress=False,
                    )
                )
                if df.empty:
                    logger.warning("buffer_seed_empty", symbol=symbol)
                    continue

                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(0)
                df = df.rename(columns={
                    "Open": "open", "High": "high", "Low": "low",
                    "Close": "close", "Volume": "volume",
                }).tail(BUFFER_SIZE)

                for ts, row in df.iterrows():
                    self._buffer.append(Bar(
                        symbol=symbol,
                        timestamp=ts.to_pydatetime(),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=int(row["volume"]),
                    ))

                logger.info(
                    "buffer_seeded",
                    symbol=symbol,
                    bars=len(df),
                    ready=self._buffer.is_ready(symbol),
                )
            except Exception:
                logger.warning("buffer_seed_failed", symbol=symbol, exc_info=True)

    async def stop(self) -> None:
        """Gracefully shut down the data stream.

        Stops the bar processing loop and disconnects the Alpaca client.
        Safe to call multiple times.
        """
        if not self._running:
            return

        self._running = False
        logger.info("data_stream_stopping")

        # Cancel background tasks
        for task in self._tasks:
            if not task.done():
                task.cancel()

        # Wait for tasks to finish
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

        # Disconnect client
        await self._client.disconnect()

        # Drain and log remaining bars
        logger.info(
            "data_stream_stopped",
            total_bars={k: v for k, v in self._bar_count.items()},
        )

    # ------------------------------------------------------------------
    # Bar processing loop
    # ------------------------------------------------------------------

    async def _process_bars(self) -> None:
        """Main loop: read bars from client queue → buffer → emit ready DataFrames.

        Runs as a background asyncio task. Reads Bar objects from the
        client's output queue, appends them to the per-symbol rolling buffer,
        and when a buffer reaches 100 bars, emits a (symbol, DataFrame)
        tuple on the output queue for downstream consumers.
        """
        while self._running:
            try:
                bar: Bar = await asyncio.wait_for(
                    self._bar_queue.get(), timeout=BAR_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                # No bar received within timeout — just loop and check _running
                continue
            except asyncio.CancelledError:
                break

            # Update stats
            self._bar_count[bar.symbol] = self._bar_count.get(bar.symbol, 0) + 1

            # Append to rolling buffer (O(1) operation)
            self._buffer.append(bar)

            # Emit DataFrame when buffer has enough bars
            if self._buffer.is_ready(bar.symbol):
                df = self._buffer.to_dataframe(bar.symbol)
                if df is not None:
                    await self._output_queue.put((bar.symbol, df))
                    n = self._bar_count.get(bar.symbol, 0)
                    # Log a heartbeat every 25 live bars so the user sees life
                    if n % 25 == 0:
                        logger.info("live_bar_processed", symbol=bar.symbol, live_bars=n)
            else:
                # Still warming up — surface progress so it doesn't look frozen
                n = self._bar_count.get(bar.symbol, 0)
                if n % 25 == 0:
                    logger.info(
                        "buffer_warming_up",
                        symbol=bar.symbol,
                        bars=n,
                        needed=BUFFER_SIZE,
                    )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def output_queue(self) -> asyncio.Queue:
        """Queue emitting (symbol, DataFrame) tuples when buffers are ready.

        Downstream consumers (indicator engine) should read from this queue.
        Each tuple is (symbol: str, df: pd.DataFrame) where df contains
        the last 100 bars for that symbol.
        """
        return self._output_queue

    @property
    def bar_counts(self) -> dict[str, int]:
        """Return cumulative bar counts per symbol since start."""
        return dict(self._bar_count)