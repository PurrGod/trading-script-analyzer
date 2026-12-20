"""Market context computations for backtest and live analysis.

Adds session buckets, VWAP, prior-day levels, and proximity-to-level
metrics to an OHLCV DataFrame. All functions are additive — they return
a new DataFrame or modify in-place with new columns.
"""

import numpy as np
import pandas as pd

from src.engine.fast_trend import fast_trend_columns, two_min_bias_columns
from src.engine.timeframe import add_htf_columns

# ---------------------------------------------------------------------------
# Session buckets
# ---------------------------------------------------------------------------


def add_session_bucket(df: pd.DataFrame, tz: str = "US/Eastern") -> pd.DataFrame:
    """Add a 'session' column classifying each bar by time-of-day bucket.

    Buckets (inclusive of start, exclusive of end, ET):
        open:       09:30–09:45
        morning:    09:45–11:00
        lunch:      11:00–13:30
        afternoon:  13:30–15:30
        close:      15:30–16:00
        afterhours: everything else

    Args:
        df: DataFrame with a DatetimeIndex.
        tz: Timezone for session classification (default US/Eastern).

    Returns:
        DataFrame with an added 'session' string column.
    """
    # Convert to Eastern for session classification
    eastern = df.index.tz_convert(tz) if df.index.tz is not None else df.index
    hour_minute = eastern.hour * 100 + eastern.minute

    conditions = [
        (hour_minute >= 930) & (hour_minute <= 945),
        (hour_minute > 945) & (hour_minute <= 1100),
        (hour_minute > 1100) & (hour_minute <= 1330),
        (hour_minute > 1330) & (hour_minute <= 1530),
        (hour_minute > 1530) & (hour_minute <= 1600),
    ]
    choices = ["open", "morning", "lunch", "afternoon", "close"]

    df = df.copy()
    df["session"] = np.select(conditions, choices, default="afterhours")
    return df


# ---------------------------------------------------------------------------
# VWAP (Volume-Weighted Average Price) — cumulative per trading day
# ---------------------------------------------------------------------------


def add_vwap(df: pd.DataFrame) -> pd.DataFrame:
    """Add a running VWAP column, reset per trading day.

    VWAP = cumulative (typical_price × volume) / cumulative volume
    where typical_price = (high + low + close) / 3.

    The VWAP at each bar reflects all volume *up to and including* that bar
    for the same trading day.

    Args:
        df: DataFrame with 'high', 'low', 'close', 'volume' columns,
            indexed by DatetimeIndex.

    Returns:
        DataFrame with an added 'vwap' column.
    """
    df = df.copy()
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = typical * df["volume"]

    # Group by trading date
    date_series = df.index.normalize()
    cum_pv = pv.groupby(date_series).cumsum()
    cum_vol = df["volume"].groupby(date_series).cumsum()

    with np.errstate(divide="ignore", invalid="ignore"):
        df["vwap"] = cum_pv / cum_vol

    # Fill NaN (first bar of the day) with that bar's typical
    nan_mask = np.isnan(df["vwap"])
    df.loc[nan_mask, "vwap"] = typical[nan_mask]
    return df


# ---------------------------------------------------------------------------
# Prior-day levels
# ---------------------------------------------------------------------------


def add_prior_day_levels(df: pd.DataFrame) -> pd.DataFrame:
    """Add prior-day high, low, and close columns.

    Computes daily OHLC aggregates, shifts by one day, and joins
    onto the original DataFrame. The first trading day's bars will
    have NaN for all prior columns.

    Args:
        df: DataFrame with 'high', 'low', 'close' columns,
            indexed by DatetimeIndex.

    Returns:
        DataFrame with added columns: 'prior_high', 'prior_low', 'prior_close'.
    """
    df = df.copy()

    date_col = df.index.normalize()

    # Daily aggregates
    daily = df.groupby(date_col).agg(
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
    )

    # Shift to get prior day
    prior = daily.shift(1).rename(
        columns={"high": "prior_high", "low": "prior_low", "close": "prior_close"}
    )

    # Map back to each bar
    df["_date"] = date_col
    df = df.join(prior, on="_date", how="left")
    df = df.drop(columns=["_date"])

    return df


# ---------------------------------------------------------------------------
# Proximity columns (derived from prior-day levels)
# ---------------------------------------------------------------------------


def add_proximity_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Add boolean columns indicating proximity to key levels.

    Requires 'prior_high', 'prior_low', 'prior_close', 'vwap' columns
    to already exist (call add_prior_day_levels + add_vwap first).

    Adds:
        near_pdh: close within 0.5% of prior-day high
        near_pdl: close within 0.5% of prior-day low
        above_prior_close: close > prior close
        above_vwap: close > current VWAP
    """
    df = df.copy()

    if "prior_high" in df.columns:
        df["near_pdh"] = (
            df["prior_high"].notna()
            & (abs(df["close"] - df["prior_high"]) / df["prior_high"] < 0.005)
        )

    if "prior_low" in df.columns:
        df["near_pdl"] = (
            df["prior_low"].notna()
            & (abs(df["close"] - df["prior_low"]) / df["prior_low"] < 0.005)
        )

    if "prior_close" in df.columns:
        df["above_prior_close"] = (
            df["prior_close"].notna() & (df["close"] > df["prior_close"])
        )

    if "vwap" in df.columns:
        df["above_vwap"] = df["close"] > df["vwap"]

    return df


# ---------------------------------------------------------------------------
# All-in-one
# ---------------------------------------------------------------------------


def add_all_context(df: pd.DataFrame, tz: str = "US/Eastern") -> pd.DataFrame:
    """Add session, VWAP, prior-day levels, and proximity columns at once.

    Convenience function — applies add_session_bucket, add_vwap,
    add_prior_day_levels, and add_proximity_columns in the correct order.

    Args:
        df: OHLCV DataFrame with DatetimeIndex.
        tz: Timezone for session classification.

    Returns:
        DataFrame enriched with all context columns.
    """
    attrs = dict(df.attrs)
    df = add_session_bucket(df, tz=tz)
    df = add_vwap(df)
    df = add_prior_day_levels(df)
    df = add_proximity_columns(df)
    df = add_htf_columns(df)
    df = fast_trend_columns(df)
    df = two_min_bias_columns(df)
    # Joins against derived frames can clear attrs; retain source provenance.
    df.attrs = attrs
    return df
