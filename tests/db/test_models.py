"""Tests for SQLAlchemy ORM models.

Validates table creation, CRUD operations, column constraints,
foreign keys, enums, and the JSON roundtrip for gemini_key_risks.
"""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from src.db.models import ExitReason, Signal, SignalStatus, TradeOutcome


# ======================================================================
# Signal model
# ======================================================================


class TestSignalModel:
    """Tests for the Signal ORM model."""

    @pytest.mark.asyncio
    async def test_create_and_query_signal(self, test_session):
        """Insert a Signal, commit, query back — all fields match."""
        signal = Signal(
            timestamp=datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc),
            symbol="SPY",
            signal_type="CALL_BREAKOUT",
            entry_price=510.75,
            status=SignalStatus.PENDING.value,
        )
        test_session.add(signal)
        await test_session.commit()

        # Query back
        result = await test_session.execute(
            select(Signal).where(Signal.id == signal.id)
        )
        fetched = result.scalar_one()

        assert fetched.symbol == "SPY"
        assert fetched.signal_type == "CALL_BREAKOUT"
        assert fetched.entry_price == 510.75
        assert fetched.status == SignalStatus.PENDING.value
        assert fetched.id is not None
        assert fetched.created_at is not None

    @pytest.mark.asyncio
    async def test_default_status_is_pending(self, test_session):
        """Signal created without explicit status defaults to PENDING."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="QQQ",
            signal_type="PUT_FADE",
            entry_price=405.30,
        )
        test_session.add(signal)
        await test_session.commit()

        assert signal.status == SignalStatus.PENDING.value

    @pytest.mark.asyncio
    async def test_key_risks_json_roundtrip(self, test_session):
        """gemini_key_risks serializes and deserializes as JSON correctly."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_FADE",
            entry_price=500.0,
        )
        risks = ["High volatility at open", "Upcoming FOMC meeting", "Low volume confirmation"]
        signal.key_risks_list = risks
        test_session.add(signal)
        await test_session.commit()

        # Verify stored as JSON string
        raw = signal.gemini_key_risks
        assert isinstance(raw, str)
        parsed = json.loads(raw)
        assert parsed == risks

        # Verify property reads back correctly
        assert signal.key_risks_list == risks

    @pytest.mark.asyncio
    async def test_key_risks_empty_list(self, test_session):
        """Empty gemini_key_risks returns empty list."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_BREAKOUT",
            entry_price=500.0,
        )
        test_session.add(signal)
        await test_session.commit()

        assert signal.key_risks_list == []

    @pytest.mark.asyncio
    async def test_key_risks_malformed_json(self, test_session):
        """Malformed JSON in gemini_key_risks returns empty list gracefully."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_BREAKOUT",
            entry_price=500.0,
            gemini_key_risks="not valid json {{{",
        )
        test_session.add(signal)
        await test_session.commit()

        # Should not raise, returns empty list
        assert signal.key_risks_list == []

    @pytest.mark.asyncio
    async def test_status_transitions(self, test_session):
        """Signal status can be updated from PENDING → WIN."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="PUT_BREAKOUT",
            entry_price=500.0,
        )
        test_session.add(signal)
        await test_session.commit()

        assert signal.status == SignalStatus.PENDING.value

        signal.status = SignalStatus.WIN.value
        await test_session.commit()

        result = await test_session.execute(select(Signal).where(Signal.id == signal.id))
        updated = result.scalar_one()
        assert updated.status == SignalStatus.WIN.value


# ======================================================================
# TradeOutcome model
# ======================================================================


class TestTradeOutcomeModel:
    """Tests for the TradeOutcome ORM model."""

    @pytest.mark.asyncio
    async def test_foreign_key_relationship(self, test_session):
        """TradeOutcome FK to Signal works; relationship loads correctly."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_BREAKOUT",
            entry_price=510.75,
        )
        test_session.add(signal)
        await test_session.flush()

        outcome = TradeOutcome(
            signal_id=signal.id,
            exit_price=512.50,
            exit_timestamp=datetime.now(timezone.utc),
            pnl=1.75,
            exit_reason=ExitReason.TARGET_HIT.value,
        )
        test_session.add(outcome)
        await test_session.commit()

        # Query back and verify FK relationship
        result = await test_session.execute(
            select(TradeOutcome).where(TradeOutcome.signal_id == signal.id)
        )
        fetched = result.scalar_one()

        assert fetched.signal_id == signal.id
        assert fetched.exit_price == 512.50
        assert fetched.pnl == 1.75
        assert fetched.exit_reason == ExitReason.TARGET_HIT.value

        # Relationship: outcome.signal should load the parent
        assert fetched.signal is not None
        assert fetched.signal.symbol == "SPY"

    @pytest.mark.asyncio
    async def test_signal_has_outcome_relationship(self, test_session):
        """Signal.outcomes relationship loads the TradeOutcome."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="QQQ",
            signal_type="PUT_FADE",
            entry_price=400.0,
        )
        test_session.add(signal)
        await test_session.flush()

        outcome = TradeOutcome(
            signal_id=signal.id,
            exit_price=398.00,
            exit_timestamp=datetime.now(timezone.utc),
            pnl=2.00,
            exit_reason=ExitReason.TARGET_HIT.value,
        )
        test_session.add(outcome)
        await test_session.commit()

        # Re-query with eager loading to avoid lazy-load greenlet issues
        from sqlalchemy.orm import selectinload
        result = await test_session.execute(
            select(Signal).where(Signal.id == signal.id).options(selectinload(Signal.outcomes))
        )
        fetched = result.scalar_one()
        assert fetched.outcomes is not None
        assert fetched.outcomes.exit_price == 398.00

    @pytest.mark.asyncio
    async def test_negative_pnl_stored(self, test_session):
        """Negative PnL (loss) is stored correctly."""
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_FADE",
            entry_price=500.0,
        )
        test_session.add(signal)
        await test_session.flush()

        outcome = TradeOutcome(
            signal_id=signal.id,
            exit_price=497.50,
            exit_timestamp=datetime.now(timezone.utc),
            pnl=-2.50,
            exit_reason=ExitReason.STOP_LOSS.value,
        )
        test_session.add(outcome)
        await test_session.commit()

        result = await test_session.execute(
            select(TradeOutcome).where(TradeOutcome.signal_id == signal.id)
        )
        fetched = result.scalar_one()
        assert fetched.pnl == -2.50


# ======================================================================
# Repository
# ======================================================================


class TestSignalRepository:
    """Tests for SignalRepository CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_and_find(self, test_session):
        """create() then get_by_id() returns the same signal."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY",
            signal_type="CALL_BREAKOUT",
            entry_price=510.75,
        )
        created = await repo.create(test_session, signal)
        await test_session.commit()

        found = await repo.get_by_id(test_session, created.id)
        assert found is not None
        assert found.symbol == "SPY"
        assert found.id == created.id

    @pytest.mark.asyncio
    async def test_get_by_status(self, test_session):
        """get_by_status() filters correctly."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        now = datetime.now(timezone.utc)

        # Create 2 PENDING + 1 WIN
        for i in range(2):
            s = Signal(
                timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT",
                entry_price=500.0 + i, status=SignalStatus.PENDING.value,
            )
            await repo.create(test_session, s)

        s_win = Signal(
            timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT",
            entry_price=502.0, status=SignalStatus.WIN.value,
        )
        await repo.create(test_session, s_win)
        await test_session.commit()

        pending = await repo.get_by_status(test_session, SignalStatus.PENDING)
        assert len(pending) == 2

        wins = await repo.get_by_status(test_session, SignalStatus.WIN)
        assert len(wins) == 1

    @pytest.mark.asyncio
    async def test_update_status(self, test_session):
        """update_status() changes the signal's status."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        signal = Signal(
            timestamp=datetime.now(timezone.utc),
            symbol="SPY", signal_type="CALL_BREAKOUT", entry_price=500.0,
        )
        await repo.create(test_session, signal)
        await test_session.commit()

        await repo.update_status(test_session, signal.id, SignalStatus.WIN)
        await test_session.commit()

        found = await repo.get_by_id(test_session, signal.id)
        assert found.status == SignalStatus.WIN.value

    @pytest.mark.asyncio
    async def test_get_win_rate(self, test_session):
        """get_win_rate() computes correct statistics."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        now = datetime.now(timezone.utc)

        # 3 WIN, 1 LOSS = 75% win rate
        for _ in range(3):
            s = Signal(
                timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT",
                entry_price=500.0, status=SignalStatus.WIN.value,
            )
            await repo.create(test_session, s)

        s_loss = Signal(
            timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT",
            entry_price=500.0, status=SignalStatus.LOSS.value,
        )
        await repo.create(test_session, s_loss)
        await test_session.commit()

        stats = await repo.get_win_rate(test_session)
        assert stats["total"] == 4
        assert stats["wins"] == 3
        assert stats["losses"] == 1
        assert stats["expired"] == 0
        assert stats["win_rate_pct"] == 75.0

    @pytest.mark.asyncio
    async def test_get_win_rate_empty(self, test_session):
        """get_win_rate() on empty DB returns 0 without error."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        stats = await repo.get_win_rate(test_session)
        assert stats["total"] == 0
        assert stats["win_rate_pct"] == 0.0

    @pytest.mark.asyncio
    async def test_get_win_rate_filtered_by_type(self, test_session):
        """get_win_rate() filtered by signal_type returns correct subset."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        now = datetime.now(timezone.utc)

        # 2 CALL wins, 1 PUT win
        for _ in range(2):
            s = Signal(timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT", entry_price=500.0, status=SignalStatus.WIN.value)
            await repo.create(test_session, s)
        s = Signal(timestamp=now, symbol="SPY", signal_type="PUT_FADE", entry_price=500.0, status=SignalStatus.WIN.value)
        await repo.create(test_session, s)
        await test_session.commit()

        stats = await repo.get_win_rate(test_session, signal_type="CALL_BREAKOUT")
        assert stats["total"] == 2
        assert stats["wins"] == 2

    @pytest.mark.asyncio
    async def test_pending_excluded_from_win_rate(self, test_session):
        """PENDING signals are excluded from win rate calculation."""
        from src.db.repository import SignalRepository

        repo = SignalRepository()
        now = datetime.now(timezone.utc)

        s = Signal(timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT", entry_price=500.0, status=SignalStatus.WIN.value)
        await repo.create(test_session, s)
        s2 = Signal(timestamp=now, symbol="SPY", signal_type="CALL_BREAKOUT", entry_price=501.0, status=SignalStatus.PENDING.value)
        await repo.create(test_session, s2)
        await test_session.commit()

        stats = await repo.get_win_rate(test_session)
        # PENDING signal should not be counted
        assert stats["total"] == 1
        assert stats["wins"] == 1