"""Market regime detection with transition detection.

Regime logic:
  TRENDING_UP / TRENDING_DOWN — ER > 0.10 + EMA/SMA alignment
  CHOPPY — low efficiency or mixed alignment
  TRANSITIONING — a *real* prior trend that has now been broken

Transition definition (stricter than a mere EMA cross):
  1. The FIRST half of the window trended with conviction
     (front-half ER > ER_FRONT_TREND).
  2. The current price has violated that trend — it now sits on the
     OPPOSITE side of EMA9 from the prior trend direction.
  3. No clean new trend has formed yet (full-window ER < ER_TREND).

This catches the dangerous "trend broke" zone without firing on every
intraday EMA9/SMA50 wiggle.
"""

from enum import Enum
from typing import Optional

import numpy as np
import pandas as pd

from src.engine.indicators import calc_ema, calc_sma


class MarketRegime(str, Enum):
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    CHOPPY = "choppy"
    TRANSITIONING = "transitioning"


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

ER_TREND_THRESHOLD = 0.10
"""Full-window ER above this = trending."""

ER_FRONT_TREND = 0.15
"""Front-half ER above this = the prior move was a *real* trend."""

FRONT_FRAC = 0.5
"""Fraction of the window used to judge the 'prior' trend."""


# ---------------------------------------------------------------------------
# Efficiency ratio
# ---------------------------------------------------------------------------


def efficiency_ratio_arr(closes: np.ndarray) -> float:
    """Efficiency Ratio: |net change| / |total path|.

    1.0 = perfectly smooth trend, 0.0 = pure chop.
    """
    if len(closes) < 2:
        return 0.0
    net = abs(closes[-1] - closes[0])
    path = float(np.sum(np.abs(np.diff(closes))))
    return float(net / path) if path > 0 else 0.0


def efficiency_ratio(df: pd.DataFrame) -> float:
    """ER over a DataFrame's close column (backward-compat wrapper)."""
    return efficiency_ratio_arr(df["close"].values.astype(np.float64))


# ---------------------------------------------------------------------------
# Regime detection
# ---------------------------------------------------------------------------


def detect_regime(
    df: pd.DataFrame,
    previous_regime: Optional[MarketRegime] = None,
) -> MarketRegime:
    """Classify a window of OHLCV bars into a market regime.

    Args:
        df: DataFrame with 'close' column, ≥50 bars.
        previous_regime: Optional prior regime (unused now; kept for
            API compatibility with the backtest loop).

    Returns:
        MarketRegime enum value.
    """
    closes = df["close"].values.astype(np.float64)
    n = len(closes)

    if n < 50:
        return MarketRegime.CHOPPY

    er_full = efficiency_ratio_arr(closes)
    ema9 = calc_ema(closes, 9)
    sma50 = calc_sma(closes, 50)

    if np.isnan(ema9[-1]) or np.isnan(sma50[-1]):
        return MarketRegime.CHOPPY

    last_close = float(closes[-1])
    last_ema9 = float(ema9[-1])
    last_sma50 = float(sma50[-1])

    ema_above_sma = last_ema9 > last_sma50
    price_above_ema = last_close > last_ema9
    trending_enough = er_full > ER_TREND_THRESHOLD

    # ------------------------------------------------------------------
    # TRANSITION: a real prior trend that has since been violated
    # ------------------------------------------------------------------
    if n >= 100 and not trending_enough:
        front_n = int(n * FRONT_FRAC)
        front = closes[:front_n]
        front_er = efficiency_ratio_arr(front)

        # Was the front a real trend, and in which direction?
        front_ema9 = calc_ema(front, 9)
        front_sma50 = calc_sma(front, 50)
        if front_er > ER_FRONT_TREND and not np.isnan(front_ema9[-1]) and not np.isnan(front_sma50[-1]):
            f_ema = float(front_ema9[-1])
            f_sma = float(front_sma50[-1])
            front_up = f_ema > f_sma and float(front[-1]) > f_ema
            front_down = f_ema < f_sma and float(front[-1]) < f_ema

            # Trend violated if price now sits on the OPPOSITE side of EMA9
            if front_up and not price_above_ema:
                return MarketRegime.TRANSITIONING
            if front_down and price_above_ema:
                return MarketRegime.TRANSITIONING

    # ------------------------------------------------------------------
    # Primary classification
    # ------------------------------------------------------------------
    if trending_enough and ema_above_sma and price_above_ema:
        return MarketRegime.TRENDING_UP
    if trending_enough and (not ema_above_sma) and (not price_above_ema):
        return MarketRegime.TRENDING_DOWN

    return MarketRegime.CHOPPY


# ---------------------------------------------------------------------------
# Trade permission
# ---------------------------------------------------------------------------


def should_trade(
    signal_type: str,
    regime: MarketRegime,
    regime_mode: str,
) -> bool:
    """Decide whether a signal should be accepted.

    In TRANSITIONING: breakout signals are ALWAYS blocked (the trend that
    would carry them has broken); fades are allowed (betting on reversal).
    """
    if regime_mode == "off":
        return True

    is_call = "CALL" in signal_type.upper()
    is_fade = "FADE" in signal_type.upper()
    is_breakout = "BREAKOUT" in signal_type.upper()

    if regime == MarketRegime.TRANSITIONING:
        return is_fade

    if regime_mode == "trend":
        if regime == MarketRegime.TRENDING_UP:
            return is_call
        elif regime == MarketRegime.TRENDING_DOWN:
            return not is_call
        else:
            return is_fade

    if regime_mode == "htf":
        return True

    if regime_mode == "fade-only":
        return is_fade

    if regime_mode == "breakout-only":
        return is_breakout

    return True


REGIME_MODES = {"off", "trend", "fade-only", "breakout-only", "htf"}