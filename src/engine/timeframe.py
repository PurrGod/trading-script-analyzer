"""Higher-timeframe (HTF) trend computation WITHOUT look-ahead bias.

Resamples 1-minute OHLCV into 5-min / 15-min bars, computes trend labels
on the HTF, and forward-fills them onto the 1-min index so each 1-minute
bar knows the most recent *closed* HTF bar's trend.

Key invariant: at 1-min bar T, the HTF trend only reflects HTF bars that
CLOSED at or before T. No future information leaks across the boundary.
"""

from typing import Literal

import numpy as np
import pandas as pd

from src.engine.indicators import calc_ema, calc_sma

HTFTrend = Literal["up", "down", "flat"]


def resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample 1-min OHLCV to a higher timeframe.

    Input timestamps mark the START of a minute. Use closed="left" and
    label="right": [09:30,09:35) is first available at 09:35. A 09:35
    minute candle must not leak into an interval already labeled closed.
    Open = first, high = max, low = min, close = last,
    volume = sum over the interval.

    Args:
        df: 1-min DataFrame with columns [open, high, low, close, volume]
            and a DatetimeIndex.
        rule: pandas offset rule string — "5min", "15min", etc.

    Returns:
        Resampled OHLCV DataFrame.
    """
    result = (
        df.resample(rule, closed="left", label="right")
        .agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        })
        .dropna()
    )
    expected = int(pd.Timedelta(rule) / pd.Timedelta(minutes=1))
    counts = df["close"].resample(rule, closed="left", label="right").count()
    return result.loc[counts.reindex(result.index) == expected]


def htf_trend(
    df_1m: pd.DataFrame,
    rule: str,
    ema_len: int = 9,
    sma_len: int = 50,
) -> pd.Series:
    """Return a per-1-min-bar HTF trend label WITHOUT look-ahead.

    Algorithm:
        1. Resample to the HTF interval.
        2. Compute EMA(9) and SMA(50) on the resampled bars.
        3. At each HTF bar, if EMA9 > SMA50 AND close > EMA9 → "up";
           if EMA9 < SMA50 AND close < EMA9 → "down"; else "flat".
        4. Each HTF label is assigned TO ALL 1-min bars from that HTF
           bar's *close* timestamp forward until the next HTF bar closes.
           This is the key invariant: a 1-min bar NEVER sees the trend
           of an HTF bar that hasn't formed yet.
        5. Forward-fill into any remaining 1-min bars.

    Args:
        df_1m: 1-minute OHLCV DataFrame with DatetimeIndex.
        rule: Resample rule (e.g., "5min", "15min").
        ema_len: EMA period on the HTF (default 9).
        sma_len: SMA period on the HTF (default 50).

    Returns:
        pd.Series aligned to df_1m's index with values "up", "down",
        or "flat". Early bars (before the first HTF close) are "flat".
    """
    htf = resample_ohlcv(df_1m, rule)

    closes = htf["close"].values.astype(np.float64)
    ema = calc_ema(closes, ema_len)
    sma = calc_sma(closes, sma_len)

    labels = pd.Series("flat", index=htf.index)

    for i in range(len(htf)):
        if np.isnan(ema[i]) or np.isnan(sma[i]):
            continue
        e, s, c = float(ema[i]), float(sma[i]), float(closes[i])
        if e > s and c > e:
            labels.iloc[i] = "up"
        elif e < s and c < e:
            labels.iloc[i] = "down"

    # Align to 1-min: each HTF bar's label applies to 1-min bars from
    # its close timestamp onward.  Use reindex(…, method="ffill") so
    # that at each 1-min bar T, the HTF bar that closed most recently
    # at or before T determines the trend.
    trend_1m = labels.reindex(df_1m.index, method="ffill").fillna("flat")
    return trend_1m


def add_htf_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Add htf_5m_trend and htf_15m_trend columns to a 1-min DataFrame.

    Args:
        df: 1-minute OHLCV DataFrame.

    Returns:
        DataFrame with two new columns: htf_5m_trend, htf_15m_trend.
    """
    df = df.copy()
    df["htf_5m_trend"] = htf_trend(df, "5min")
    df["htf_15m_trend"] = htf_trend(df, "15min")
    for rule, column in (("5min", "htf_5m_ready"), ("15min", "htf_15m_ready")):
        htf = resample_ohlcv(df, rule)
        ready = pd.Series(np.arange(len(htf)) >= 49, index=htf.index)
        df[column] = ready.reindex(df.index, method="ffill").eq(True)
    return df
