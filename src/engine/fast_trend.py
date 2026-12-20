"""Fast intraday trend state for signal alignment.

Replaces the 100-bar efficiency-ratio regime as the ALIGNMENT source. The
regime needs EMA9 vs SMA50 and net travel across a whole 100-minute window, so
it cannot name a trend until the move is largely over, and it flickers when the
ER sits near its threshold (on 2026-11-20 it first said trending_down at 10:42
at 629.30, 12.96 points after the 10:00 turn, then flipped 6 times in 18
minutes).

This state is deliberately at the trigger's own timescale:

    down  = EMA5 < EMA9 < EMA21  AND  MACD histogram < 0
    up    = EMA5 > EMA9 > EMA21  AND  MACD histogram > 0
    flat  = anything else

`fast_trend_run` is how many consecutive bars the state has held, so the caller
can require persistence and avoid single-bar flicker. This says a trend has
STARTED and is still running; it makes no forecast.

Scope and KNOWN LIMITATIONS (measured 2026-11-20, QQQ):
- It is a lagged transform of the same closes, so it carries no edge over price
  alone (measured lift ~1.0). Its job is to keep the card consistent with the
  price trigger, not to predict.
- It is NOT a filter. A sign rule cannot separate chop from trend: a pure sine
  of any amplitude (0.2 to 3.0 points) produces 'up' and 'down' labels, because
  the EMAs merely order themselves each half-cycle. On 2026-11-20 RTH it read
  down 182 bars, flat 140, up 68 - including 68 'up' bars on a -27 point day.
- An ATR-scaled separation filter does not fix this: separation saturates near
  0.66 ATR for every amplitude tested (10:14 on 2026-11-20 measured 0.85 ATR).
- What actually selects is the price trigger itself, plus volume and room to
  the next gamma level. Use this state for labelling, never as the filter.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# Bars the state must hold before a caller should treat it as a trend.
MIN_RUN = 2


def fast_trend_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Add fast_trend ('up'/'down'/'flat') and fast_trend_run (int) columns."""
    df = df.copy()
    close = df["close"].astype(float)
    e5 = close.ewm(span=5, adjust=False).mean()
    e9 = close.ewm(span=9, adjust=False).mean()
    e21 = close.ewm(span=21, adjust=False).mean()
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()

    down = (e5 < e9) & (e9 < e21) & (hist < 0)
    up = (e5 > e9) & (e9 > e21) & (hist > 0)
    state = np.where(down.to_numpy(), "down", np.where(up.to_numpy(), "up", "flat"))

    run = np.zeros(len(state), dtype=int)
    for i in range(len(state)):
        run[i] = run[i - 1] + 1 if i and state[i] == state[i - 1] else 1
    df["fast_trend"] = state
    df["fast_trend_run"] = run
    # A flat bar carries no direction; report run 0 so callers cannot read it
    # as a long-held trend.
    df.loc[df["fast_trend"] == "flat", "fast_trend_run"] = 0
    return df


def two_min_bias_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Add tf2_bias / tf2_macd / tf2_close_vs_e21 aligned to 1-min bars.

    Higher-timeframe confirmation that still catches a turn. On 2026-11-20 at
    10:14 the 2-min EMA9/21 CROSS had NOT happened (an EMA21 needs ~20 bars,
    ~40 minutes, to turn), but price was already below the 2-min EMA21 and the
    2-min MACD histogram was already negative. So this uses those two, not the
    cross.

    Only COMPLETED 2-min bars are used: a bar labelled L closes at L+2min, so
    it is applied to 1-min bars from L+2min onward (no lookahead).
    """
    out = df.copy()
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    if "volume" in df.columns:
        agg["volume"] = "sum"
    t = df.resample("2min").agg(agg).dropna()
    if t.empty:
        out["tf2_bias"] = None
        out["tf2_macd"] = None
        out["tf2_close_vs_e21"] = None
        return out
    close = t["close"].astype(float)
    e21 = close.ewm(span=21, adjust=False).mean()
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()
    below = close < e21
    bias = np.where(below & (hist < 0), "down",
                    np.where((~below) & (hist > 0), "up", "flat"))
    closed_at = t.index + pd.Timedelta(minutes=2)
    idx = np.searchsorted(closed_at.values, df.index.values, side="right") - 1

    def take(values):
        return [values[i] if i >= 0 else None for i in idx]

    out["tf2_bias"] = take(list(bias))
    out["tf2_macd"] = take(list(hist.to_numpy()))
    out["tf2_close_vs_e21"] = take(list((close - e21).to_numpy()))
    return out


def tf2_agrees(bias: str | None, direction: str) -> bool | None:
    """None when the 2-min frame is unavailable (caller decides), else bool."""
    if bias is None:
        return None
    return bias == direction


def agrees(state: str | None, run: int | None, direction: str,
           min_run: int = MIN_RUN) -> bool:
    """True when the fast state matches `direction` and has held long enough."""
    if state != direction:
        return False
    try:
        return int(run) >= min_run
    except (TypeError, ValueError):
        return False
