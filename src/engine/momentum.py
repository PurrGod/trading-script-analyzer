"""Rolling momentum-state detector — answers "who is in control right now?"

Detects the local structure without waiting for a full breakout signal:

  building_up    Higher lows, holding above EMA9, candle closes near highs
  building_down  Lower highs, below EMA9, candle closes near lows
  consolidation  Flat range, no directional bias
  reversal       Prior trend weakening, showing signs of flipping
  squeeze        Tight range — expansion is imminent, direction unknown

Every bar produces a state. The live feed can fire early-alert warnings
BEFORE the breakout itself fires, so you see momentum building in advance.
"""

from __future__ import annotations

import numpy as np

# ── Lookback windows ──
SWING_WINDOW = 10         # bars for local swing-high / swing-low detection
CONVICTION_WINDOW = 8     # bars for candle-close-location averaging
SQUEEZE_WINDOW = 15       # bars for range-width analysis
SQUEEZE_THRESHOLD = 0.45  # range / ATR below this → squeeze


def _swings(high: np.ndarray, low: np.ndarray, lookback: int = SWING_WINDOW):
    """Return the most recent local swing high and low from the last `lookback` bars."""
    seg = slice(-lookback, None)
    return float(high[seg].max()), float(low[seg].min())


def _conviction(open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray,
                lookback: int = CONVICTION_WINDOW) -> float:
    """Average candle 'close location' in the last `lookback` bars, signed.

    close_location = (close - low) / (high - low)  →  range [0, 1]
    Signed so that > 0.5 means strong buying conviction, < 0.5 means selling.
    """
    o = open_[-lookback:]; h = high[-lookback:]; l = low[-lookback:]; c = close[-lookback:]
    rng = h - l
    rng[rng <= 0] = 1e-9
    loc = (c - l) / rng           # raw location [0,1]
    sign = np.where(c >= o, 1.0, -1.0)  # up bar = +, down bar = -
    signed = sign * (loc - 0.5)   # turns 0.8c on an up bar into +0.3 (strong buy)
    return float(np.mean(signed))


def _squeeze(high: np.ndarray, low: np.ndarray, atr: float,
             lookback: int = SQUEEZE_WINDOW) -> bool:
    """True if the recent price range is narrow relative to ATR."""
    rng = float(high[-lookback:].max() - low[-lookback:].min())
    if not np.isfinite(atr) or atr <= 0:
        return False
    return (rng / atr) < SQUEEZE_THRESHOLD


def _rolling_high_low(high: np.ndarray, low: np.ndarray, atr: float,
                      window: int = 20):
    """Check if higher-highs/higher-lows or lower-highs/lower-lows.

    Returns "up", "down", or "flat".
    """
    if len(high) < window:
        return "flat"
    seg = slice(-window, None)
    h = high[seg]; l = low[seg]
    mid = window // 2
    h1, l1 = float(h[:mid].max()), float(l[:mid].min())
    h2, l2 = float(h[mid:].max()), float(l[mid:].min())
    if h2 > h1 + 0.3 * atr and l2 > l1 + 0.3 * atr:
        return "up"
    if h2 < h1 - 0.3 * atr and l2 < l1 - 0.3 * atr:
        return "down"
    return "flat"


def momentum_state(
    open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray,
    atr: float,
    ema9: float | None = None,
    window: int = 30,
) -> tuple[str, dict]:
    """Determine the current momentum state from recent OHLC bars.

    Args:
        open_/high/low/close: Price arrays (chronological, newest last).
        atr: Current ATR value.
        ema9: Current EMA(9) — market-fair-value anchor.
        window: Lookback for higher-high/higher-low detection.

    Returns:
        (state_label, detail_dict)
        state_label: "building_up" | "building_down" | "consolidation" |
                      "reversal_up" | "reversal_down"
    """
    n = len(close)
    if n < window:
        return "consolidation", {"reason": "too few bars"}
    hh_ww = 30
    price = close[-1]
    if ema9 is not None and np.isfinite(ema9):
        above_ema = price > ema9
    else:
        above_ema = price > float(np.mean(close[-hh_ww:]))

    sw_hi, sw_lo = _swings(high, low, window)
    sw_hi2, sw_lo2 = _swings(high, low, hh_ww)
    higher_highs = sw_hi2 > sw_hi and sw_hi > sw_lo
    higher_lows = sw_lo2 > sw_lo and sw_lo > sw_lo * 0.5
    lower_highs = sw_hi2 < sw_hi
    lower_lows = sw_lo2 < sw_lo

    hhll = _rolling_high_low(high, low, atr, window)
    conv = _conviction(open_, high, low, close, CONVICTION_WINDOW)
    squeezed = _squeeze(high, low, atr)

    detail = {
        "swing_high": round(sw_hi, 2),
        "swing_low": round(sw_lo, 2),
        "swing_high_older": round(sw_hi2, 2),
        "swing_low_older": round(sw_lo2, 2),
        "conviction": round(conv, 3),
        "above_ema": above_ema,
        "squeeze": squeezed,
        "hhll": hhll,
    }

    # ── State machine ──
    if squeezed:
        return "consolidation_squeeze", detail
    if hhll == "up" and above_ema and conv > 0.15:
        return "building_up", detail
    if hhll == "down" and not above_ema and conv < -0.15:
        return "building_down", detail
    if hhll == "flat":
        return "consolidation", detail
    if hhll == "up" and (not above_ema or conv < 0):
        return "reversal_up_weak", detail
    if hhll == "down" and (above_ema or conv > 0):
        return "reversal_down_weak", detail
    return "consolidation", detail