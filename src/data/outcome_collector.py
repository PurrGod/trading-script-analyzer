"""Attach forward-return labels to signals, in the DB and a JSONL sidecar.

This is roadmap step #1: without outcome data every factor weight is a
guess. The collector is deliberately additive — it never changes signal
behaviour, never touches scoring, and never blocks the live feed. If the DB
or the file is unavailable, the signal still fires and the collector logs a
warning.

Two write paths, both fed the same label:

- SQLite (`signal_outcomes`) for querying and the train/test split later.
- JSONL (`data/signal_outcomes.jsonl`) as an append-only, greppable sidecar
  that survives a schema mistake or a dropped table.

Detection features are immutable. Pending outcomes are advanced separately
using the original entry price and ATR with completed forward bars. A partial
window remains unresolved; a regular-hours entry never consumes after-hours
or next-day prices to finish its horizon.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from src.db.models import SignalOutcome
from src.engine.outcomes import DEFAULT_HORIZON, resolve_signal
from src.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_SIDECAR = "data/signal_outcomes.jsonl"


def build_outcome(
    *,
    symbol: str,
    signal_type: str,
    bar_ts,
    entry_price: float,
    bars: pd.DataFrame,
    entry_index: int,
    atr: float | None = None,
    horizon: int = DEFAULT_HORIZON,
    signal_id: int | None = None,
) -> SignalOutcome:
    """Compute one forward-return label and shape it as a SignalOutcome row."""
    contiguous = True
    if isinstance(bars.index, pd.DatetimeIndex):
        entry_stamp = bars.index[entry_index]
        # A same-day scalp label cannot consume tomorrow or post-close bars.
        same_day = bars.index.normalize() == entry_stamp.normalize()
        if 930 <= entry_stamp.hour * 100 + entry_stamp.minute < 1600:
            same_day &= (bars.index.hour * 100 + bars.index.minute) < 1600
        bars = bars.loc[same_day]
        entry_index = bars.index.get_loc(entry_stamp)
        expected = pd.date_range(entry_stamp + pd.Timedelta(minutes=1), periods=horizon, freq="min")
        contiguous = bars.index[entry_index+1:entry_index+1+horizon].equals(expected)
    result = resolve_signal(
        signal_type, entry_price, bars, entry_index, horizon=horizon, atr=atr
    )
    stamp = pd.Timestamp(bar_ts)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("UTC").tz_localize(None)
    return SignalOutcome(
        signal_id=signal_id,
        symbol=symbol.upper(),
        signal_type=signal_type,
        bar_ts=stamp.to_pydatetime(),
        entry_price=float(entry_price),
        horizon_bars=horizon,
        # Partial forward statistics are useful, but are not a 30-bar label.
        resolved=result.resolved and result.bars_available >= horizon and contiguous,
        bars_available=result.bars_available,
        return_bps=result.return_bps,
        return_pct=result.return_pct,
        mfe_atr=result.mfe_atr,
        mae_atr=result.mae_atr,
        mfe_price=result.mfe_price,
        mae_price=result.mae_price,
        bars_to_mfe=result.bars_to_mfe,
        bars_to_mae=result.bars_to_mae,
        target_hit=result.target_hit,
        stop_hit=result.stop_hit,
        bars_to_target=result.bars_to_target,
        bars_to_stop=result.bars_to_stop,
        exit_price=result.exit_price,
        max_close=result.max_close,
        min_close=result.min_close,
    )


def _record(row: SignalOutcome) -> dict:
    return {
        "written_at": datetime.now(timezone.utc).isoformat(),
        "symbol": row.symbol,
        "signal_type": row.signal_type,
        "bar_ts": str(row.bar_ts),
        "entry_price": row.entry_price,
        "horizon_bars": row.horizon_bars,
        "resolved": row.resolved,
        "bars_available": row.bars_available,
        "return_bps": row.return_bps,
        "return_pct": row.return_pct,
        "mfe_atr": row.mfe_atr,
        "mae_atr": row.mae_atr,
        "mfe_price": row.mfe_price,
        "mae_price": row.mae_price,
        "bars_to_mfe": row.bars_to_mfe,
        "bars_to_mae": row.bars_to_mae,
        "target_hit": row.target_hit,
        "stop_hit": row.stop_hit,
        "bars_to_target": row.bars_to_target,
        "bars_to_stop": row.bars_to_stop,
        "exit_price": row.exit_price,
        "max_close": row.max_close,
        "min_close": row.min_close,
    }


def append_sidecar(row: SignalOutcome, path: str = DEFAULT_SIDECAR) -> None:
    """Append the label to the JSONL sidecar. Best-effort; never raises."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_record(row), allow_nan=False) + "\n")
    except Exception:
        logger.warning("outcome_sidecar_write_failed")


async def collect_outcome(
    session,
    *,
    symbol: str,
    signal_type: str,
    bar_ts,
    entry_price: float,
    bars: pd.DataFrame,
    entry_index: int,
    atr: float | None = None,
    horizon: int = DEFAULT_HORIZON,
    signal_id: int | None = None,
    sidecar: str | None = DEFAULT_SIDECAR,
) -> SignalOutcome:
    """Persist one label to the DB and (optionally) the JSONL sidecar.

    Never raises into the caller: a labelling failure must not stop a signal
    from firing. Returns the row for inspection in tests.
    """
    row = build_outcome(
        symbol=symbol, signal_type=signal_type, bar_ts=bar_ts,
        entry_price=entry_price, bars=bars, entry_index=entry_index,
        atr=atr, horizon=horizon, signal_id=signal_id,
    )
    if session is not None:
        try:
            from src.db.repository import SignalOutcomeRepository

            row = await SignalOutcomeRepository().upsert(session, row)
        except Exception:
            logger.warning("outcome_db_write_failed", symbol=symbol)
    if sidecar:
        append_sidecar(row, sidecar)
    return row


async def resolve_pending_outcomes(session, *, symbol: str, bars: pd.DataFrame) -> None:
    """Advance labels without re-detecting signals or changing their features.

    Only entries still in this bar window can be resolved. Frozen detection
    price/ATR are used; no current GEX or current verdict is consulted.
    """
    from sqlalchemy import select
    from src.db.models import SignalFeature

    if bars.empty or not isinstance(bars.index, pd.DatetimeIndex):
        return
    # Never label against the still-forming minute.
    now = pd.Timestamp.now(tz="America/New_York").floor("min")
    local_index = (bars.index.tz_localize("America/New_York")
                   if bars.index.tz is None else bars.index.tz_convert("America/New_York"))
    completed = bars.loc[local_index < now]
    if completed.empty:
        return
    result = await session.execute(
        select(SignalOutcome, SignalFeature).join(
            SignalFeature,
            (SignalFeature.symbol == SignalOutcome.symbol)
            & (SignalFeature.signal_type == SignalOutcome.signal_type)
            & (SignalFeature.bar_ts == SignalOutcome.bar_ts),
        ).where(SignalOutcome.symbol == symbol.upper(), SignalOutcome.resolved.is_(False))
    )
    for outcome, feature in result.all():
        stamp = pd.Timestamp(outcome.bar_ts).tz_localize("UTC").tz_convert("America/New_York")
        if completed.index.tz is None:
            stamp = stamp.tz_localize(None)
        else:
            stamp = stamp.tz_convert(completed.index.tz)
        if stamp not in completed.index:
            continue
        ctx = feature.features_dict
        # Legacy features may already have been overwritten; do not invent
        # their original ATR/entry inputs or silently relabel them.
        if ctx.get("snapshot_version") != 2:
            continue
        anchor = stamp
        if ctx.get("outcome_window_anchor") is not None:
            anchor = pd.Timestamp(ctx["outcome_window_anchor"])
            if completed.index.tz is not None:
                anchor = anchor.tz_localize("America/New_York").tz_convert(completed.index.tz)
            if anchor < stamp:
                continue
            # An RTH entry cannot acquire an after-hours label when detection
            # occurred after its bar (notably the last minute of the session).
            local_stamp = stamp if stamp.tzinfo is None else stamp.tz_convert("America/New_York")
            local_anchor = anchor if anchor.tzinfo is None else anchor.tz_convert("America/New_York")
            if (local_anchor.date() != local_stamp.date()
                    or (930 <= local_stamp.hour*100+local_stamp.minute < 1600
                        and local_anchor.hour*100+local_anchor.minute >= 1600)):
                continue
            if anchor not in completed.index:
                continue
        await collect_outcome(
            session, symbol=outcome.symbol, signal_type=outcome.signal_type,
            bar_ts=outcome.bar_ts, entry_price=outcome.entry_price,
            bars=completed, entry_index=completed.index.get_loc(anchor),
            atr=ctx.get("outcome_atr"), horizon=outcome.horizon_bars,
        )
