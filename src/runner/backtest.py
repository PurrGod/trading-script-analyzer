"""Historical backtesting engine with MFE/MAE analysis and session context.

Downloads OHLCV data via yfinance with automatic chunking for 1-minute
bars (>8 days), replays bars through the signal detector, tracks maximum
favorable/adverse excursion per signal, and reports win rate broken down
by time-of-day session, VWAP position, and prior-day levels.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Tuple, Optional

import numpy as np
import pandas as pd

from src.data.history import fetch_cached
from src.db.database import get_async_session_factory, init_db
from src.db.models import Signal as DBSignal, SignalStatus, TradeOutcome, ExitReason
from src.db.repository import SignalRepository, TradeOutcomeRepository
from src.engine.context import add_all_context
from src.engine.indicators import calc_atr
from src.engine.regime import REGIME_MODES, MarketRegime, detect_regime, should_trade
from src.engine.signal_detector import SignalDetector
from src.engine.types import Signal as EngineSignal
from src.engine.scoring import QualityScore, score_signal
from src.engine.volume_profile import build_volume_profile, profile_context
from src.engine.exits import DEFAULT_EXIT, get_exit_config
from src.engine.levels import detect_levels, level_confluence
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TARGET_MULT = 1.5
STOP_MULT = 1.0
TIMEOUT_BARS = 20
WINDOW_SIZE = 100

# MFE/MAE histogram bins (ATR multiples)
MFE_BINS = [0, 0.5, 1.0, 1.5, 2.0, 3.0, float("inf")]
MFE_LABELS = ["0.0–0.5", "0.5–1.0", "1.0–1.5", "1.5–2.0", "2.0–3.0", "3.0+"]


# ---------------------------------------------------------------------------
# BacktestEngine
# ---------------------------------------------------------------------------


class BacktestEngine:
    """Replay historical OHLCV data through the ScalpMasterV3 pipeline.

    Downloads data via yfinance (auto-chunked for 1-min), replays bars
    sequentially through the signal detector, tracks MFE/MAE excursions
    and session/context metadata, and resolves outcomes with ATR-based
    targets/stops.

    Usage::

        engine = BacktestEngine(cooldown_bars=3)
        summary = await engine.run("SPY", "2026-09-01", "2026-10-01")
        print(summary)
    """

    def __init__(self, cooldown_bars: int = 1, regime_mode: str = "off",
                 exit_mode: str = "fixed",
                 interval: str = "1m", min_score: int = 0,
                 level_filter: str = "off", level_window: int = 240,
                 level_tol_atr: float = 0.5, level_min_rev_atr: float = 1.0):
        """
        Args:
            cooldown_bars: Minimum bars between same signal type.
                Set to 3–5 to avoid counting near-duplicate signals.
            regime_mode: Signal filter mode — 'off', 'trend',
                'fade-only', 'breakout-only'.  'trend' takes only
                regime-aligned signals.
            interval: Data granularity — '1m', '5m', '15m', '1h', '1d'.
                Longer intervals adjust the 20-bar hold proportionally.
            min_score: Minimum quality score 0–100. 0 = no filter.
            level_filter: Supply/demand level mode — 'off' (default, no
                level work), 'report' (tag levels for the breakdown only),
                or 'on' (keep only signals at a rejection level).
            level_window: Bars of history used to detect levels.
            level_tol_atr: Confluence tolerance, in ATR multiples.
            level_min_rev_atr: Minimum reversal (ATR) for a swing to count.
        """
        self._detector = SignalDetector()
        self._cooldown_bars = cooldown_bars
        self._regime_mode = regime_mode
        self._interval = interval
        self._min_score = min_score
        self._exit_mode = exit_mode
        self._level_filter = level_filter
        self._level_window = level_window
        self._level_tol_atr = level_tol_atr
        self._level_min_rev_atr = level_min_rev_atr
        self._filtered_by_level = 0
        self._running = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(
        self,
        symbol: str,
        start: str,
        end: str,
        silent: bool = False,
    ) -> dict:
        """Execute a backtest over the specified date range.

        Args:
            symbol: Ticker (SPY, QQQ).
            start / end: YYYY-MM-DD date strings.
            silent: Suppress per-signal log output.

        Returns:
            Dict with summary statistics (see _compute_summary).
        """
        self._running = True
        self._filtered_by_level = 0
        if self._interval != "1m" and not silent:
            logger.warning(
                "interval_semantics",
                interval=self._interval,
                msg=(
                    "Bar-count parameters (EMA(9), SMA(50), BB(20), RSI(14), "
                    "20-bar hold) span different time horizons than 1-min. "
                    "This is a different strategy — results are diagnostic only."
                ),
            )
        if not silent:
            logger.info("backtest_starting", symbol=symbol, start=start, end=end)

        await init_db()

        df = await fetch_cached(symbol, start, end, self._interval)
        if df.empty:
            if not silent:
                logger.warning("backtest_no_data", symbol=symbol)
            return self._empty_summary()

        if not silent:
            logger.info("backtest_data_loaded", symbol=symbol, bars=len(df))

        # Add market context columns
        df = add_all_context(df)

        # 5-min ATR (the corrected basis for stop/trail sizing)
        d5 = df.resample("5min").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}
        ).dropna()
        d5["atr5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
        df["atr5"] = d5["atr5"].reindex(df.index, method="ffill").bfill()

        # Replay bars
        results, mfe_mae, signal_ctx, rejected, quality = await self._replay_bars(df, symbol)
        summary = self._compute_summary(results, mfe_mae, signal_ctx, rejected, quality)

        if not silent:
            logger.info("backtest_complete", **{k: v for k, v in summary.items() if not isinstance(v, dict)})

        return summary

    # ------------------------------------------------------------------
    # Bar replay with MFE/MAE + context tracking
    # ------------------------------------------------------------------

    async def _replay_bars(
        self, df: pd.DataFrame, symbol: str
    ) -> Tuple[
        List[Tuple[DBSignal, ExitReason | None]],        # results
        Dict[int, Tuple[float, float]],                   # signal_id → (mfe, mae)
        Dict[int, dict],                                   # signal_id → context
        Dict[str, int],                                   # rejected_by_regime
        Dict[int, QualityScore],                           # signal_id → quality score
    ]:
        """Replay bars, tracking MFE/MAE and context per signal.

        Returns:
            results: list of (DBSignal, outcome_reason)
            mfe_mae: signal_id → (mfe_atr, mae_atr) in ATR multiples
            signal_ctx: signal_id → {session, above_vwap, etc.}
        """
        results: List[Tuple[DBSignal, ExitReason | None]] = []
        mfe_mae: Dict[int, Tuple[float, float]] = {}
        signal_ctx: Dict[int, dict] = {}

        pending: List[Tuple[DBSignal, float, float, float]] = []
        # (signal, entry_atr, best_favorable, worst_adverse)
        bar_count_since: Dict[int, int] = {}
        last_signal_bar: Dict[str, int] = {}  # signal_type → last bar index
        n = len(df)
        rejected_by_regime: Dict[str, int] = {}
        db_signal_quality: Dict[int, QualityScore] = {}
        filtered_by_score: list = []
        regime_cache: Dict[int, MarketRegime] = {}  # bar_index → regime

        for i in range(n):
            if not self._running:
                break

            start_idx = max(0, i - WINDOW_SIZE + 1)
            window = df.iloc[start_idx : i + 1]

            if len(window) < WINDOW_SIZE:
                continue

            # Detect signals
            row = df.iloc[i]  # current bar data for context
            raw_signals: List[EngineSignal] = self._detector.evaluate(window, symbol)

            # Regime filter
            prev = regime_cache.get(i - 50)
            regime = detect_regime(window, prev)
            regime_cache[i] = regime
            regime_filtered: List[EngineSignal] = []
            for s in raw_signals:
                keep = should_trade(s.signal_type.value, regime, self._regime_mode)
                # HTF filter (multi-timeframe alignment)
                if keep and self._regime_mode == "htf":
                    htf_trend_15m = str(row.get("htf_15m_trend", ""))
                    is_call = "CALL" in s.signal_type.value.upper()
                    if htf_trend_15m == "up" and not is_call:
                        keep = False
                    elif htf_trend_15m == "down" and is_call:
                        keep = False
                    elif htf_trend_15m == "flat":
                        keep = False  # flat = no directional edge
                if keep:
                    regime_filtered.append(s)
                else:
                    rejected_by_regime[s.signal_type.value] = rejected_by_regime.get(s.signal_type.value, 0) + 1

            # Cooldown filter (on regime-filtered signals)
            signals: List[EngineSignal] = []
            for s in regime_filtered:
                stype = s.signal_type.value
                last_bar = last_signal_bar.get(stype, -999)
                if i - last_bar >= self._cooldown_bars:
                    signals.append(s)
                    last_signal_bar[stype] = i

            # Current ATR + bar data
            atr_arr = calc_atr(
                window["high"].values, window["low"].values, window["close"].values, period=14
            )
            current_atr = float(atr_arr[-1]) if not np.isnan(atr_arr[-1]) else 0.0
            current_bar = df.iloc[i]
            current_high = float(current_bar["high"])
            current_low = float(current_bar["low"])
            current_close = float(current_bar["close"])

            # ---- Check pending signals ----
            still_pending = []
            for item in pending:
                db_signal, entry_atr, best_fav, worst_adv, exit_cfg, trail, activated = item
                sig_id = db_signal.id
                bar_count_since[sig_id] = bar_count_since.get(sig_id, 0) + 1
                is_call = "CALL" in db_signal.signal_type.upper()
                entry = db_signal.entry_price
                atr = entry_atr if entry_atr > 0 else current_atr

                # Update MFE/MAE
                if is_call:
                    best_fav = max(best_fav, current_high)
                    worst_adv = min(worst_adv, current_low)
                else:
                    best_fav = min(best_fav, current_low)
                    worst_adv = max(worst_adv, current_high)

                resolved = False
                exit_atr = (
                    float(df["atr5"].iloc[i])
                    if "atr5" in df.columns and not pd.isna(df["atr5"].iloc[i])
                    else atr
                )

                if self._exit_mode in ("regime", "tight") and exit_cfg is not None and exit_atr > 0:
                    # ---- Regime-aware trailing exit (5-min ATR basis) ----
                    dist = exit_cfg.trail_mult * exit_atr
                    act = exit_cfg.activation_mult * exit_atr
                    profit = (best_fav - entry) if is_call else (entry - best_fav)
                    if not activated and profit >= act:
                        activated = True
                    if activated:
                        ct = best_fav - dist if is_call else best_fav + dist
                        trail = max(trail, ct) if is_call else min(trail, ct)

                    if not activated:
                        stop = (entry - exit_cfg.stop_mult * exit_atr) if is_call else (entry + exit_cfg.stop_mult * exit_atr)
                        if (is_call and current_low <= stop) or (not is_call and current_high >= stop):
                            pnl = (stop - entry) if is_call else (entry - stop)
                            await self._record_outcome(db_signal, stop, pnl, ExitReason.STOP_LOSS)
                            results.append((db_signal, ExitReason.STOP_LOSS))
                            resolved = True
                    elif (is_call and current_low <= trail) or (not is_call and current_high >= trail):
                        pnl = (trail - entry) if is_call else (entry - trail)
                        reason = ExitReason.TARGET_HIT if pnl > 0 else ExitReason.STOP_LOSS
                        await self._record_outcome(db_signal, trail, pnl, reason)
                        results.append((db_signal, reason))
                        resolved = True

                    if not resolved and bar_count_since.get(sig_id, 0) >= exit_cfg.max_hold_bars:
                        pnl = current_close - entry if is_call else entry - current_close
                        await self._record_outcome(db_signal, current_close, pnl, ExitReason.TIMEOUT)
                        results.append((db_signal, ExitReason.TIMEOUT))
                        resolved = True
                else:
                    # ---- Original fixed 1.5x ATR target ----
                    if atr > 0:
                        if is_call:
                            target = entry + TARGET_MULT * atr
                            if current_high >= target:
                                await self._record_outcome(db_signal, target, target - entry, ExitReason.TARGET_HIT)
                                results.append((db_signal, ExitReason.TARGET_HIT))
                                resolved = True
                            elif not resolved:
                                stop = entry - STOP_MULT * atr
                                if current_low <= stop:
                                    await self._record_outcome(db_signal, stop, stop - entry, ExitReason.STOP_LOSS)
                                    results.append((db_signal, ExitReason.STOP_LOSS))
                                    resolved = True
                        else:
                            target = entry - TARGET_MULT * atr
                            if current_low <= target:
                                await self._record_outcome(db_signal, target, entry - target, ExitReason.TARGET_HIT)
                                results.append((db_signal, ExitReason.TARGET_HIT))
                                resolved = True
                            elif not resolved:
                                stop = entry + STOP_MULT * atr
                                if current_high >= stop:
                                    await self._record_outcome(db_signal, stop, entry - stop, ExitReason.STOP_LOSS)
                                    results.append((db_signal, ExitReason.STOP_LOSS))
                                    resolved = True

                    if not resolved and bar_count_since.get(sig_id, 0) >= TIMEOUT_BARS:
                        pnl = current_close - entry if is_call else entry - current_close
                        await self._record_outcome(db_signal, current_close, pnl, ExitReason.TIMEOUT)
                        results.append((db_signal, ExitReason.TIMEOUT))
                        resolved = True

                if resolved:
                    # Compute final MFE/MAE
                    if atr > 0:
                        if is_call:
                            mfe_val = (best_fav - entry) / atr
                            mae_val = (entry - worst_adv) / atr
                        else:
                            mfe_val = (entry - best_fav) / atr
                            mae_val = (worst_adv - entry) / atr
                    else:
                        mfe_val = mae_val = 0.0
                    mfe_mae[sig_id] = (max(mfe_val, 0), max(mae_val, 0))
                else:
                    still_pending.append((db_signal, entry_atr, best_fav, worst_adv, exit_cfg, trail, activated))

            pending = still_pending

            # ---- Supply/demand levels (opt-in: 'report' or 'on') ----
            levels = []
            level_tol = 0.0
            if signals and self._level_filter in ("on", "report"):
                atr5_i = (
                    float(df["atr5"].iloc[i])
                    if "atr5" in df.columns and not pd.isna(df["atr5"].iloc[i])
                    else current_atr
                )
                if atr5_i > 0:
                    lwin = df.iloc[max(0, i - self._level_window + 1) : i + 1]
                    levels = detect_levels(
                        lwin["high"].values, lwin["low"].values, atr5_i,
                        min_reversal_atr=self._level_min_rev_atr,
                    )
                    level_tol = self._level_tol_atr * atr5_i

            # ---- Persist new signals ----
            for eng_signal in signals:
                is_call_sig = "CALL" in eng_signal.signal_type.value.upper()
                at_level, _lv = level_confluence(
                    levels, eng_signal.entry_price, is_call_sig, level_tol
                )
                if self._level_filter == "on" and not at_level:
                    self._filtered_by_level += 1
                    continue

                db_signal = await self._persist_signal(eng_signal)

                # Init best/worst for MFE/MAE
                if is_call_sig:
                    best_fav = float(row["high"])
                    worst_adv = float(row["low"])
                else:
                    best_fav = float(row["low"])
                    worst_adv = float(row["high"])

                # Exit config: 'tight' = uniform validated config; 'regime' = adaptive (rejected)
                exit_cfg = DEFAULT_EXIT if self._exit_mode == "tight" else get_exit_config(regime.value)
                init_trail = (
                    eng_signal.entry_price - exit_cfg.stop_mult * current_atr
                    if "CALL" in eng_signal.signal_type.value.upper()
                    else eng_signal.entry_price + exit_cfg.stop_mult * current_atr
                )

                pending.append((db_signal, current_atr, best_fav, worst_adv, exit_cfg, init_trail, False))
                bar_count_since[db_signal.id] = 0

                # Capture context at signal entry
                ctx = {}
                ctx["regime"] = regime.value
                if self._level_filter in ("on", "report"):
                    ctx["at_level"] = at_level

                # Volume profile context
                vp = build_volume_profile(window)
                pctx = profile_context(vp, eng_signal.entry_price)
                ctx.update(
                    {f"vp_{k}": v for k, v in pctx.items()}
                )

                for col in ["session", "above_vwap", "above_prior_close", "near_pdh", "near_pdl", "vwap",
                            "htf_5m_trend", "htf_15m_trend"]:
                    if col in df.columns:
                        val = row.get(col)
                        ctx[col] = bool(val) if col.startswith("above") or col.startswith("near") else val
                signal_ctx[db_signal.id] = ctx

                # Compute quality score
                qs = score_signal(eng_signal.signal_type.value, ctx)
                db_signal_quality[db_signal.id] = qs

                # Min-score filter: if below threshold, resolve immediately as filtered
                if qs.total < self._min_score:
                    # Remove from pending (already persisted — mark as EXCLUDED)
                    pending.pop()  # last appended
                    bar_count_since.pop(db_signal.id, None)
                    # Tag for summary
                    filtered_by_score.append((db_signal, qs))

        # Compute MFE/MAE for signals still pending at end
        for item in pending:
            db_signal, entry_atr, best_fav, worst_adv = item[0], item[1], item[2], item[3]
            results.append((db_signal, None))
            if entry_atr > 0:
                entry = db_signal.entry_price
                if "CALL" in db_signal.signal_type.upper():
                    mfe_val = (best_fav - entry) / entry_atr
                    mae_val = (entry - worst_adv) / entry_atr
                else:
                    mfe_val = (entry - best_fav) / entry_atr
                    mae_val = (worst_adv - entry) / entry_atr
                mfe_mae[db_signal.id] = (max(mfe_val, 0), max(mae_val, 0))

        return results, mfe_mae, signal_ctx, rejected_by_regime, db_signal_quality

    # ------------------------------------------------------------------
    # Persistence helpers (same as before)
    # ------------------------------------------------------------------

    async def _persist_signal(self, signal: EngineSignal) -> DBSignal:
        factory = get_async_session_factory()
        repo = SignalRepository()
        db_signal = DBSignal(
            timestamp=signal.timestamp,
            symbol=signal.symbol,
            signal_type=signal.signal_type.value,
            entry_price=signal.entry_price,
        )
        async with factory() as session:
            await repo.create(session, db_signal)
            await session.commit()
            session.expunge(db_signal)
        return db_signal

    async def _record_outcome(
        self, db_signal: DBSignal, exit_price: float, pnl: float, reason: ExitReason
    ) -> None:
        factory = get_async_session_factory()
        signal_repo = SignalRepository()
        outcome_repo = TradeOutcomeRepository()
        new_status = (
            SignalStatus.WIN if reason == ExitReason.TARGET_HIT
            else SignalStatus.EXPIRED if reason == ExitReason.TIMEOUT
            else SignalStatus.LOSS
        )
        async with factory() as session:
            outcome = TradeOutcome(
                signal_id=db_signal.id,
                exit_price=exit_price,
                exit_timestamp=datetime.now(timezone.utc),
                pnl=round(pnl, 4),
                exit_reason=reason.value,
            )
            await outcome_repo.create(session, outcome)
            await signal_repo.update_status(session, db_signal.id, new_status)
            await session.commit()

    # ------------------------------------------------------------------
    # Summary — extended with MFE/MAE, session, and context breakdowns
    # ------------------------------------------------------------------

    def _compute_summary(
        self,
        results: List[Tuple[DBSignal, ExitReason | None]],
        mfe_mae: Dict[int, Tuple[float, float]],
        signal_ctx: Dict[int, dict],
        rejected: Dict[str, int],
        quality: Dict[int, QualityScore],
    ) -> dict:
        """Build a rich summary dict with win rate, MFE/MAE histogram,
        and context breakdowns.

        Returns:
            Dict with keys:
                symbol, start, end, total_signals, resolved, unresolved,
                wins, losses, expired, win_rate, signals_by_type,
                mfe_distribution, mae_distribution,
                by_session, by_vwap, by_prior_close, by_pdh, by_pdl
        """
        n = len(results)
        wins = sum(1 for _, r in results if r == ExitReason.TARGET_HIT)
        losses = sum(1 for _, r in results if r == ExitReason.STOP_LOSS)
        expired = sum(1 for _, r in results if r == ExitReason.TIMEOUT)
        unresolved = sum(1 for _, r in results if r is None)
        resolved = n - unresolved
        win_rate = (wins / resolved * 100) if resolved > 0 else 0.0

        # By type
        by_type: Dict[str, dict] = {}
        for s, r in results:
            by_type.setdefault(s.signal_type, {"total": 0, "wins": 0, "losses": 0, "expired": 0})
            by_type[s.signal_type]["total"] += 1
            if r == ExitReason.TARGET_HIT:
                by_type[s.signal_type]["wins"] += 1
            elif r == ExitReason.STOP_LOSS:
                by_type[s.signal_type]["losses"] += 1
            elif r == ExitReason.TIMEOUT:
                by_type[s.signal_type]["expired"] += 1

        # MFE distribution
        mfe_values = [mfe for s, _ in results for sid, (mfe, mae) in [(s.id, mfe_mae.get(s.id, (0, 0)))]]
        mfe_dist = self._histogram(mfe_values, MFE_BINS, MFE_LABELS)

        # MAE distribution
        mae_values = [mae for s, _ in results for sid, (mfe, mae) in [(s.id, mfe_mae.get(s.id, (0, 0)))]]
        mae_dist = self._histogram(mae_values, MFE_BINS, MFE_LABELS)

        avg_mfe = float(np.mean(mfe_values)) if mfe_values else 0.0
        avg_mae = float(np.mean(mae_values)) if mae_values else 0.0

        # Context breakdowns
        by_session: Dict[str, dict] = {}
        by_vwap: Dict[str, dict] = {}
        by_prior_close: Dict[str, dict] = {}
        by_regime: Dict[str, dict] = {}
        by_htf: Dict[str, dict] = {}
        by_value_area: Dict[str, dict] = {}
        by_level: Dict[str, dict] = {}

        for s, r in results:
            ctx = signal_ctx.get(s.id, {})

            # Session
            sess = ctx.get("session", "unknown")
            by_session.setdefault(sess, {"total": 0, "wins": 0})
            by_session[sess]["total"] += 1
            if r == ExitReason.TARGET_HIT:
                by_session[sess]["wins"] += 1

            # VWAP
            if "above_vwap" in ctx:
                key = "above_vwap" if ctx["above_vwap"] else "below_vwap"
                by_vwap.setdefault(key, {"total": 0, "wins": 0})
                by_vwap[key]["total"] += 1
                if r == ExitReason.TARGET_HIT:
                    by_vwap[key]["wins"] += 1

            # Prior close
            if "above_prior_close" in ctx:
                key = "above_prior" if ctx["above_prior_close"] else "below_prior"
                by_prior_close.setdefault(key, {"total": 0, "wins": 0})
                by_prior_close[key]["total"] += 1
                if r == ExitReason.TARGET_HIT:
                    by_prior_close[key]["wins"] += 1

            # Regime
            reg = ctx.get("regime", "unknown")
            by_regime.setdefault(reg, {"total": 0, "wins": 0})
            by_regime[reg]["total"] += 1
            if r == ExitReason.TARGET_HIT:
                by_regime[reg]["wins"] += 1

            # HTF
            htf_val = ctx.get("htf_15m_trend", "unknown")
            by_htf.setdefault(htf_val, {"total": 0, "wins": 0})
            by_htf[htf_val]["total"] += 1
            if r == ExitReason.TARGET_HIT:
                by_htf[htf_val]["wins"] += 1

            # Volume profile
            if ctx.get("vp_inside_value_area") is not None:
                key = "inside_va" if ctx["vp_inside_value_area"] else "outside_va"
                by_value_area.setdefault(key, {"total": 0, "wins": 0})
                by_value_area[key]["total"] += 1
                if r == ExitReason.TARGET_HIT:
                    by_value_area[key]["wins"] += 1

            # Supply/demand level confluence
            if "at_level" in ctx:
                key = "at_level" if ctx["at_level"] else "not_at_level"
                by_level.setdefault(key, {"total": 0, "wins": 0})
                by_level[key]["total"] += 1
                if r == ExitReason.TARGET_HIT:
                    by_level[key]["wins"] += 1

        return {
            "total_signals": n,
            "resolved": resolved,
            "unresolved": unresolved,
            "wins": wins,
            "losses": losses,
            "expired": expired,
            "win_rate_pct": round(win_rate, 2),
            "signals_by_type": by_type,
            "avg_mfe_atr": round(avg_mfe, 3),
            "avg_mae_atr": round(avg_mae, 3),
            "mfe_distribution": mfe_dist,
            "mae_distribution": mae_dist,
            "by_session": by_session,
            "by_vwap": by_vwap,
            "by_prior_close": by_prior_close,
            "by_regime": by_regime,
            "by_htf": by_htf,
            "by_value_area": by_value_area,
            "by_level": by_level,
            "_rejected_by_regime": rejected,
            "_filtered_by_level": self._filtered_by_level,

            # Score-band breakdown
            "_score_distribution": self._score_distribution(quality),
            "_score_bands": self._score_bands(results, quality),
        }

    @staticmethod
    def _histogram(values: List[float], bins: List[float], labels: List[str]) -> dict:
        """Build a percentage histogram."""
        if not values:
            return {lbl: 0.0 for lbl in labels}
        counts = [0] * len(labels)
        for v in values:
            for j, threshold in enumerate(bins[1:]):
                if v < threshold:
                    counts[j] += 1
                    break
            else:
                counts[-1] += 1
        total = sum(counts)
        return {lbl: round(c / total * 100, 1) for lbl, c in zip(labels, counts)} if total > 0 else {lbl: 0.0 for lbl in labels}

    @staticmethod
    def _score_distribution(quality: Dict[int, QualityScore]) -> dict:
        """Return score distribution counts across tiers."""
        bands = {"A (75-100)": 0, "B (50-74)": 0, "C (0-49)": 0}
        for qs in quality.values():
            if qs.tier == "A":
                bands["A (75-100)"] += 1
            elif qs.tier == "B":
                bands["B (50-74)"] += 1
            else:
                bands["C (0-49)"] += 1
        return bands

    @staticmethod
    def _score_bands(results, quality: Dict[int, QualityScore]) -> dict:
        """WR by tier."""
        bands: Dict[str, dict] = {}
        for s, r in results:
            qs = quality.get(s.id)
            if qs is None:
                continue
            tier = qs.tier
            bands.setdefault(tier, {"total": 0, "wins": 0})
            bands[tier]["total"] += 1
            if r == ExitReason.TARGET_HIT:
                bands[tier]["wins"] += 1
        return bands

    def _empty_summary(self) -> dict:
        return {
            "total_signals": 0,
            "resolved": 0,
            "wins": 0,
            "losses": 0,
            "expired": 0,
            "win_rate_pct": 0.0,
            "signals_by_type": {},
            "avg_mfe_atr": 0,
            "avg_mae_atr": 0,
            "mfe_distribution": {},
            "mae_distribution": {},
            "by_session": {},
            "by_vwap": {},
            "by_prior_close": {},
            "by_regime": {},
            "by_htf": {},
            "by_value_area": {},
            "by_level": {},
            "_score_bands": {},
        }