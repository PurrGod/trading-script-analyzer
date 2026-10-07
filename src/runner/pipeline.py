"""Pipeline orchestrator — wires together all components into a running system.

Connects:
    DataStream → SignalDetector → DB logger + GeminiEvaluator + TradeTracker

into a single async event loop with concurrent processing.

Architecture:
    ┌─────────────┐     ┌──────────────┐     ┌────────────────────┐
    │ DataStream  │────▶│ _process_bars│────▶│ signal_queue       │
    │ Manager     │     │ (detect)     │     │ (asyncio.Queue)    │
    └─────────────┘     └──────┬───────┘     └────────┬───────────┘
                               │                      │
                               │ on_bar(tracker)      ▼
                               │              ┌──────────────┐
                               │              │ _handle_     │
                               │              │ signals      │
                               │              └──┬────┬──────┘
                               │                 │    │
                               │          DB log │    │ Gemini
                               │                 ▼    ▼
                               │           ┌──────────────┐
                               └──────────▶│ TradeTracker  │
                                           │ (background)  │
                                           └──────────────┘
"""

import asyncio
from datetime import datetime, timezone

from src.ai.evaluator import GeminiEvaluator
from src.config import settings
from src.data.stream import DataStreamManager
from src.db.database import close_db, get_async_session_factory, init_db
from src.db.models import Signal as DBSignal
from src.db.repository import SignalRepository
from src.db.tracker import TradeTracker
from src.engine.indicators import calc_atr
from src.engine.scoring import score_signal
from src.engine.signal_detector import SignalDetector
from src.logging_config import get_logger

logger = get_logger(__name__)


class PipelineOrchestrator:
    """Top-level orchestrator for the live trading pipeline.

    Responsibilities:
    1. Initialize all subsystem components.
    2. Coordinate data → indicator → signal → log/evaluate/track flow.
    3. Graceful shutdown on SIGTERM/SIGINT.
    """

    def __init__(self):
        self.stream_manager = DataStreamManager()
        self.detector = SignalDetector()
        self.evaluator = GeminiEvaluator()
        self.tracker = TradeTracker()

        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._signal_queue: asyncio.Queue = asyncio.Queue()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Start the live trading pipeline.

        1. Initialize the database.
        2. Start the data stream.
        3. Launch concurrent processing tasks and tracker.
        4. Handle graceful shutdown.
        """
        self._running = True
        logger.info("pipeline_starting", symbols=settings.symbols, paper=settings.paper_trading)

        # Initialize database
        await init_db()

        # Start data stream (connects to Alpaca)
        await self.stream_manager.start()

        # Start trade tracker as a background task
        tracker_task = asyncio.create_task(self.tracker.run(), name="trade_tracker")

        # Launch concurrent processing tasks
        self._tasks = [
            asyncio.create_task(self._process_bars(), name="process_bars"),
            asyncio.create_task(self._handle_signals(), name="handle_signals"),
        ]

        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            logger.info("pipeline_cancelled")
        finally:
            await self.tracker.stop()
            tracker_task.cancel()
            try:
                await tracker_task
            except asyncio.CancelledError:
                pass
            await self.shutdown()

    async def shutdown(self) -> None:
        """Gracefully stop all components."""
        self._running = False
        for task in self._tasks:
            if not task.done():
                task.cancel()
        await self.stream_manager.stop()
        await close_db()
        logger.info("pipeline_shutdown_complete")

    # ------------------------------------------------------------------
    # Bar processing
    # ------------------------------------------------------------------

    async def _process_bars(self) -> None:
        """Read DataFrames from the data stream and detect signals.

        For each (symbol, DataFrame) pair:
        1. Run SignalDetector to find signals.
        2. Enrich each signal with regime, session, HTF, volume profile,
           and a 0-100 quality score.
        3. Push detected signals onto the signal queue.
        4. Feed the latest bar data into the TradeTracker.
        """
        import numpy as np

        bars_seen = 0
        last_signal_bar: dict[str, int] = {}

        while self._running:
            try:
                symbol, df = await asyncio.wait_for(
                    self.stream_manager.output_queue.get(), timeout=10.0
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            bars_seen += 1

            # Detect signals
            signals = self.detector.evaluate(df, symbol)

            # Feed tracker with latest bar for pending trade resolution
            latest = df.iloc[-1]
            close = float(latest["close"])
            high = float(latest["high"])
            low = float(latest["low"])

            atr_arr = calc_atr(df["high"].values, df["low"].values, df["close"].values, period=14)
            atr = float(atr_arr[-1]) if not np.isnan(atr_arr[-1]) else 1.0

            self.tracker.on_bar(symbol, close=close, high=high, low=low, atr=atr)

            if not signals:
                continue

            # ---- Enrich with full context (matches the backtest engine) ----
            context = self._build_context(df)

            for sig in signals:
                stype = sig.signal_type.value
                # Simple 3-bar cooldown per signal type (prevents duplicate spam)
                if bars_seen - last_signal_bar.get(stype, -999) < 3:
                    continue
                last_signal_bar[stype] = bars_seen

                sig_ctx = dict(context)
                qs = score_signal(stype, sig_ctx)

                logger.info(
                    "SIGNAL",
                    type=stype,
                    symbol=symbol,
                    price=round(sig.entry_price, 2),
                    score=qs.total,
                    tier=qs.tier,
                    regime=sig_ctx.get("regime"),
                    session=sig_ctx.get("session"),
                    htf_15m=sig_ctx.get("htf_15m_trend"),
                    above_vwap=sig_ctx.get("above_vwap"),
                    inside_va=sig_ctx.get("vp_inside_value_area"),
                )
                await self._signal_queue.put((symbol, [sig], df, sig_ctx, qs))

    def _build_context(self, df) -> dict:
        """Compute regime/session/HTF/volume-profile context for the latest bar."""
        from src.engine.context import add_all_context
        from src.engine.regime import detect_regime
        from src.engine.volume_profile import build_volume_profile, profile_context

        ctx: dict = {"regime": "unknown"}
        try:
            enriched = add_all_context(df)
            row = enriched.iloc[-1]
            window = enriched.tail(100)

            regime = detect_regime(window)
            ctx["regime"] = regime.value

            for col in ["session", "above_vwap", "above_prior_close",
                        "htf_5m_trend", "htf_15m_trend"]:
                if col in enriched.columns:
                    val = row.get(col)
                    ctx[col] = bool(val) if col.startswith("above") else val

            vp = build_volume_profile(window)
            ctx.update({f"vp_{k}": v for k, v in profile_context(vp, float(row["close"])).items()})
        except Exception:
            logger.debug("context_build_failed", exc_info=True)

        return ctx

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    async def _handle_signals(self) -> None:
        """Consume signals from the queue: persist to DB and evaluate with Gemini.

        For each (symbol, signals, df) batch:
        1. Persist each signal to the database.
        2. Register the signal with the TradeTracker.
        3. Fire-and-forget Gemini evaluation (async, non-blocking).
        """
        signal_repo = SignalRepository()
        factory = get_async_session_factory()

        while self._running:
            try:
                symbol, signals, df, sig_ctx, qs = await asyncio.wait_for(
                    self._signal_queue.get(), timeout=10.0
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            for signal in signals:
                # 1. Persist to DB
                db_signal = DBSignal(
                    timestamp=signal.timestamp,
                    symbol=signal.symbol,
                    signal_type=signal.signal_type.value,
                    entry_price=signal.entry_price,
                )
                async with factory() as session:
                    await signal_repo.create(session, db_signal)
                    await session.commit()

                # 2. Register with tracker for bar counting
                self.tracker.register_signal(db_signal.id)

                # 3. Fire-and-forget Gemini evaluation
                asyncio.create_task(
                    self._evaluate_and_update(db_signal.id, signal, df)
                )

            self._signal_queue.task_done()

    async def _evaluate_and_update(
        self, signal_id: int, signal, df
    ) -> None:
        """Evaluate a signal with Gemini and update the DB row.

        Runs as a fire-and-forget background task. Failures are logged
        but do not crash the pipeline.
        """
        try:
            # Extract last 10 bars for context
            recent = df.tail(10) if len(df) >= 10 else df

            result = await self.evaluator.evaluate(signal, recent)

            # Update the DB signal with Gemini results
            from src.db.repository import SignalRepository

            repo = SignalRepository()
            factory = get_async_session_factory()
            async with factory() as session:
                await repo.update_gemini_results(
                    session,
                    signal_id,
                    confidence=result.confidence_score,
                    regime_type=result.regime_type,
                    recommendation=result.trade_recommendation,
                    risks=result.key_risks,
                )
                await session.commit()

        except Exception:
            logger.exception(
                "gemini_evaluation_failed",
                signal_id=signal_id,
                signal_type=signal.signal_type.value,
            )