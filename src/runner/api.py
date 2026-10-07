"""FastAPI control plane — REST API for monitoring and controlling the pipeline.

Provides endpoints for:
- Health check
- Signal listing and filtering
- Win rate statistics
- Aggregate pipeline stats
- Backtest triggering
"""

from fastapi import FastAPI, HTTPException, Query
from sqlalchemy import func, select

from src.db.database import get_async_session_factory
from src.db.models import Signal, SignalStatus
from src.db.repository import SignalRepository
from src.logging_config import get_logger

logger = get_logger(__name__)

app = FastAPI(
    title="ScalpMasterV3 Pipeline",
    description="Headless ScalpMasterV3 Trading Pipeline & AI Regime Evaluator",
    version="0.1.0",
)

_repo = SignalRepository()


def _get_factory():
    """Get the session factory (handles lazy init)."""
    return get_async_session_factory()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/health")
async def health():
    """Liveness check endpoint."""
    return {"status": "ok"}


@app.get("/signals")
async def list_signals(
    symbol: str = Query(None, description="Filter by symbol (SPY, QQQ)"),
    status: str = Query(None, description="Filter by status (PENDING, WIN, LOSS, EXPIRED)"),
    signal_type: str = Query(None, description="Filter by signal type"),
    limit: int = Query(50, ge=1, le=200, description="Maximum signals to return"),
):
    """List recent trading signals with optional filters."""
    factory = _get_factory()
    async with factory() as session:
        query = select(Signal).order_by(Signal.timestamp.desc())

        if symbol:
            query = query.where(Signal.symbol == symbol.upper())
        if status:
            query = query.where(Signal.status == status.upper())
        if signal_type:
            query = query.where(Signal.signal_type == signal_type.upper())

        query = query.limit(limit)
        result = await session.execute(query)
        signals = result.scalars().all()

        return {
            "count": len(signals),
            "signals": [
                {
                    "id": s.id,
                    "timestamp": s.timestamp.isoformat(),
                    "symbol": s.symbol,
                    "signal_type": s.signal_type,
                    "entry_price": s.entry_price,
                    "status": s.status,
                    "gemini_confidence": s.gemini_confidence,
                    "gemini_recommendation": s.gemini_recommendation,
                    "gemini_regime_type": s.gemini_regime_type,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                }
                for s in signals
            ],
        }


@app.get("/signals/{signal_id}")
async def get_signal(signal_id: int):
    """Get a single signal by ID."""
    factory = _get_factory()
    async with factory() as session:
        s = await _repo.get_by_id(session, signal_id)
        if s is None:
            raise HTTPException(status_code=404, detail="Signal not found")

        return {
            "id": s.id,
            "timestamp": s.timestamp.isoformat(),
            "symbol": s.symbol,
            "signal_type": s.signal_type,
            "entry_price": s.entry_price,
            "status": s.status,
            "gemini_confidence": s.gemini_confidence,
            "gemini_regime_type": s.gemini_regime_type,
            "gemini_recommendation": s.gemini_recommendation,
            "gemini_key_risks": s.key_risks_list,
            "created_at": s.created_at.isoformat() if s.created_at else None,
        }


@app.get("/winrate")
async def get_winrate(
    signal_type: str = Query(None, description="Filter by signal type"),
    gemini_recommendation: str = Query(None, description="Filter by Gemini CONFIRM/REJECT"),
):
    """Get win rate statistics, optionally filtered."""
    factory = _get_factory()
    async with factory() as session:
        stats = await _repo.get_win_rate(
            session,
            signal_type=signal_type,
            gemini_recommendation=gemini_recommendation,
        )
        return stats


@app.get("/stats")
async def get_stats():
    """Aggregate pipeline statistics across all signals."""
    factory = _get_factory()
    async with factory() as session:
        # Total counts
        total_result = await session.execute(select(func.count(Signal.id)))
        total_signals = total_result.scalar() or 0

        # Overall win rate
        win_rate = await _repo.get_win_rate(session)

        # Average Gemini confidence
        conf_result = await session.execute(
            select(func.avg(Signal.gemini_confidence)).where(
                Signal.gemini_confidence.isnot(None)
            )
        )
        avg_confidence = round(conf_result.scalar() or 0, 1)

        # Signals by regime type
        regime_result = await session.execute(
            select(Signal.gemini_regime_type, func.count(Signal.id))
            .where(Signal.gemini_regime_type.isnot(None))
            .group_by(Signal.gemini_regime_type)
        )
        signals_by_regime = {row[0]: row[1] for row in regime_result.all()}

        # Signals by signal type
        type_result = await session.execute(
            select(Signal.signal_type, func.count(Signal.id))
            .group_by(Signal.signal_type)
        )
        signals_by_type = {row[0]: row[1] for row in type_result.all()}

        # Signals by status
        status_result = await session.execute(
            select(Signal.status, func.count(Signal.id))
            .group_by(Signal.status)
        )
        signals_by_status = {row[0]: row[1] for row in status_result.all()}

        return {
            "total_signals": total_signals,
            "win_rate_pct": win_rate["win_rate_pct"],
            "total_resolved": win_rate["total"],
            "wins": win_rate["wins"],
            "losses": win_rate["losses"],
            "expired": win_rate["expired"],
            "avg_gemini_confidence": avg_confidence,
            "signals_by_regime": signals_by_regime,
            "signals_by_type": signals_by_type,
            "signals_by_status": signals_by_status,
        }


@app.post("/backtest")
async def trigger_backtest(
    symbol: str = "SPY",
    start_date: str = "2024-01-01",
    end_date: str = "2024-06-30",
):
    """Trigger a historical backtest run.

    Returns the summary immediately. For long backtests, this will
    block the request until completion.
    """
    from src.runner.backtest import BacktestEngine

    engine = BacktestEngine()
    try:
        result = await engine.run(symbol, start_date, end_date)
        return {"status": "completed", **result}
    except Exception as e:
        logger.exception("api_backtest_failed")
        raise HTTPException(status_code=500, detail=str(e))