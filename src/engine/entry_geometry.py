"""Causal price stops and directional gamma room, shared by entry policies."""

import math
from dataclasses import asdict, dataclass

import pandas as pd

MIN_GAMMA = 1e9  # configured vendor-unit significance floor; not a universal edge
MIN_ROOM_R = 1.0  # prespecified risk budget, not an optimized cutoff


def finite(value):
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def structural_stop(bars, signal_type, *, as_of):
    if bars is None or not isinstance(bars.index, pd.DatetimeIndex):
        return None
    clock = pd.Timestamp(as_of)
    clock = (clock.tz_localize("America/New_York") if clock.tzinfo is None
             else clock.tz_convert("America/New_York"))
    index = (bars.index.tz_localize("America/New_York") if bars.index.tz is None
             else bars.index.tz_convert("America/New_York"))
    completed = bars.loc[index + pd.Timedelta(minutes=1) <= clock].tail(20)
    if len(completed) != 20:
        return None
    if not (completed.index[1:]-completed.index[:-1] == pd.Timedelta(minutes=1)).all():
        return None
    call = "CALL" in signal_type
    values = completed["low" if call else "high"].astype(float).to_numpy()
    if not all(math.isfinite(v) for v in values):
        return None
    if call:
        pivots = [i for i in range(2, 18)
                  if values[i] < min(values[i-2:i]) and values[i] <= min(values[i+1:i+3])]
    else:
        pivots = [i for i in range(2, 18)
                  if values[i] > max(values[i-2:i]) and values[i] >= max(values[i+1:i+3])]
    selected = pivots[-1] if pivots else (
        min(range(20), key=lambda i: values[i]) if call
        else max(range(20), key=lambda i: values[i]))
    return {"stop": float(values[selected]), "bar": str(completed.index[selected]),
            "method": "confirmed_swing" if pivots else "prior_20bar_extreme"}


def price_risk(signal_type, ctx, gex=None):
    gex = gex if gex is not None else ctx.get("gex") or {}
    entry = next((v for v in (ctx.get("execution_reference_price"), gex.get("gex_spot"),
                              ctx.get("entry_price")) if finite(v)), None)
    stop = ctx.get("entry_stop")
    if entry is None or not finite(stop):
        return entry, float(stop) if finite(stop) else None, None
    sign = 1 if "CALL" in signal_type else -1
    return float(entry), float(stop), sign * (entry-stop)


@dataclass(frozen=True)
class Room:
    state: str
    reason: str
    entry: float | None = None
    stop: float | None = None
    risk: float | None = None
    obstacle: float | None = None
    distance: float | None = None
    room_r: float | None = None
    verified: bool = False

    def as_dict(self):
        return asdict(self)


def gamma_room(signal_type, ctx, *, gex=None, min_room_r=MIN_ROOM_R,
                allow_unverified=False, min_gamma=MIN_GAMMA):
    gex = gex if gex is not None else ctx.get("gex") or {}
    entry, stop, risk = price_risk(signal_type, ctx, gex)
    base = dict(entry=entry, stop=stop, risk=risk)
    if not finite(min_room_r) or min_room_r <= 0:
        return Room("unknown", "invalid_room_risk_budget", **base)
    if not finite(min_gamma) or min_gamma <= 0:
        return Room("unknown", "gamma_significance_unconfigured", **base)
    if risk is not None and risk <= 0:
        return Room("invalid", "structural_stop_already_lost", **base)
    if not gex or gex.get("_stale") is not False:
        return Room("unknown", "gamma_stale_or_unavailable", **base)
    verified = gex.get("_ladder_stale") is False
    if gex.get("_ladder_stale") is True or (not verified and not allow_unverified):
        return Room("unknown", "ladder_source_age_unverified_or_stale", **base)
    if risk is None:
        return Room("unknown", "structural_risk_unavailable", **base)
    rows = [b for b in (gex.get("ladder") or []) if isinstance(b, dict)
            and finite(b.get("strike")) and finite(b.get("total"))]
    if not rows:
        return Room("unknown", "no_usable_ladder", **base)
    sign = 1 if "CALL" in signal_type else -1
    # Filter SIZE before proximity: a tiny nearest bar must not hide a large wall.
    opposing = [b for b in rows if b["total"] >= min_gamma
                and sign * (b["strike"]-entry) >= 0]
    if opposing:
        level = min(opposing, key=lambda b: sign*(b["strike"]-entry))["strike"]
        distance = sign*(level-entry)
        base.update(obstacle=float(level), distance=distance, room_r=distance/risk)
        if distance/risk < min_room_r:
            return Room("blocked", "insufficient_room_to_positive_gamma", verified=verified, **base)
    endpoint = entry + sign * risk * min_room_r
    if (min(b["strike"] for b in rows) > min(entry, endpoint)
            or max(b["strike"] for b in rows) < max(entry, endpoint)):
        return Room("unknown", "insufficient_strike_coverage", verified=verified, **base)
    return Room("clear", "observed_gamma_room_meets_risk_budget", verified=verified, **base)
