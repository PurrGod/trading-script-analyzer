"""Bar helpers: ET normalisation, closed 5m candles, EMAs and the regular session."""

from __future__ import annotations

import pandas as pd

ET = "America/New_York"


def to_et(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d.columns = [str(c).lower() for c in d.columns]
    idx = pd.DatetimeIndex(d.index)
    d.index = idx.tz_localize(ET) if idx.tz is None else idx.tz_convert(ET)
    if "volume" not in d.columns:
        d["volume"] = 0.0
    return d.sort_index()


def closed_5m(df_1m: pd.DataFrame, now: pd.Timestamp) -> pd.DataFrame:
    """5m candles built from 1m bars, keeping only candles fully closed by `now`."""
    d = to_et(df_1m)
    agg = (
        d.resample("5min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["close"])
    )
    return agg[agg.index + pd.Timedelta(minutes=5) <= now]


def add_emas(df5: pd.DataFrame) -> pd.DataFrame:
    d = df5.copy()
    d["ema9"] = d["close"].ewm(span=9, adjust=False).mean()
    d["ema21"] = d["close"].ewm(span=21, adjust=False).mean()
    return d


def rth_only(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    minutes = df.index.hour * 60 + df.index.minute
    return df[(minutes >= 9 * 60 + 30) & (minutes < 16 * 60)]
