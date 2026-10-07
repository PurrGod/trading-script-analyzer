"""Repository layer — async CRUD operations for Signal and TradeOutcome models.

Provides a clean data access layer so business logic never writes raw SQL.
All methods are async and accept an AsyncSession as the first argument.
"""

from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Signal, SignalStatus, TradeOutcome
from src.logging_config import get_logger

logger = get_logger(__name__)


class SignalRepository:
    """Async CRUD repository for the Signal model."""

    async def create(self, session: AsyncSession, signal: Signal) -> Signal:
        """Insert a new signal into the database.

        Args:
            session: Active async DB session.
            signal: Signal ORM instance to persist.

        Returns:
            The same signal instance (now with an id assigned).
        """
        session.add(signal)
        await session.flush()
        logger.debug("signal_created", signal_id=signal.id, symbol=signal.symbol)
        return signal

    async def get_by_id(self, session: AsyncSession, signal_id: int) -> Optional[Signal]:
        """Fetch a signal by its primary key."""
        result = await session.execute(select(Signal).where(Signal.id == signal_id))
        return result.scalar_one_or_none()

    async def get_by_status(
        self, session: AsyncSession, status: SignalStatus
    ) -> List[Signal]:
        """Fetch all signals with a given status."""
        result = await session.execute(
            select(Signal).where(Signal.status == status.value).order_by(Signal.timestamp.desc())
        )
        return list(result.scalars().all())

    async def update_status(
        self, session: AsyncSession, signal_id: int, status: SignalStatus
    ) -> None:
        """Update the status of a signal."""
        signal = await self.get_by_id(session, signal_id)
        if signal:
            signal.status = status.value
            await session.flush()

    async def update_gemini_results(
        self,
        session: AsyncSession,
        signal_id: int,
        confidence: int,
        regime_type: str,
        recommendation: str,
        risks: List[str],
    ) -> None:
        """Update a signal with Gemini evaluation results."""
        signal = await self.get_by_id(session, signal_id)
        if signal:
            signal.gemini_confidence = confidence
            signal.gemini_regime_type = regime_type
            signal.gemini_recommendation = recommendation
            signal.key_risks_list = risks
            await session.flush()

    async def get_win_rate(
        self,
        session: AsyncSession,
        signal_type: Optional[str] = None,
        gemini_recommendation: Optional[str] = None,
    ) -> dict:
        """Compute win rate with optional filters.

        Args:
            session: Active async DB session.
            signal_type: Filter by signal type (e.g., 'CALL_BREAKOUT').
            gemini_recommendation: Filter by Gemini recommendation ('CONFIRM' or 'REJECT').

        Returns:
            Dict with keys: total, wins, losses, expired, win_rate_pct.
        """
        # Build filtered query
        query = select(Signal).where(Signal.status.in_(
            [SignalStatus.WIN.value, SignalStatus.LOSS.value, SignalStatus.EXPIRED.value]
        ))

        if signal_type:
            query = query.where(Signal.signal_type == signal_type)
        if gemini_recommendation:
            query = query.where(Signal.gemini_recommendation == gemini_recommendation)

        result = await session.execute(query)
        signals = list(result.scalars().all())

        total = len(signals)
        wins = sum(1 for s in signals if s.status == SignalStatus.WIN.value)
        losses = sum(1 for s in signals if s.status == SignalStatus.LOSS.value)
        expired = sum(1 for s in signals if s.status == SignalStatus.EXPIRED.value)
        win_rate = (wins / total * 100) if total > 0 else 0.0

        return {
            "total": total,
            "wins": wins,
            "losses": losses,
            "expired": expired,
            "win_rate_pct": round(win_rate, 2),
        }

    async def get_pending_signals(self, session: AsyncSession) -> List[Signal]:
        """Fetch all signals that are still waiting for outcome resolution."""
        return await self.get_by_status(session, SignalStatus.PENDING)


class TradeOutcomeRepository:
    """Async CRUD repository for the TradeOutcome model."""

    async def create(self, session: AsyncSession, outcome: TradeOutcome) -> TradeOutcome:
        """Insert a new trade outcome record."""
        session.add(outcome)
        await session.flush()
        logger.debug(
            "outcome_created",
            signal_id=outcome.signal_id,
            pnl=outcome.pnl,
            reason=outcome.exit_reason,
        )
        return outcome