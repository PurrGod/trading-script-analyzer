"""Trade tracker — background task that resolves PENDING signals to WIN/LOSS.

Monitors active trades against the live price feed and automatically
closes them when they hit the ATR-based target, stop loss, or timeout.

Design:
  - on_bar() is called by the pipeline every time a new bar arrives.
  - The tracker maintains latest OHLC prices and ATR per symbol.
  - Every POLL_INTERVAL seconds, pending trades are checked against
    the current price levels.
  - Bar counts are tracked per signal for TIMEOUT detection.
"""

import asyncio
from datetime import datetime, timezone
from typing import Dict

from src.db.database import get_async_session_factory
from src.db.models import ExitReason, SignalStatus, TradeOutcome
from src.db.repository import SignalRepository, TradeOutcomeRepository
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Risk parameters (from ScalpMasterV3 spec)
# ---------------------------------------------------------------------------

TARGET_MULT = 1.5
"""Profit target: entry + (1.5 * ATR) for calls, entry - (1.5 * ATR) for puts."""

STOP_MULT = 1.0
"""Stop loss: entry - (1.0 * ATR) for calls, entry + (1.0 * ATR) for puts."""

TIMEOUT_BARS = 20
"""Maximum number of bars before expiring an unresolved signal."""

POLL_INTERVAL_SECONDS = 5
"""How often to poll the DB for pending trades."""


# ---------------------------------------------------------------------------
# Helper types
# ---------------------------------------------------------------------------


class _BarSnapshot:
    """Lightweight snapshot of the latest bar for a symbol."""

    __slots__ = ("close", "high", "low")

    def __init__(self, close: float, high: float, low: float):
        self.close = close
        self.high = high
        self.low = low


# ---------------------------------------------------------------------------
# TradeTracker
# ---------------------------------------------------------------------------


class TradeTracker:
    """Background async task that resolves PENDING signals to WIN/LOSS/EXPIRED.

    Usage::

        tracker = TradeTracker()
        asyncio.create_task(tracker.run())

        # On each new bar from the data stream:
        tracker.on_bar("SPY", close=510.50, high=511.20, low=509.80, atr=2.35)
    """

    def __init__(self, session_factory=None):
        self._running = False
        self._latest_bar: Dict[str, _BarSnapshot] = {}
        self._atr_cache: Dict[str, float] = {}
        self._bar_counts: Dict[int, int] = {}

        # Allow injection of a custom session factory for testing.
        # If None, uses the default lazy-initialized factory from config.
        self._session_factory = session_factory

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main tracking loop.

        Queries the DB for PENDING signals every POLL_INTERVAL_SECONDS
        and resolves them based on the latest price data.
        """
        self._running = True
        logger.info("trade_tracker_started")

        while self._running:
            try:
                await self._check_pending_trades()
            except Exception:
                logger.exception("trade_tracker_error")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)

        logger.info("trade_tracker_stopped")

    async def stop(self) -> None:
        """Stop the tracker gracefully."""
        self._running = False
        logger.info("trade_tracker_stopping")

    # ------------------------------------------------------------------
    # Data feed
    # ------------------------------------------------------------------

    def on_bar(
        self,
        symbol: str,
        close: float,
        high: float,
        low: float,
        atr: float,
    ) -> None:
        """Called by the pipeline when a new 1-minute bar arrives.

        Updates the latest price snapshot, ATR cache, and increments
        bar counters for all pending signals on this symbol.

        Args:
            symbol: Ticker symbol.
            close: Bar close price.
            high: Bar high price.
            low: Bar low price.
            atr: Current ATR(14) for this symbol.
        """
        self._latest_bar[symbol] = _BarSnapshot(close, high, low)
        self._atr_cache[symbol] = atr

        # Increment bar count for every tracked signal
        for sid in list(self._bar_counts):
            self._bar_counts[sid] += 1

    def register_signal(self, signal_id: int) -> None:
        """Register a newly created PENDING signal for bar counting.

        Must be called immediately after persisting the signal to the DB
        so the tracker can monitor its bar age for TIMEOUT detection.

        Args:
            signal_id: The DB primary key of the new Signal row.
        """
        self._bar_counts[signal_id] = 0
        logger.debug("tracker_signal_registered", signal_id=signal_id)

    # ------------------------------------------------------------------
    # Trade resolution
    # ------------------------------------------------------------------

    async def _check_pending_trades(self) -> None:
        """Fetch all PENDING signals from the DB and resolve eligible ones.

        A trade is resolved when:
        - The price hits the profit target (WIN)
        - The price hits the stop loss (LOSS)
        - TIMEOUT_BARS have passed since entry (EXPIRED)
        """
        factory = self._session_factory or get_async_session_factory()
        signal_repo = SignalRepository()
        outcome_repo = TradeOutcomeRepository()

        async with factory() as session:
            pending = await signal_repo.get_pending_signals(session)

            for signal in pending:
                symbol = signal.symbol
                if symbol not in self._latest_bar:
                    continue  # No price data yet for this symbol

                current = self._latest_bar[symbol]
                atr = self._atr_cache.get(symbol)
                if atr is None or atr <= 0:
                    continue  # No valid ATR yet

                is_call = self._is_call_signal(signal.signal_type)
                entry = signal.entry_price
                resolved = False

                # --- Check profit target ---
                if is_call:
                    target = entry + TARGET_MULT * atr
                    if current.high >= target:
                        pnl = target - entry
                        await self._resolve(
                            session, signal, target, pnl,
                            ExitReason.TARGET_HIT, signal_repo, outcome_repo,
                        )
                        resolved = True
                else:
                    target = entry - TARGET_MULT * atr
                    if current.low <= target:
                        pnl = entry - target
                        await self._resolve(
                            session, signal, target, pnl,
                            ExitReason.TARGET_HIT, signal_repo, outcome_repo,
                        )
                        resolved = True

                if resolved:
                    self._bar_counts.pop(signal.id, None)
                    continue

                # --- Check stop loss ---
                if is_call:
                    stop = entry - STOP_MULT * atr
                    if current.low <= stop:
                        pnl = stop - entry  # negative
                        await self._resolve(
                            session, signal, stop, pnl,
                            ExitReason.STOP_LOSS, signal_repo, outcome_repo,
                        )
                        resolved = True
                else:
                    stop = entry + STOP_MULT * atr
                    if current.high >= stop:
                        pnl = entry - stop  # negative
                        await self._resolve(
                            session, signal, stop, pnl,
                            ExitReason.STOP_LOSS, signal_repo, outcome_repo,
                        )
                        resolved = True

                if resolved:
                    self._bar_counts.pop(signal.id, None)
                    continue

                # --- Check timeout ---
                bars_elapsed = self._bar_counts.get(signal.id, 0)
                if bars_elapsed >= TIMEOUT_BARS:
                    pnl = current.close - entry if is_call else entry - current.close
                    await self._resolve(
                        session, signal, current.close, pnl,
                        ExitReason.TIMEOUT, signal_repo, outcome_repo,
                    )
                    self._bar_counts.pop(signal.id, None)

            await session.commit()

    async def _resolve(
        self,
        session,
        signal,
        exit_price: float,
        pnl: float,
        reason: ExitReason,
        signal_repo: SignalRepository,
        outcome_repo: TradeOutcomeRepository,
    ) -> None:
        """Mark a signal as resolved and persist the outcome.

        Args:
            session: Active DB session.
            signal: The Signal ORM object.
            exit_price: Price at which the trade closed.
            pnl: Profit/loss in dollars.
            reason: Why the trade closed.
        """
        new_status = SignalStatus.WIN if reason == ExitReason.TARGET_HIT else SignalStatus.LOSS
        if reason == ExitReason.TIMEOUT:
            new_status = SignalStatus.EXPIRED

        outcome = TradeOutcome(
            signal_id=signal.id,
            exit_price=exit_price,
            exit_timestamp=datetime.now(timezone.utc),
            pnl=round(pnl, 4),
            exit_reason=reason.value,
        )
        await outcome_repo.create(session, outcome)
        await signal_repo.update_status(session, signal.id, new_status)

        logger.info(
            "trade_resolved",
            signal_id=signal.id,
            symbol=signal.symbol,
            signal_type=signal.signal_type,
            entry=signal.entry_price,
            exit=exit_price,
            pnl=round(pnl, 4),
            reason=reason.value,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_call_signal(signal_type: str) -> bool:
        """Check if a signal type is bullish (CALL_FADE or CALL_BREAKOUT).

        PUT signals are bearish and have inverted target/stop logic.
        """
        return "CALL" in signal_type.upper()