"""Full volume profile — POC, VAH/VAL, HVN/LVN, path-clear analysis.

Extends the existing POC calculation with value-area detection, high/low
volume node identification, and directional path-clear signals.

Key concepts:
  POC (Point of Control)     — price with the highest traded volume (magnet)
  VAH/VAL (Value Area edges) — prices bounding 70% of total volume (S/R)
  HVN (High-Volume Node)     — local volume peaks → price stalls → battleground
  LVN (Low-Volume Node)      — local volume troughs → price accelerates → alley
"""

from dataclasses import dataclass, field
from typing import List

import numpy as np
import pandas as pd

from src.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_BIN_SIZE = 0.25
DEFAULT_VALUE_AREA_PCT = 0.70
HVN_MULTIPLIER = 1.5  # bin volume must exceed 1.5× mean to be an HVN
LVN_MULTIPLIER = 0.3  # bin volume must be below 0.3× mean to be an LVN


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------


@dataclass
class VolumeProfile:
    """Complete volume profile for a window of bars."""

    poc: float
    """Point of Control — price with the highest total volume."""

    vah: float
    """Value Area High — upper bound of VALUE_AREA_PCT% volume."""

    val: float
    """Value Area Low — lower bound of VALUE_AREA_PCT% volume."""

    hvn_levels: List[float] = field(default_factory=list)
    """High-Volume Node prices (volume > HVN_MULTIPLIER × mean)."""

    lvn_levels: List[float] = field(default_factory=list)
    """Low-Volume Node prices (volume < LVN_MULTIPLIER × mean)."""

    profile: np.ndarray = field(default_factory=lambda: np.array([]))
    """Volume per bin (len = number of bins)."""

    bins: np.ndarray = field(default_factory=lambda: np.array([]))
    """Bin edge array."""


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


def build_volume_profile(
    df: pd.DataFrame,
    bin_size: float = DEFAULT_BIN_SIZE,
    value_area_pct: float = DEFAULT_VALUE_AREA_PCT,
) -> VolumeProfile:
    """Compute the full volume profile from a window of OHLCV bars.

    Volume is distributed across the full high-low range of each bar
    (matching the Metrix POC algorithm).

    Args:
        df: DataFrame with 'high', 'low', 'volume' columns.
        bin_size: Price increment for bins (default 0.25).
        value_area_pct: Fraction of volume for VAH/VAL (default 0.70).

    Returns:
        VolumeProfile with poc, vah, val, hvn_levels, lvn_levels,
        profile array, and bins array.
    """
    high = df["high"].values.astype(np.float64)
    low = df["low"].values.astype(np.float64)
    volume = df["volume"].values.astype(np.float64)
    n = len(high)

    price_min = np.min(low)
    price_max = np.max(high)

    # Edge case — uniform price
    if price_min == price_max:
        return VolumeProfile(
            poc=float(price_min),
            vah=float(price_min),
            val=float(price_min),
        )

    eps = bin_size * 0.001
    bins = np.arange(price_min, price_max + bin_size + eps, bin_size)
    num_bins = len(bins)

    # Distribute volume across each bar's high-low range
    vol_profile = np.zeros(num_bins, dtype=np.float64)
    bin_offset = int(np.floor(price_min / bin_size))

    for i in range(n):
        start_bin = int(np.floor(low[i] / bin_size))
        end_bin = int(np.floor(high[i] / bin_size))
        span = max(1, end_bin - start_bin + 1)
        vol_per_bin = volume[i] / span
        for b in range(start_bin, end_bin + 1):
            idx = b - bin_offset
            if 0 <= idx < num_bins:
                vol_profile[idx] += vol_per_bin

    total_vol = vol_profile.sum()
    if total_vol == 0:
        return VolumeProfile(
            poc=float(np.median(df["close"].values)),
            vah=float(price_max),
            val=float(price_min),
        )

    # POC = midpoint of max-volume bin
    poc_idx = int(np.argmax(vol_profile))
    poc = float((bins[poc_idx] + bins[min(poc_idx + 1, num_bins - 1)]) / 2.0)

    # Value Area: find the tightest band containing value_area_pct of volume
    vah, val = _compute_value_area(vol_profile, bins, total_vol, value_area_pct)

    # HVN / LVN detection
    mean_vol = total_vol / num_bins
    hvn_levels: List[float] = []
    lvn_levels: List[float] = []

    for i in range(num_bins):
        if vol_profile[i] > 0:
            center = float((bins[i] + bins[min(i + 1, num_bins - 1)]) / 2.0)
            if vol_profile[i] > HVN_MULTIPLIER * mean_vol:
                hvn_levels.append(center)
            elif vol_profile[i] < LVN_MULTIPLIER * mean_vol:
                lvn_levels.append(center)

    logger.debug(
        "volume_profile_built",
        poc=round(poc, 2),
        vah=round(vah, 2),
        val=round(val, 2),
        hvn_count=len(hvn_levels),
        lvn_count=len(lvn_levels),
        num_bins=num_bins,
    )

    return VolumeProfile(
        poc=poc,
        vah=vah,
        val=val,
        hvn_levels=sorted(set(hvn_levels)),
        lvn_levels=sorted(set(lvn_levels)),
        profile=vol_profile,
        bins=bins,
    )


# ---------------------------------------------------------------------------
# Value Area computation
# ---------------------------------------------------------------------------


def _compute_value_area(
    profile: np.ndarray,
    bins: np.ndarray,
    total_volume: float,
    pct: float,
) -> tuple[float, float]:
    """Find the tightest price band containing `pct` of total volume.

    Uses a sliding-window approach: start at the POC, expand outward
    (alternating up/down) until the enclosed volume reaches the target.

    Args:
        profile: Volume per bin.
        bins: Bin edge array.
        total_volume: Sum of all volumes.
        pct: Target % (0–1).

    Returns:
        (vah, val) — upper and lower values of the value area.
    """
    target_vol = total_volume * pct

    # Sort bins by volume descending → start coverage from highest-volume bins
    order = np.argsort(profile)[::-1]  # descending
    cum_vol = 0.0
    covered = np.zeros(len(profile), dtype=bool)

    for idx in order:
        if profile[idx] == 0:
            continue
        covered[idx] = True
        cum_vol += profile[idx]
        if cum_vol >= target_vol:
            break

    # Find min/max of covered bins
    covered_bins = np.where(covered)[0]
    if len(covered_bins) == 0:
        return float(bins[-1]), float(bins[0])

    lo_idx = covered_bins[0]
    hi_idx = covered_bins[-1]
    val = float(bins[lo_idx])
    vah = float(bins[min(hi_idx + 1, len(bins) - 1)])
    return vah, val


# ---------------------------------------------------------------------------
# Context flags for signals
# ---------------------------------------------------------------------------


def profile_context(profile: VolumeProfile, price: float) -> dict:
    """Compute signal-ready context flags from a VolumeProfile and current price.

    Args:
        profile: Pre-computed VolumeProfile for the window.
        price: Current close price (the signal bar's close).

    Returns:
        Dict with keys:
          inside_value_area: bool
          distance_to_vah / distance_to_val: float (absolute dollars)
          near_hvn: bool (price within 0.5×bin_size of an HVN)
          near_lvn: bool
          near_poc: bool (within one bin of POC)
          path_clear_up / path_clear_down: bool
    """
    ctx = {
        "inside_value_area": profile.val <= price <= profile.vah,
        "distance_to_vah": round(abs(price - profile.vah), 4),
        "distance_to_val": round(abs(price - profile.val), 4),
        "distance_to_poc": round(abs(price - profile.poc), 4),
    }

    # Near-HVN / near-LVN
    threshold = DEFAULT_BIN_SIZE * 1.5
    ctx["near_hvn"] = any(abs(price - h) < threshold for h in profile.hvn_levels) if profile.hvn_levels else False
    ctx["near_lvn"] = any(abs(price - l) < threshold for l in profile.lvn_levels) if profile.lvn_levels else False
    ctx["near_poc"] = abs(price - profile.poc) < DEFAULT_BIN_SIZE

    # Path clear: is there an LVN (thin zone) between price and the VAH/VAL edge?
    ctx["path_clear_up"] = _path_clear(price, profile.vah, profile.lvn_levels)
    ctx["path_clear_down"] = _path_clear(profile.val, price, profile.lvn_levels)

    return ctx


def _path_clear(lo: float, hi: float, lvn_levels: List[float]) -> bool:
    """True if any LVN lies in the (lo, hi) range → clear path."""
    if not lvn_levels or lo >= hi:
        return False
    return any(lo < lv < hi for lv in lvn_levels)