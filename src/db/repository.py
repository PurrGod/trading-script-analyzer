"""Repository layer — async CRUD for Signal, TradeOutcome and outcome labels.

Provides a clean data access layer so business logic never writes raw SQL.
All methods are async and accept an AsyncSession as the first argument.
"""

import json
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import (
    Signal,
    SignalFeature,
    SignalOutcome,
    SignalStatus,
    TradeOutcome,
)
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


class SignalOutcomeRepository:
    """Async CRUD repository for forward-return labels (factor validation)."""

    async def create(
        self, session: AsyncSession, outcome: SignalOutcome
    ) -> SignalOutcome:
        session.add(outcome)
        await session.flush()
        logger.debug(
            "forward_outcome_created",
            symbol=outcome.symbol,
            signal_type=outcome.signal_type,
            resolved=outcome.resolved,
            return_bps=outcome.return_bps,
        )
        return outcome

    async def get_by_identity(
        self, session: AsyncSession, symbol: str, signal_type: str, bar_ts
    ) -> Optional[SignalOutcome]:
        """Look up a label by (symbol, type, bar) so re-polls don't duplicate."""
        result = await session.execute(
            select(SignalOutcome).where(
                SignalOutcome.symbol == symbol,
                SignalOutcome.signal_type == signal_type,
                SignalOutcome.bar_ts == bar_ts,
            )
        )
        return result.scalars().first()

    async def upsert(self, session: AsyncSession, outcome: SignalOutcome) -> SignalOutcome:
        """Insert, or update the existing row for the same signal identity.

        watch re-derives the same signal on every poll until enough forward
        bars exist; without an upsert the table would fill with duplicates and
        the last write would be the final, resolved label.
        """
        existing = await self.get_by_identity(
            session, outcome.symbol, outcome.signal_type, outcome.bar_ts
        )
        if existing is None:
            return await self.create(session, outcome)
        # A later, shorter poll must not erase a completed forward window.
        if existing.resolved and (
            not outcome.resolved or outcome.bars_available < existing.bars_available
        ):
            return existing
        for column in (
            "entry_price", "horizon_bars", "resolved", "bars_available",
            "return_bps", "return_pct", "mfe_atr", "mae_atr", "mfe_price",
            "mae_price", "bars_to_mfe", "bars_to_mae", "target_hit",
            "stop_hit", "bars_to_target", "bars_to_stop", "exit_price",
            "max_close", "min_close",
        ):
            setattr(existing, column, getattr(outcome, column))
        if outcome.signal_id is not None:
            existing.signal_id = outcome.signal_id
        await session.flush()
        return existing

    async def list_resolved(
        self, session: AsyncSession, symbol: Optional[str] = None
    ) -> List[SignalOutcome]:
        query = select(SignalOutcome).where(SignalOutcome.resolved.is_(True))
        if symbol:
            query = query.where(SignalOutcome.symbol == symbol)
        result = await session.execute(query.order_by(SignalOutcome.bar_ts))
        return list(result.scalars().all())


class SignalFeatureRepository:
    """First-write-wins detection snapshots; outcomes are updated separately."""

    async def upsert(
        self, session: AsyncSession, feature: SignalFeature
    ) -> SignalFeature:
        result = await session.execute(
            select(SignalFeature).where(
                SignalFeature.symbol == feature.symbol,
                SignalFeature.signal_type == feature.signal_type,
                SignalFeature.bar_ts == feature.bar_ts,
            )
        )
        existing = result.scalars().first()
        if existing is None:
            session.add(feature)
            await session.flush()
            return feature
        if existing.signal_id is None and feature.signal_id is not None:
            existing.signal_id = feature.signal_id
        await session.flush()
        return existing

    async def list_all(
        self, session: AsyncSession, symbol: Optional[str] = None
    ) -> List[SignalFeature]:
        query = select(SignalFeature)
        if symbol:
            query = query.where(SignalFeature.symbol == symbol)
        result = await session.execute(query.order_by(SignalFeature.bar_ts))
        return list(result.scalars().all())

    @staticmethod
    def to_feature(
        *, symbol: str, signal_type: str, bar_ts, ctx: dict,
        verdict: str | None = None, signal_id: int | None = None,
    ) -> SignalFeature:
        """Build a SignalFeature from a signal context dict.

        Promotes the fields analysis groups by and stores the whole context as
        JSON so a newly logged factor needs no schema change.
        """
        gex = ctx.get("gex") or {}
        return SignalFeature(
            signal_id=signal_id,
            symbol=symbol,
            signal_type=signal_type,
            bar_ts=bar_ts,
            verdict=verdict,
            score=ctx.get("score"),
            tier=ctx.get("tier"),
            gex_net=gex.get("gex_net"),
            gex_regime=gex.get("gex_regime"),
            gex_shape=gex.get("gex_shape"),
            gex_flip=gex.get("gex_flip"),
            ndf=gex.get("ndf"),
            net_premium=gex.get("net_premium"),
            net_premium_0dte=gex.get("net_premium_0dte"),
            velocity=gex.get("gex_velocity"),
            features=json.dumps(ctx, default=str, allow_nan=False),
        )
