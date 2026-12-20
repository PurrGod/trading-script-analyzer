"""Observed price/profile references, separate from the gamma risk gate.

Profiles are OHLCV approximations, NOT execution-level volume-at-price. References
are advisory: neither an HVN nor an LVN proves resistance or an unobstructed path.
This version does not alter the legacy profile used to reproduce older studies.
"""

import numpy as np
import pandas as pd

from src.engine.entry_geometry import finite
from src.engine.levels import detect_levels
from src.engine.momentum_setups import completed_bars, market_clock


def observed_profile(bars, *, bin_size):
    """Grid-aligned bins and contiguous POC-outward 70% value area.

    Every included bar's volume is distributed equally over its intersected
    price bins. Bin labels and volume use the SAME grid; total volume is
    conserved. Invalid/zero-volume inputs stay unavailable, never fabricated.
    """
    if bars.empty or not finite(bin_size) or bin_size <= 0:
        return None
    values = bars[["high", "low", "volume"]].to_numpy(dtype=float)
    if (not np.isfinite(values).all() or (values[:, :2] <= 0).any()
            or (values[:, 0] < values[:, 1]).any() or (values[:, 2] < 0).any()
            or values[:, 2].sum() <= 0):
        return None
    starts = np.floor(values[:, 1] / bin_size + 1e-9).astype(int)
    ends = np.floor(values[:, 0] / bin_size + 1e-9).astype(int)
    offset, last = int(starts.min()), int(ends.max())
    if last-offset+1 > 4000:
        return None
    weights = np.zeros(last-offset+1)
    for start, end, volume in zip(starts, ends, values[:, 2]):
        weights[start-offset:end-offset+1] += volume / (end-start+1)
    centers = (np.arange(offset, last+1) + .5) * bin_size
    poc = int(weights.argmax())
    lo = hi = poc
    contained, target = weights[poc], weights.sum() * .7
    while contained < target and (lo > 0 or hi < len(weights)-1):
        left = weights[lo-1] if lo > 0 else -1
        right = weights[hi+1] if hi < len(weights)-1 else -1
        if right >= left:
            hi += 1
            contained += weights[hi]
        else:
            lo -= 1
            contained += weights[lo]
    average = weights.mean()
    return {
        "method": "ohlcv_uniform_grid_v1", "approximate": True,
        "bin_size": float(bin_size), "poc": float(centers[poc]),
        "val": float((offset+lo)*bin_size), "vah": float((offset+hi+1)*bin_size),
        "hvn": [float(v) for v in centers[weights > 1.5*average]],
        "lvn": [float(v) for v in centers[(weights > 0) & (weights < .5*average)]],
        "total_volume": float(weights.sum()), "value_area_volume": float(contained),
        "bar_count": len(bars), "first_bar": bars.index[0].isoformat(),
        "last_bar": bars.index[-1].isoformat(),
    }


def location_context(bars, signal_type, *, as_of, entry, risk=None, atr=None, gex=None,
                     min_gamma=None):
    """Only data available by as_of. Incomplete session scopes are labelled."""
    clock = market_clock(as_of)
    closed = completed_bars(bars, clock)
    result = {"as_of": clock.isoformat(), "advisory_only": True, "profiles": {},
              "references": [], "next_reference": None,
              "gamma": {"scope": (gex or {}).get("_scope", "unknown"),
                        "aggregate_as_of": (gex or {}).get("_data_as_of"),
                        "ladder_as_of": (gex or {}).get("_ladder_as_of"),
                        "aggregate_fresh": (gex or {}).get("_stale") is False,
                        "ladder_fresh": (gex or {}).get("_ladder_stale") is False,
                        "min_gamma": min_gamma}}
    if closed.empty or not finite(entry) or entry <= 0:
        return result
    sign = 1 if signal_type.startswith("CALL_") else -1

    def reference(price, source, kind, **extra):
        if not finite(price) or price <= 0:
            return
        distance = sign * (float(price)-entry)
        result["references"].append({
            "price": float(price), "source": source, "kind": kind,
            "ahead": distance >= 0, "distance": distance,
            "distance_atr": distance/atr if finite(atr) and atr > 0 else None,
            "room_r": distance/risk if finite(risk) and risk > 0 else None,
            **extra})

    minutes = closed.index.hour*100 + closed.index.minute
    rth = closed.loc[(minutes >= 930) & (minutes < 1600)]
    current = rth.loc[rth.index.normalize() == clock.normalize()]
    earlier = rth.loc[rth.index.normalize() < clock.normalize()]
    previous = earlier.loc[earlier.index.normalize() == earlier.index[-1].normalize()] \
        if not earlier.empty else earlier
    for name, frame in (("current_rth", current), ("prior_rth", previous)):
        if frame.empty:
            continue
        contiguous = bool((frame.index[1:]-frame.index[:-1] == pd.Timedelta(minutes=1)).all())
        starts_at_open = frame.index[0].strftime("%H:%M") == "09:30"
        coverage = "from_open" if starts_at_open and contiguous else "partial_observed_session"
        # A prior profile is only called complete if all 390 RTH minutes exist.
        if name == "prior_rth":
            complete = starts_at_open and contiguous and len(frame) == 390
            coverage = "complete_390_minutes" if complete else "partial_observed_session"
            reference(float(frame.high.max()), name, "observed_high", coverage=coverage)
            reference(float(frame.low.min()), name, "observed_low", coverage=coverage)
        if finite(atr) and atr > 0:
            profile = observed_profile(frame, bin_size=max(.01, atr/10))
            if profile:
                profile["coverage"] = coverage
                result["profiles"][name] = profile
                for field in ("poc", "vah", "val"):
                    reference(profile[field], name, field, coverage=coverage, approximate=True)
                for level in profile["hvn"]:
                    reference(level, name, "hvn", coverage=coverage, approximate=True)

    today = closed.loc[closed.index.normalize() == clock.normalize()]
    pre = today.loc[(today.index.hour*100+today.index.minute >= 400)
                    & (today.index.hour*100+today.index.minute < 930)]
    if not pre.empty:
        reference(float(pre.high.max()), "premarket", "observed_high", coverage="observed_only")
        reference(float(pre.low.min()), "premarket", "observed_low", coverage="observed_only")
    opening = current.loc[current.index.hour*100+current.index.minute < 945]
    if len(opening) == 15 and opening.index[0].strftime("%H:%M") == "09:30":
        reference(float(opening.high.max()), "opening_15m", "high")
        reference(float(opening.low.min()), "opening_15m", "low")
    if finite(atr) and atr > 0 and not today.empty:
        swings = today.tail(240)
        for level in detect_levels(swings.high, swings.low, atr):
            reference(level.price, "confirmed_swing", level.kind, strength_atr=level.strength)
    gamma = gex or {}
    if (gamma.get("_stale") is False and gamma.get("_ladder_stale") is False
            and finite(min_gamma) and min_gamma > 0):
        for row in gamma.get("ladder") or []:
            if isinstance(row, dict) and finite(row.get("total")) and row["total"] >= min_gamma:
                reference(row.get("strike"), "gexfocus", "positive_gamma", gamma=row["total"])
    ahead = [r for r in result["references"] if r["ahead"]]
    if ahead:
        result["next_reference"] = min(ahead, key=lambda r: r["distance"])
    return result
