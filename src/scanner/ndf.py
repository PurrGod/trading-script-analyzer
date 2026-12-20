"""NDF slopes and the conviction tags attached to every alert."""

from __future__ import annotations

import pandas as pd

from src.scanner.models import CALL, PUT

MAX_SAMPLE_AGE = pd.Timedelta(seconds=180)
MATCH_TOLERANCE = pd.Timedelta(seconds=90)


def ndf_slope(series: pd.Series | None, now: pd.Timestamp, minutes: int) -> float | None:
    """ndf_now - ndf_<minutes>_ago, or None when a sample is missing or stale."""
    if series is None or len(series) == 0:
        return None
    cur = series[series.index <= now]
    if cur.empty or now - cur.index[-1] > MAX_SAMPLE_AGE:
        return None
    past = now - pd.Timedelta(minutes=minutes)
    old = series[series.index <= past]
    if old.empty or past - old.index[-1] > MATCH_TOLERANCE:
        return None
    return float(cur.iloc[-1] - old.iloc[-1])


def conviction(direction: str | None, ndf5: float | None, ndf15: float | None) -> dict:
    """ndf_5m is the entry filter, ndf_15m separates runners from quick scalps.

    Puts want negative flow, calls positive. A 5m reading against the setup is
    LOW_CONVICTION_DIVERGENCE; a missing reading is NDF_UNAVAILABLE, never zero.
    """
    out = {
        "ndf_5m": ndf5,
        "ndf_15m": ndf15,
        "ndf_5m_aligned": None,
        "ndf_15m_aligned": None,
        "conviction_tag": "PENDING",
        "trade_style_hint": None,
    }
    if direction is None:
        return out
    sign = -1.0 if direction == PUT else 1.0
    a5 = None if ndf5 is None else (ndf5 * sign > 0)
    a15 = None if ndf15 is None else (ndf15 * sign > 0)
    if a5 is None:
        tag = "NDF_UNAVAILABLE"
    elif a5:
        tag = "CONFIRMED"
    elif ndf5 * sign < 0:
        tag = "LOW_CONVICTION_DIVERGENCE"
    else:
        tag = "UNCONFIRMED"
    out.update(
        ndf_5m_aligned=a5,
        ndf_15m_aligned=a15,
        conviction_tag=tag,
        trade_style_hint="runner" if (a5 and a15) else ("quick_scalp" if a5 else None),
    )
    return out


__all__ = ["CALL", "PUT", "conviction", "ndf_slope"]
