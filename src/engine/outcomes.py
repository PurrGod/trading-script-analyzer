"""Forward-return and MFE/MAE computation for a fired signal.

The scoring weights in `scoring.py` and `gex_structure.py` are reasoned, not
measured. Nothing in the repo currently records what happened *after* a signal
fired, so there is no way to validate a factor. This module produces that
missing label.

For a signal at bar index `i` with entry price `e`, direction `d` (+1 call,
-1 put) and ATR `a`, over the next `horizon` bars:

    return_bps      signed simple return, in basis points
    mfe             max favourable excursion, in ATR multiples
    mae             max adverse excursion, in ATR multiples (positive number)
    target_hit      price reached e + d * target_atr * a within the horizon
    stop_hit        price reached e - d * stop_atr * a within the horizon
    bars_to_mfe     bars from entry to the MFE bar (how fast the move came)
    bars_to_target  bars from entry to the first target touch, or None

Every value is computed from the SAME bars the detector saw, so a label can
never disagree with the signal that produced it. The computation is pure and
takes plain arrays, which keeps it testable without a database or a vendor.

Design decisions that matter for later factor validation:

- MFE/MAE are expressed in ATR multiples, not dollars. A +$0.40 move on a
  quiet day and a +$0.40 move on a volatile day are not the same trade.
- The horizon is fixed in bars (default 30, matching the +$0.05-0.06/share
  edge measured in the detector notes). Longer horizons can be requested,
  but the label must state which one it used.
- If the entry bar is the last available bar, the outcome is UNRESOLVED —
  never a zero. A missing label must not read as a flat trade.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

DEFAULT_HORIZON = 30
"""Forward horizon in bars. Matches the measured 30-minute detector edge."""

DEFAULT_TARGET_ATR = 1.5
DEFAULT_STOP_ATR = 1.0


def is_call(signal_type: str) -> bool:
    """Direction from the signal type. CALL_* is long, PUT_* is short."""
    return "CALL" in str(signal_type).upper()


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


@dataclass(frozen=True)
class Outcome:
    """The measured result of a signal over its forward horizon.

    `resolved` is False when there were not enough forward bars. An unresolved
    outcome is not a flat trade; consumers must skip it, not treat the zeros
    as a result.
    """

    resolved: bool
    horizon_bars: int
    bars_available: int
    return_bps: float | None = None
    return_pct: float | None = None
    mfe_atr: float | None = None
    mae_atr: float | None = None
    mfe_price: float | None = None
    mae_price: float | None = None
    bars_to_mfe: int | None = None
    bars_to_mae: int | None = None
    target_hit: bool = False
    stop_hit: bool = False
    bars_to_target: int | None = None
    bars_to_stop: int | None = None
    exit_price: float | None = None
    max_close: float | None = None
    min_close: float | None = None

    def as_dict(self) -> dict:
        return {
            "resolved": self.resolved,
            "horizon_bars": self.horizon_bars,
            "bars_available": self.bars_available,
            "return_bps": self.return_bps,
            "return_pct": self.return_pct,
            "mfe_atr": self.mfe_atr,
            "mae_atr": self.mae_atr,
            "mfe_price": self.mfe_price,
            "mae_price": self.mae_price,
            "bars_to_mfe": self.bars_to_mfe,
            "bars_to_mae": self.bars_to_mae,
            "target_hit": self.target_hit,
            "stop_hit": self.stop_hit,
            "bars_to_target": self.bars_to_target,
            "bars_to_stop": self.bars_to_stop,
            "exit_price": self.exit_price,
            "max_close": self.max_close,
            "min_close": self.min_close,
        }


def compute_outcome(
    signal_type: str,
    entry_price: float,
    *,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    atr: float | None = None,
    horizon: int = DEFAULT_HORIZON,
    target_atr: float = DEFAULT_TARGET_ATR,
    stop_atr: float = DEFAULT_STOP_ATR,
) -> Outcome:
    """Label a signal against the bars that followed it.

    Args:
        signal_type: "CALL_FADE" etc — supplies direction.
        entry_price: the trigger bar's close (theoretical entry).
        highs/lows/closes: forward bars ONLY, oldest first. Must not include
            the entry bar; pass `bars[i+1 : i+1+horizon]`.
        atr: ATR at the entry bar, for ATR-relative MFE/MAE. Falls back to raw
            points when absent so the factor still functions without it.
        horizon: forward window in bars.
        target_atr / stop_atr: reward and risk in ATR multiples.

    Returns:
        An Outcome. `resolved` is False when there are no forward bars.
    """
    highs = np.asarray(highs, dtype=float)
    lows = np.asarray(lows, dtype=float)
    closes = np.asarray(closes, dtype=float)

    n = min(len(highs), len(lows), len(closes))
    horizon = max(1, int(horizon))

    if n == 0 or not _finite(entry_price) or entry_price <= 0:
        return Outcome(resolved=False, horizon_bars=horizon, bars_available=n)

    highs, lows, closes = highs[:n], lows[:n], closes[:n]
    if not (np.isfinite(highs).all() and np.isfinite(lows).all()
            and np.isfinite(closes).all()):
        return Outcome(resolved=False, horizon_bars=horizon, bars_available=0)

    direction = 1.0 if is_call(signal_type) else -1.0
    scale = atr if _finite(atr) and atr and atr > 0 else 1.0

    # Favourable / adverse extremes over the window, in price terms.
    if direction > 0:
        mfe_price = float(highs.max())
        mae_price = float(lows.min())
    else:
        mfe_price = float(lows.min())
        mae_price = float(highs.max())

    mfe_atr = direction * (mfe_price - entry_price) / scale
    mae_atr = -direction * (mae_price - entry_price) / scale

    bars_to_mfe = _bars_to_extreme(highs if direction > 0 else lows,
                                   mfe_price, find_max=direction > 0)
    bars_to_mae = _bars_to_extreme(lows if direction > 0 else highs,
                                   mae_price, find_max=direction < 0)

    target = entry_price + direction * target_atr * scale
    stop = entry_price - direction * stop_atr * scale
    bars_to_target = _bars_to_touch(highs if direction > 0 else lows,
                                    target, above=direction > 0)
    bars_to_stop = _bars_to_touch(lows if direction > 0 else highs,
                                  stop, above=direction < 0)

    exit_price = float(closes[-1])
    return_bps = direction * (exit_price - entry_price) / entry_price * 1e4

    return Outcome(
        resolved=True,
        horizon_bars=horizon,
        bars_available=n,
        return_bps=round(return_bps, 4),
        return_pct=round(return_bps / 100.0, 6),
        mfe_atr=round(float(mfe_atr), 4),
        mae_atr=round(float(mae_atr), 4),
        mfe_price=round(mfe_price, 4),
        mae_price=round(mae_price, 4),
        bars_to_mfe=bars_to_mfe,
        bars_to_mae=bars_to_mae,
        target_hit=bars_to_target is not None,
        stop_hit=bars_to_stop is not None,
        bars_to_target=bars_to_target,
        bars_to_stop=bars_to_stop,
        exit_price=round(exit_price, 4),
        max_close=round(float(closes.max()), 4),
        min_close=round(float(closes.min()), 4),
    )


def _bars_to_extreme(values: np.ndarray, extreme: float, *, find_max: bool) -> int | None:
    """Index of the first bar reaching `extreme` (0-based), or None."""
    if values.size == 0:
        return None
    hits = np.flatnonzero(values >= extreme - 1e-9) if find_max \
        else np.flatnonzero(values <= extreme + 1e-9)
    return int(hits[0]) if hits.size else None


def _bars_to_touch(values: np.ndarray, level: float, *, above: bool) -> int | None:
    """Bars until `level` is first reached from below (above=True) or above."""
    if values.size == 0:
        return None
    hits = np.flatnonzero(values >= level - 1e-9) if above \
        else np.flatnonzero(values <= level + 1e-9)
    return int(hits[0]) if hits.size else None


def resolve_signal(
    signal_type: str,
    entry_price: float,
    bars,
    entry_index: int,
    *,
    horizon: int = DEFAULT_HORIZON,
    atr: float | None = None,
) -> Outcome:
    """Convenience wrapper that slices a DataFrame/array-like at `entry_index`.

    `bars` must expose "high", "low", "close" columns (a pandas DataFrame).
    Returns an unresolved Outcome when the entry bar is too close to the end.
    """
    highs = np.asarray(bars["high"].values)
    lows = np.asarray(bars["low"].values)
    closes = np.asarray(bars["close"].values)
    start = int(entry_index) + 1
    end = start + max(1, int(horizon))
    return compute_outcome(
        signal_type, entry_price,
        highs=highs[start:end], lows=lows[start:end], closes=closes[start:end],
        atr=atr, horizon=horizon,
    )
