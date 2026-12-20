"""Causal price-boundary events. No compression, RSI or gamma requirements.

These are prespecified pattern definitions, not demonstrated trading edges.
All clocks are exchange time; callers may pass forming/future bars, which are
excluded before evaluating. A retest retains the original breakout boundary.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.engine.types import Signal, SignalType

LOOKBACK = 20
RETEST_BARS = 5
RETEST_TOLERANCE_ATR = 0.1


def market_clock(value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("missing decision clock")
    return (stamp.tz_localize("America/New_York") if stamp.tzinfo is None
            else stamp.tz_convert("America/New_York"))


def completed_bars(bars, as_of):
    """Return sorted, unique, completed bars in ET. Never infer missing minutes."""
    if bars is None or not isinstance(bars.index, pd.DatetimeIndex):
        return pd.DataFrame()
    if bars.index.has_duplicates or not bars.index.is_monotonic_increasing:
        return pd.DataFrame()
    out = bars.copy()
    out.index = (out.index.tz_localize("America/New_York") if out.index.tz is None
                 else out.index.tz_convert("America/New_York"))
    return out.loc[out.index + pd.Timedelta(minutes=1) <= market_clock(as_of)]


def post_trigger_state(bars, *, trigger_bar, as_of, stop, direction,
                       include_observed_forming=False):
    """A recovered price cannot revive a setup whose stop was already touched.

    Includes observed extremes on a forming *subsequent* bar, never extremes
    from before the confirming close or future bars. This is entry validity,
    not a new close-only stop or an automatic position-management service.
    """
    if bars.index.has_duplicates or not bars.index.is_monotonic_increasing:
        return {"entry_path_contiguous": False}
    frame = bars.copy()
    frame.index = (frame.index.tz_localize("America/New_York") if frame.index.tz is None
                   else frame.index.tz_convert("America/New_York"))
    origin, clock = market_clock(trigger_bar), market_clock(as_of)
    available = (frame.index <= clock if include_observed_forming else
                 frame.index + pd.Timedelta(minutes=1) <= clock)
    window = frame.loc[(frame.index >= origin) & available]
    if window.empty or not (
            window.index[1:]-window.index[:-1] == pd.Timedelta(minutes=1)).all():
        return {"entry_path_contiguous": False}
    following = window.loc[window.index > origin]
    if following.empty:
        return {"entry_path_contiguous": True, "entry_path_stop_lost": False}
    extremes = following["low" if direction == "up" else "high"].to_numpy(dtype=float)
    if not np.isfinite(extremes).all() or (extremes <= 0).any():
        return {"entry_path_contiguous": False}
    lost = False
    if isinstance(stop, int | float) and np.isfinite(stop):
        lost = bool((extremes <= stop).any() if direction == "up" else (extremes >= stop).any())
    return {"entry_path_contiguous": True, "entry_path_stop_lost": lost}


def _break_at(bars, index, lookback):
    """First boundary-crossing close, not each new high in an existing run."""
    if index < lookback + 1:
        return None
    prior = bars.iloc[index-lookback:index]
    previous = bars.iloc[index-lookback-1:index-1]
    row, prev = bars.iloc[index], bars.iloc[index-1]
    upper, lower = float(prior.high.max()), float(prior.low.min())
    if (row.close > upper and row.close > row.open
            and prev.close <= previous.high.max()):
        return "up", upper
    if (row.close < lower and row.close < row.open
            and prev.close >= previous.low.min()):
        return "down", lower
    return None


def detect_price_setups(bars, symbol, *, as_of, atr=None, lookback=LOOKBACK,
                        retest_bars=RETEST_BARS):
    """Events on the last supplied completed minute; the entry engine checks age.

    Break: first close beyond the preceding 20-bar high/low. Retest: within
    five minutes of a first break, price pulls back toward its frozen boundary,
    closes never lose it, then closes beyond the previous candle high/low.
    Retests require an available ATR; no fixed-dollar substitute is invented.
    """
    if lookback < 2 or retest_bars < 2:
        raise ValueError("invalid pattern lookback")
    closed = completed_bars(bars, as_of)
    if closed.empty or not {"open", "high", "low", "close", "volume"} <= set(closed):
        return []
    # Patterns cannot stitch yesterday or a feed gap into today's boundary.
    closed = closed.loc[closed.index.normalize() == closed.index[-1].normalize()]
    recent = closed.tail(lookback + retest_bars + 2)
    if len(recent) < lookback + 2:
        return []
    if not (recent.index[1:] - recent.index[:-1] == pd.Timedelta(minutes=1)).all():
        return []
    values = recent[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    if (not np.isfinite(values).all() or (values[:, :4] <= 0).any()
            or (values[:, 4] < 0).any()
            or (recent.high < recent[["open", "close", "low"]].max(axis=1)).any()
            or (recent.low > recent[["open", "close", "high"]].min(axis=1)).any()):
        return []
    if recent.volume.iloc[-1] <= 0 or recent.volume.iloc[-21:-1].sum() <= 0:
        return []
    end = len(recent) - 1
    found = _break_at(recent, end, lookback)
    kind, origin = "price_range_breakout", end
    # Prefer a valid frozen-boundary retest over a coincident new rolling high.
    if isinstance(atr, int | float) and not isinstance(atr, bool) and np.isfinite(atr) and atr > 0:
        for index in range(end-2, max(lookback, end-retest_bars)-1, -1):
            original = _break_at(recent, index, lookback)
            if original is None:
                continue
            direction, level = original
            pullback = recent.iloc[index+1:end]
            held = recent.iloc[index+1:end+1]
            row, prev = recent.iloc[end], recent.iloc[end-1]
            if direction == "up":
                valid = (bool((held.close > level).all())
                         and pullback.low.min() <= level + RETEST_TOLERANCE_ATR * atr
                         and bool((pullback.close < recent.close.shift(1).iloc[index+1:end]).any())
                         and row.close > prev.high and row.close > row.open)
            else:
                valid = (bool((held.close < level).all())
                         and pullback.high.max() >= level - RETEST_TOLERANCE_ATR * atr
                         and bool((pullback.close > recent.close.shift(1).iloc[index+1:end]).any())
                         and row.close < prev.low and row.close < row.open)
            if valid:
                found, origin, kind = original, index, "price_pullback_continuation"
                break
    if found is None:
        return []
    direction, level = found
    call = direction == "up"
    name = ("CALL_" if call else "PUT_") + (
        "PRICE_BREAKOUT" if kind == "price_range_breakout" else "PULLBACK_CONTINUATION")
    volume_average = float(recent.volume.iloc[-21:-1].mean())
    volume_ratio = float(recent.volume.iloc[-1] / volume_average) if volume_average > 0 else None
    stamp = recent.index[-1]
    snapshot = {
        "setup_kind": kind, "direction": direction, "boundary": level,
        "break_bar_ts": recent.index[origin].isoformat(),
        "confirmed_at": (stamp + pd.Timedelta(minutes=1)).isoformat(),
        "closed_bar_guard": True, "lookback": lookback, "retest_bars": retest_bars,
        "retest_tolerance_atr": RETEST_TOLERANCE_ATR,
        "event_id": f"{symbol.upper()}:{name}:{recent.index[origin].isoformat()}",
        "volume_ratio": volume_ratio,
        "high_volume": volume_ratio > 1.5 if volume_ratio is not None else None,
    }
    return [Signal(symbol=symbol.upper(), timestamp=stamp.tz_convert("UTC").to_pydatetime(),
                   signal_type=SignalType(name), entry_price=float(recent.close.iloc[-1]),
                   indicator_snapshot=snapshot)]
