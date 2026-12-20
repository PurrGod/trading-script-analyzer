"""Cumulative Volume Delta (CVD) — aggressor-side volume analysis.

Computes CVD, divergence signals, absorption zones, and delta-at-level profiles
from Databento `trades` data (EQUS.MINI schema). Designed to be backtestable on
the same 3.5-year signal set as every other context layer in this repo.

Core concepts:
  CVD               = running Σ(buy_vol − sell_vol), reset per session.
  CVD divergence    = price new extreme, CVD doesn't confirm → exhaustion.
  Delta absorption  = large │delta│ with small price move → wall capping prices.
  Delta-at-level    = signed volume per volume-profile bin → "who is at each price."

Data source:
  Databento EQUS.MINI, schema `trades`, CSV export with:
    ts_event, rtype, publisher_id, instrument_id, price, size, side, symbol
  where side ∈ {B (buyer-initiated), A (seller-initiated), N (unknown)}.
"""

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from src.engine.volume_profile import DEFAULT_BIN_SIZE
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CVD_DIVERGENCE_BARS = 20  # lookback bars for CVD extreme comparison
ABSORPTION_BARS = 10       # window for "large delta, small price move" test
ABSORPTION_PRICE_THRESHOLD_FRAC = 0.0005  # 0.05% of price = "small move"
ABSORPTION_DELTA_THRESHOLD_PCT = 90       # delta in the top 10%ile = "large"


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------


@dataclass
class DeltaProfile:
    """Volume delta profile computed at a signal bar."""

    cvd: float
    """Cumulative volume delta since session start (shares, buys−sells)."""

    cvd_5m: float
    """5-minute delta (most recent ~5 bars)."""

    cvd_divergence_bullish: bool
    """True if price made a new session LOW but CVD did NOT (exhaustion selling)."""

    cvd_divergence_bearish: bool
    """True if price made a new session HIGH but CVD did NOT (exhaustion buying)."""

    absorption_up: bool
    """Large selling delta, small price move DOWN → absorption / support wall."""

    absorption_down: bool
    """Large buying delta, small price move UP → absorption / resistance wall."""

    delta_poc: float
    """Price level with the highest NET signed delta (analogue of unsigned POC)."""

    delta_at_entry: float
    """Signed delta at the entry-bar bin of the volume profile."""

    delta_per_bin: list[float] = field(default_factory=list)
    """Signed delta per volume-profile bin (for profile overlays)."""


# ---------------------------------------------------------------------------
# CSV loader
# ---------------------------------------------------------------------------


def load_trades_csv(path: str) -> pd.DataFrame:
    """Load a Databento trades CSV into a standardised DataFrame.

    Expects Databento-trad CSV with `pretty_px` and `map_symbols` on:
      ts_event, rtype, publisher_id, instrument_id, price, size, side, symbol

    Returns:
        DataFrame indexed by tz-naive US/Eastern timestamps with columns:
        price, size, side (B/A/N), symbol.
    """
    df = pd.read_csv(path)
    df = df.rename(columns={df.columns[0]: "ts_event"})
    df["ts_event"] = pd.to_datetime(df["ts_event"], utc=True)
    df = df.set_index("ts_event").tz_convert("US/Eastern").tz_localize(None)

    # Normalise: side may be 'B', 'A', 'N' or encoded as int 0/1/2
    if df["side"].dtype == object:
        df["side"] = df["side"].str.upper().str[0]  # first char
    else:
        mapping = {1: "A", 2: "B", 0: "N"}
        df["side"] = df["side"].map(mapping).fillna("N")

    # Keep only trades (rtype=0 in trades schema, or filter for known sides)
    keep_cols = ["price", "size", "side", "symbol"]
    available = [c for c in keep_cols if c in df.columns]
    df = df[available].copy()
    df["price"] = df["price"].astype(float)
    df["size"] = df["size"].astype(float)
    return df


# ---------------------------------------------------------------------------
# CVD computation
# ---------------------------------------------------------------------------


def _session_cvd(trades: pd.DataFrame) -> pd.Series:
    """Running cumulative volume delta, reset per trading session.

    buy_vol = size where side=='B', sell_vol = size where side=='A'.
    Unknown (N) is ignored.
    """
    signed = trades["size"].copy()
    mask_buy = trades["side"] == "B"
    mask_sell = trades["side"] == "A"
    signed[mask_buy] = signed[mask_buy]
    signed[mask_sell] = -signed[mask_sell]
    signed[~(mask_buy | mask_sell)] = 0

    date = trades.index.normalize()
    return signed.groupby(date).cumsum()


def _cvd_at_index(cvd_series: pd.Series, idx: pd.DatetimeIndex, target_idx: int) -> float:
    """Return CVD value at the bar closest to target_idx's timestamp."""
    ts = idx[target_idx]
    before = cvd_series.loc[cvd_series.index <= ts]
    if len(before) == 0:
        return 0.0
    return float(before.iloc[-1])


def _delta_over_window(
    trades: pd.DataFrame, ts_start: pd.Timestamp, ts_end: pd.Timestamp,
) -> float:
    """Net signed delta in [ts_start, ts_end)."""
    w = trades.loc[(trades.index >= ts_start) & (trades.index < ts_end)]
    if w.empty:
        return 0.0
    d = 0.0
    d += float(w.loc[w["side"] == "B", "size"].sum())
    d -= float(w.loc[w["side"] == "A", "size"].sum())
    return d


# ---------------------------------------------------------------------------
# CVD divergence detection
# ---------------------------------------------------------------------------


def _detect_cvd_divergence(
    cvd_vals: np.ndarray,
    prices_lo: np.ndarray,
    prices_hi: np.ndarray,
    i: int,
    lookback: int = CVD_DIVERGENCE_BARS,
) -> tuple[bool, bool]:
    """Check if price made a new extreme but CVD did not confirm.

    Bullish divergence: price new *low* in window → CVD higher than last low.
    Bearish divergence: price new *high* in window → CVD lower than last high.

    Returns (bullish_divergence, bearish_divergence).
    """
    if i < lookback:
        return False, False

    window = slice(i - lookback, i + 1)
    cvd_w = cvd_vals[window]
    lo_w = prices_lo[window]
    hi_w = prices_hi[window]

    if len(cvd_w) < lookback:
        return False, False

    # Bullish: current low ≤ all prior lows AND CVD higher than at prior low
    lo_min_i = int(np.argmin(lo_w))
    bull = bool(
        lo_min_i == lookback  # new low is the current bar
        and cvd_w[lo_min_i] > np.min(cvd_w[:lookback])  # CVD not confirming
    )

    # Bearish: current high ≥ all prior highs AND CVD lower than at prior high
    hi_max_i = int(np.argmax(hi_w))
    bear = bool(
        hi_max_i == lookback  # new high is the current bar
        and cvd_w[hi_max_i] < np.max(cvd_w[:lookback])  # CVD not confirming
    )

    return bull, bear


# ---------------------------------------------------------------------------
# Absorption detection
# ---------------------------------------------------------------------------


def _detect_absorption(
    trades: pd.DataFrame,
    bar_idx: pd.DatetimeIndex,
    i: int,
    bar_high: np.ndarray,
    bar_low: np.ndarray,
    lookback: int = ABSORPTION_BARS,
) -> tuple[bool, bool]:
    """Detect absorption: large delta, small price move = wall.

    Absorption UP (support wall):
      Large *selling* delta in the window, but price barely moved down → buyers
      are absorbing sell pressure at this level.

    Absorption DOWN (resistance wall):
      Large *buying* delta in the window, but price barely moved up → sellers
      are absorbing buy pressure at this level.

    Returns (absorption_up, absorption_down).
    """
    if i < lookback or trades.empty:
        return False, False

    ts_end = bar_idx[i]
    ts_start = bar_idx[max(0, i - lookback)]
    w = trades.loc[(trades.index >= ts_start) & (trades.index <= ts_end)]
    if len(w) < 5:  # need enough trades for a meaningful signal
        return False, False

    sell_delta = float(w.loc[w["side"] == "A", "size"].sum()) if "A" in w["side"].values else 0.0
    buy_delta = float(w.loc[w["side"] == "B", "size"].sum()) if "B" in w["side"].values else 0.0
    total_delta = buy_delta + sell_delta

    if total_delta == 0:
        return False, False

    price_range = bar_high[i] - bar_low[max(0, i - lookback) : i + 1].min()
    if price_range <= 0:
        return False, False

    price_move_pct = price_range / bar_high[i]
    small_move = price_move_pct < ABSORPTION_PRICE_THRESHOLD_FRAC

    # Need both a large delta and a small move
    if not small_move:
        return False, False

    # Absorption up: lots of selling but price didn't fall → buyers absorbing
    abs_up = sell_delta > 0 and (sell_delta / total_delta) > 0.55

    # Absorption down: lots of buying but price didn't rise → sellers absorbing
    abs_down = buy_delta > 0 and (buy_delta / total_delta) > 0.55

    return abs_up, abs_down


# ---------------------------------------------------------------------------
# Delta-at-level (signed volume profile)
# ---------------------------------------------------------------------------


def delta_at_level(
    trades: pd.DataFrame,
    bar_idx: pd.DatetimeIndex,
    i: int,
    window_bars: int = 100,
    bin_size: float = DEFAULT_BIN_SIZE,
) -> tuple[float, float, list[float]]:
    """Compute signed volume delta per price bin in the window.

    Assigns each trade to the nearest bin and accumulates net delta per bin.
    This is a signed analogue of the unsigned volume profile — it tells you
    *who* is at each price level (buyers or sellers).

    Args:
        trades: Trade-by-trade DataFrame.
        bar_idx: DatetimeIndex of the 1-min bars (for time-alignment).
        i: Index of the current signal bar in bar_idx.
        window_bars: Number of bars to include in the profile window.
        bin_size: Price increment for binning.

    Returns:
        (delta_poc, delta_at_entry, per_bin_list)
        delta_poc — price level with max signed delta.
        delta_at_entry — signed delta at the entry-bar's close-price bin.
        per_bin_list — signed delta per bin (for profile overlays).
    """
    if trades.empty or i < window_bars:
        return 0.0, 0.0, []

    ts_end = bar_idx[i]
    ts_start = bar_idx[max(0, i - window_bars)]
    w = trades.loc[(trades.index >= ts_start) & (trades.index <= ts_end)]
    if len(w) < 10:
        return 0.0, 0.0, []

    prices = w["price"].values
    signed = w["size"].copy()
    mask_buy = (w["side"] == "B").values
    mask_sell = (w["side"] == "A").values
    signed[mask_sell] = -signed[mask_sell]
    signed[~(mask_buy | mask_sell)] = 0

    p_min = float(np.min(prices))
    p_max = float(np.max(prices))
    if p_min == p_max:
        return float(p_min), 0.0, []

    bins = np.arange(p_min, p_max + bin_size, bin_size)
    num_bins = len(bins)
    delta_bins = np.zeros(num_bins, dtype=np.float64)

    bin_idx = np.clip(((prices - p_min) / bin_size).astype(int), 0, num_bins - 1)
    for j, b in enumerate(bin_idx):
        delta_bins[b] += signed.iloc[j] if hasattr(signed, "iloc") else signed[j]

    delta_poc = float(bins[int(np.argmax(np.abs(delta_bins)))])
    delta_list = [float(v) for v in delta_bins]

    # Delta at the entry bar's close price bin
    entry_bin = int(np.clip((prices[-1] - p_min) / bin_size, 0, num_bins - 1))
    delta_at_entry_val = float(delta_bins[entry_bin]) if 0 <= entry_bin < num_bins else 0.0

    return delta_poc, delta_at_entry_val, delta_list


# ---------------------------------------------------------------------------
# All-in-one: compute DeltaProfile from trades + bar data at a signal index
# ---------------------------------------------------------------------------


def compute_delta_profile(
    trades: pd.DataFrame,
    cvd_series: pd.Series,
    bar_idx: pd.DatetimeIndex,
    bar_high: np.ndarray,
    bar_low: np.ndarray,
    i: int,
) -> DeltaProfile:
    """Compute the full delta context at a signal bar.

    Args:
        trades: Loaded trades DataFrame (from load_trades_csv).
        cvd_series: Precomputed cumulative volume delta series.
        bar_idx: 1-min bar DatetimeIndex (for time alignment).
        bar_high, bar_low: High/low arrays aligned with bar_idx.
        i: Index of the current signal bar.

    Returns:
        DeltaProfile with all delta-derived context flags.
    """
    cvd = _cvd_at_index(cvd_series, bar_idx, i)

    # 5-minute delta
    ts_start_5m = bar_idx[i] - pd.Timedelta(minutes=5)
    cvd_5m = _delta_over_window(trades, ts_start_5m, bar_idx[i])

    # CVD divergence (needs CVD history — use bar-aligned subsample)
    ts_vals = []
    cvd_vals = []
    for bi in range(max(0, i - CVD_DIVERGENCE_BARS - 5), i + 1):
        ts_vals.append(bar_idx[bi])
        cvd_vals.append(_cvd_at_index(cvd_series, bar_idx, bi))
    div_bull, div_bear = _detect_cvd_divergence(
        np.array(cvd_vals, dtype=float), bar_low[max(0, i - CVD_DIVERGENCE_BARS - 5):i + 1],
        bar_high[max(0, i - CVD_DIVERGENCE_BARS - 5):i + 1], min(CVD_DIVERGENCE_BARS + 5, i),
        lookback=min(CVD_DIVERGENCE_BARS, i),
    )

    # Absorption
    abs_up, abs_down = _detect_absorption(trades, bar_idx, i, bar_high, bar_low)

    # Delta-at-level
    delta_poc, delta_at_entry_val, delta_bins = delta_at_level(trades, bar_idx, i)

    return DeltaProfile(
        cvd=round(cvd, 0),
        cvd_5m=round(cvd_5m, 0),
        cvd_divergence_bullish=div_bull,
        cvd_divergence_bearish=div_bear,
        absorption_up=abs_up,
        absorption_down=abs_down,
        delta_poc=round(delta_poc, 2),
        delta_at_entry=round(delta_at_entry_val, 0),
        delta_per_bin=delta_bins,
    )


# ---------------------------------------------------------------------------
# Signal-ready context dict
# ---------------------------------------------------------------------------


def delta_context(profile: DeltaProfile, is_call: bool) -> dict:
    """Convert a DeltaProfile to signal-ready context flags.

    Args:
        profile: Computed DeltaProfile.
        is_call: Whether the signal is CALL direction.

    Returns:
        Dict with delta-derived flags suitable for merging into ctx.
    """
    ctx = {
        "cvd": profile.cvd,
        "cvd_5m": profile.cvd_5m,
        "cvd_trend": "up" if profile.cvd > 0 else ("down" if profile.cvd < 0 else "flat"),
    }

    # CVD divergence: bullish div → price may reverse UP → good for calls
    if profile.cvd_divergence_bullish:
        ctx["cvd_divergence"] = "bullish"
    elif profile.cvd_divergence_bearish:
        ctx["cvd_divergence"] = "bearish"
    else:
        ctx["cvd_divergence"] = "none"

    # Absorption: a wall at the current level
    if profile.absorption_up and is_call:
        ctx["absorption"] = "support"   # buyers absorbing → good for calls
    elif profile.absorption_down and not is_call:
        ctx["absorption"] = "resistance"  # sellers absorbing → good for puts
    elif profile.absorption_up or profile.absorption_down:
        ctx["absorption"] = "wall"       # wall exists, not aligned with signal
    else:
        ctx["absorption"] = "none"

    ctx["delta_poc"] = profile.delta_poc
    ctx["delta_at_entry"] = profile.delta_at_entry

    return ctx
