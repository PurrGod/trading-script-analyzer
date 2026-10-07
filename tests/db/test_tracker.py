"""Tests for the TradeTracker.

Validates that PENDING signals are correctly resolved to WIN, LOSS, or
EXPIRED based on ATR-based targets and stop losses.

Each test injects the test session factory into the tracker so it
connects to the isolated in-memory test database.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from src.db.models import ExitReason, Signal, SignalStatus, TradeOutcome
from src.db.repository import SignalRepository
from src.db.tracker import TIMEOUT_BARS, TradeTracker


# ======================================================================
# Helpers
# ======================================================================


async def _create_pending_signal(session, symbol="SPY", signal_type="CALL_BREAKOUT", entry=500.0):
    """Create and persist a PENDING signal, return its ID."""
    repo = SignalRepository()
    signal = Signal(
        timestamp=datetime.now(timezone.utc),
        symbol=symbol,
        signal_type=signal_type,
        entry_price=entry,
        status=SignalStatus.PENDING.value,
    )
    await repo.create(session, signal)
    await session.commit()
    return signal.id


def _make_tracker(test_engine) -> TradeTracker:
    """Create a TradeTracker that talks to the test database."""
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    return TradeTracker(session_factory=factory)


async def _get_signal(session, signal_id) -> Signal:
    """Fetch a signal by ID using a simple query (bypasses repo for fresh read)."""
    result = await session.execute(select(Signal).where(Signal.id == signal_id))
    return result.scalar_one()


async def _get_outcome(session, signal_id) -> TradeOutcome | None:
    """Fetch the outcome for a signal."""
    result = await session.execute(
        select(TradeOutcome).where(TradeOutcome.signal_id == signal_id)
    )
    return result.scalar_one_or_none()


# ======================================================================
# Call signal tests
# ======================================================================


class TestCallSignalResolution:
    """Call: target = entry + 1.5*ATR (above), stop = entry - 1.0*ATR (below)."""

    @pytest.mark.asyncio
    async def test_win_on_target_hit(self, test_session, test_engine):
        """Price high reaches entry + 1.5*ATR → WIN."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        tracker.on_bar("SPY", close=503.00, high=503.50, low=501.00, atr=2.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.WIN.value

        outcome = await _get_outcome(test_session, signal_id)
        assert outcome is not None
        assert outcome.exit_price == 503.0
        assert outcome.pnl == pytest.approx(3.0)
        assert outcome.exit_reason == ExitReason.TARGET_HIT.value

    @pytest.mark.asyncio
    async def test_loss_on_stop_hit(self, test_session, test_engine):
        """Price low reaches entry - 1.0*ATR → LOSS."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        tracker.on_bar("SPY", close=497.00, high=499.00, low=497.50, atr=2.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.LOSS.value

    @pytest.mark.asyncio
    async def test_target_takes_priority_over_stop(self, test_session, test_engine):
        """When BOTH target and stop are hit, target (checked first) wins."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        # ATR=5 → target=507.5, stop=495.  Bar spans both.
        tracker.on_bar("SPY", close=500.00, high=508.00, low=494.00, atr=5.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.WIN.value


# ======================================================================
# Put signal tests
# ======================================================================


class TestPutSignalResolution:
    """Put: target = entry - 1.5*ATR (below), stop = entry + 1.0*ATR (above)."""

    @pytest.mark.asyncio
    async def test_win_on_target_hit(self, test_session, test_engine):
        """Price low reaches entry - 1.5*ATR → WIN."""
        signal_id = await _create_pending_signal(test_session, symbol="QQQ", signal_type="PUT_FADE", entry=400.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        tracker.on_bar("QQQ", close=397.00, high=398.00, low=396.50, atr=2.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.WIN.value

    @pytest.mark.asyncio
    async def test_loss_on_stop_hit(self, test_session, test_engine):
        """Price high reaches entry + 1.0*ATR → LOSS."""
        signal_id = await _create_pending_signal(test_session, symbol="QQQ", signal_type="PUT_BREAKOUT", entry=400.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        tracker.on_bar("QQQ", close=405.00, high=405.50, low=403.00, atr=3.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.LOSS.value


# ======================================================================
# Timeout tests
# ======================================================================


class TestTimeout:
    """Tests for TIMEOUT expiry."""

    @pytest.mark.asyncio
    async def test_expired_after_timeout_bars(self, test_session, test_engine):
        """TIMEOUT_BARS without target/stop → EXPIRED."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        # Feed bars that never hit target (503) or stop (498), staying at 501
        for _ in range(TIMEOUT_BARS):
            tracker.on_bar("SPY", close=501.00, high=501.50, low=500.50, atr=2.0)

        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.EXPIRED.value

    @pytest.mark.asyncio
    async def test_not_expired_before_timeout(self, test_session, test_engine):
        """Before TIMEOUT_BARS bars, signal stays PENDING."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        for _ in range(TIMEOUT_BARS - 1):
            tracker.on_bar("SPY", close=501.00, high=501.50, low=500.50, atr=2.0)

        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.PENDING.value


# ======================================================================
# Edge case tests
# ======================================================================


class TestTrackerEdgeCases:
    """Edge case tests for the tracker."""

    @pytest.mark.asyncio
    async def test_skip_signal_without_price_data(self, test_session, test_engine):
        """Signals for symbols with no on_bar() data remain PENDING."""
        signal_id = await _create_pending_signal(test_session, symbol="SPY", entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.PENDING.value

    @pytest.mark.asyncio
    async def test_skip_signal_without_atr(self, test_session, test_engine):
        """Signals without valid ATR remain PENDING."""
        signal_id = await _create_pending_signal(test_session, symbol="SPY", entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        tracker.on_bar("SPY", close=500.00, high=501.00, low=499.00, atr=0.0)
        await tracker._check_pending_trades()

        signal = await _get_signal(test_session, signal_id)
        assert signal.status == SignalStatus.PENDING.value

    @pytest.mark.asyncio
    async def test_multiple_signals_resolved_independently(self, test_session, test_engine):
        """Multiple PENDING signals on same symbol resolve independently."""
        call_id = await _create_pending_signal(test_session, symbol="SPY", signal_type="CALL_BREAKOUT", entry=500.0)
        put_id = await _create_pending_signal(test_session, symbol="SPY", signal_type="PUT_FADE", entry=500.0)

        tracker = _make_tracker(test_engine)
        tracker.register_signal(call_id)
        tracker.register_signal(put_id)

        # high=504 hits call target (503) and put stop (502)
        tracker.on_bar("SPY", close=503.00, high=504.00, low=501.00, atr=2.0)
        await tracker._check_pending_trades()

        call_signal = await _get_signal(test_session, call_id)
        put_signal = await _get_signal(test_session, put_id)

        assert call_signal.status == SignalStatus.WIN.value
        assert put_signal.status == SignalStatus.LOSS.value

    @pytest.mark.asyncio
    async def test_different_symbols_independent(self, test_session, test_engine):
        """SPY and QQQ signals resolve using their respective price data."""
        spy_id = await _create_pending_signal(test_session, symbol="SPY", entry=500.0)
        qqq_id = await _create_pending_signal(test_session, symbol="QQQ", entry=400.0)

        tracker = _make_tracker(test_engine)
        tracker.register_signal(spy_id)
        tracker.register_signal(qqq_id)

        tracker.on_bar("SPY", close=503.00, high=504.00, low=501.00, atr=2.0)
        await tracker._check_pending_trades()

        spy_signal = await _get_signal(test_session, spy_id)
        qqq_signal = await _get_signal(test_session, qqq_id)

        assert spy_signal.status == SignalStatus.WIN.value
        assert qqq_signal.status == SignalStatus.PENDING.value

    @pytest.mark.asyncio
    async def test_bar_count_increments(self, test_session, test_engine):
        """Bar counts increment correctly for registered signals."""
        signal_id = await _create_pending_signal(test_session, entry=500.0)
        tracker = _make_tracker(test_engine)
        tracker.register_signal(signal_id)

        assert tracker._bar_counts[signal_id] == 0
        for _ in range(5):
            tracker.on_bar("SPY", close=501.00, high=501.50, low=500.50, atr=2.0)
        assert tracker._bar_counts[signal_id] == 5