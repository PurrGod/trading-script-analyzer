"""GEX structural factors: boundary side, wall/pit reward-to-risk, ladder drift.

Terminology (the code previously conflated these):

    magnet   largest POSITIVE strike anywhere      "strongest pull"
    slope    largest NEGATIVE strike anywhere      "strongest drop"
    wall     nearest POSITIVE strike ABOVE price   "what stops a move up"
    pit      nearest NEGATIVE strike BELOW price   "what pulls down"

Magnet/slope describe the book; wall/pit describe what is immediately relevant
to price. They are often different strikes, and the difference is the point.

Direction policy: the ladder says where moves stall or accelerate, NOT which
way price will start. Boundary side and pit depth are therefore structural
context that modifies conviction and reward-to-risk. They never assert a
direction on their own. Negative gamma amplifies whatever is already happening.

Distances are normalised in 5-min ATR multiples when ATR is available, falling
back to raw points so the factor still functions without it.
"""
from __future__ import annotations

import math

# Points are deliberately small: the baseline price factors must still
# dominate. These break ties and veto bad entries, they do not pick direction.
BOUNDARY_NEAR_POINTS = -5     # price straddling the sign flip: undefined regime
BOUNDARY_CLEAR_POINTS = 4     # clearly on one side of the flip
TROUGH_POINTS = -4            # sitting on the most negative local strike
ROOM_POINTS = 6               # target pit/wall ahead with room, R:R favourable
CHASE_POINTS = -7             # extended past structure: late entry
STACK_POINTS = -6             # opposing gamma stacked immediately overhead/below
DRIFT_POINTS = 4              # same-direction structure strengthening over 5m

# ATR-relative thresholds (fallback points in parentheses).
BOUNDARY_NEAR_ATR = 0.25
BOUNDARY_CLEAR_ATR = 0.75
ROOM_MIN_ATR, ROOM_MAX_ATR = 0.5, 3.0      # (0.55 .. 3.0 points)
CHASE_ATR = 3.0                            # (3.0 points)
STACK_ATR = 1.5                            # (1.5 points)
DRIFT_MIN_FRAC = 0.15                      # 15% deepening in the dominant side

MAGNET_MIN = 1_000e6   # a level below this is noise, not a wall


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _levels(ladder, spot):
    """Split the ladder into the four roles, filtered to sane entries."""
    rows = [b for b in (ladder or [])
            if isinstance(b, dict) and _finite(b.get("strike"))
            and _finite(b.get("total")) and b["strike"] > 0]
    if not rows or not _finite(spot):
        return None

    pos = [b for b in rows if b["total"] > 0]
    neg = [b for b in rows if b["total"] < 0]
    # "Below/above" must exclude the strike price sits on, otherwise the pit
    # is reported as the spot strike itself and has zero distance.
    return {
        "rows": rows,
        "magnet": max(pos, key=lambda b: b["total"]) if pos else None,
        "slope": min(neg, key=lambda b: b["total"]) if neg else None,
        "wall": min((b for b in pos if b["strike"] > spot + 0.01),
                    key=lambda b: b["strike"], default=None),
        "pit": max((b for b in neg if b["strike"] < spot - 0.01),
                   key=lambda b: b["strike"], default=None),
    }


def _nearest_negative(rows, spot):
    """The most negative strike nearest to price, either side."""
    neg = [b for b in rows if b["total"] < 0]
    return min(neg, key=lambda b: (abs(b["strike"] - spot), -abs(b["total"])),
               default=None) if neg else None


def _boundary(rows, spot):
    """Where the ladder crosses from negative below to positive above.

    Returns (boundary_price, side, distance) or None. `side` is "above" or
    "below" and is context only — never a direction call. The boundary is the
    level of the highest negative strike, since price above it has crossed
    into the positive block.
    """
    ordered = sorted(rows, key=lambda b: b["strike"])
    crossings = [lower["strike"] for lower, upper in zip(ordered, ordered[1:])
                 if lower["total"] < 0 <= upper["total"]]
    if not crossings:
        return None
    # The crossing NEAREST to spot governs price. A ladder can cross several
    # times (e.g. a positive pocket far OTM); taking the first one from the
    # bottom reported a level 30+ points away and mislabeled the state.
    price = min(crossings, key=lambda s: abs(s - spot))
    return price, ("above" if spot > price else "below"), abs(spot - price)


def structural_factors(gex: dict, *, atr: float | None = None,
                       ladder_prev: dict | None = None,
                       drift_seconds: float | None = None) -> dict:
    """Compute the structural read. Returns {} when there is no usable ladder.

    `ladder_prev` is an earlier {strike: total} snapshot used for the drift
    factor. Missing inputs simply omit their factor; nothing is invented.
    """
    if gex.get("_stale") is True:
        return {}
    ladder = gex.get("ladder") or []
    spot = gex.get("gex_spot")
    roles = _levels(ladder, spot)
    if roles is None:
        return {}

    rows, magnet = roles["rows"], roles["magnet"]
    wall, pit = roles["wall"], roles["pit"]

    def atr_or(points: float) -> float:
        return atr * points if _finite(atr) and atr > 0 else points

    out: dict = {
        "spot": spot,
        "atr": atr if _finite(atr) and atr > 0 else None,
        "magnet_strike": magnet["strike"] if magnet else None,
        "slope_strike": roles["slope"]["strike"] if roles["slope"] else None,
        "wall_strike": wall["strike"] if wall else None,
        "pit_strike": pit["strike"] if pit else None,
    }

    # 1. Boundary side and distance — structural context only.
    boundary = _boundary(rows, spot)
    if boundary:
        price, side, dist = boundary
        out.update({"boundary": price, "boundary_side": side,
                    "boundary_distance": dist})
        near = atr_or(BOUNDARY_NEAR_ATR) if _finite(atr) else BOUNDARY_NEAR_ATR
        clear = atr_or(BOUNDARY_CLEAR_ATR) if _finite(atr) else BOUNDARY_CLEAR_ATR
        out["boundary_state"] = ("straddling" if dist < near
                                 else "clear" if dist > clear else "transitional")
    else:
        out["boundary_state"] = "none"

    # 2. Local trough — price sitting on the most negative nearby strike.
    #    Negative gamma is strongest here, so moves amplify BOTH ways. That is
    #    an amplification flag, not a direction.
    local = _nearest_negative(rows, spot)
    if local is not None:
        out["local_negative_strike"] = local["strike"]
        out["local_negative_total"] = local["total"]
        out["at_local_trough"] = abs(local["strike"] - spot) < 0.5

    # 3. Reward-to-risk: distance to the first obstacle vs the target beyond.
    if wall is not None:
        out["wall_distance"] = wall["strike"] - spot
        out["wall_total"] = wall["total"]
    if pit is not None:
        out["pit_distance"] = spot - pit["strike"]
        out["pit_total"] = pit["total"]

    # 4. Stacked opposing gamma immediately beyond the first level.
    stack_span = atr_or(STACK_ATR)
    up_stack = sum(b["total"] for b in rows
                   if spot < b["strike"] <= spot + stack_span and b["total"] > 0)
    down_stack = sum(b["total"] for b in rows
                     if spot - stack_span <= b["strike"] < spot and b["total"] < 0)
    out["up_stack"] = up_stack
    out["down_stack"] = down_stack

    # 5. Extension past the magnet — price beyond the largest positive strike
    #    means positive gamma is no longer supporting it.
    if magnet is not None:
        out["magnet_distance"] = magnet["strike"] - spot
        out["past_magnet"] = spot > magnet["strike"]

    # 6. Ladder drift — same shape, different numbers. A count-based shape
    #    label cannot see negatives deepening while positives stay flat.
    if ladder_prev:
        dominant = (sum(b["total"] for b in rows if b["total"] < 0)
                    if sum(b["total"] for b in rows) < 0
                    else sum(b["total"] for b in rows if b["total"] > 0))
        prior = sum(v for v in ladder_prev.values()
                    if (v < 0) == (dominant < 0))
        if prior and abs(prior) > 0:
            change = dominant - prior
            out["ladder_drift"] = change
            out["ladder_drift_frac"] = change / abs(prior)
            out["ladder_drift_seconds"] = drift_seconds
            same_way = (change < 0) == (dominant < 0)
            out["ladder_drift_state"] = ("strengthening" if same_way else "filling")
    return out


def _blocked(signal_type: str, factors: dict) -> bool:
    """True when the first opposing level or a stack blocks the direction."""
    is_call = "CALL" in signal_type.upper() and "FADE" not in signal_type.upper()
    atr = factors.get("atr")
    near = atr * 1.0 if _finite(atr) and atr > 0 else 1.5
    stack_up = factors.get("up_stack") or 0
    stack_dn = factors.get("down_stack") or 0
    if is_call:
        wall_d = factors.get("wall_distance")
        wall_total = factors.get("wall_total") or 0
        return ((_finite(wall_d) and 0 < wall_d <= near and wall_total >= MAGNET_MIN)
                or stack_up >= 2 * MAGNET_MIN)
    pit_d = factors.get("pit_distance")
    pit_total = factors.get("pit_total") or 0
    return ((_finite(pit_d) and 0.5 <= pit_d <= near
             and abs(pit_total) >= MAGNET_MIN)
            or (abs(stack_dn) >= 2 * MAGNET_MIN
                and not factors.get("at_local_trough")))


def score_structure(signal_type: str, factors: dict, *,
                    drift_points: int = DRIFT_POINTS) -> dict[str, int]:
    """Convert structural factors into conservative score adjustments.

    Direction comes from `signal_type`; the ladder only supplies conviction and
    reward-to-risk. Every branch is small by design.
    """
    if not factors:
        return {}
    is_call = "CALL" in signal_type.upper()
    is_fade = "FADE" in signal_type.upper()
    out: dict[str, int] = {}

    # A. Boundary — a signal fired while straddling the flip has no regime.
    state = factors.get("boundary_state")
    if state == "straddling":
        out["gex_boundary"] = BOUNDARY_NEAR_POINTS
    elif state == "clear" and not _blocked(signal_type, factors):
        # A "clear" bonus only makes sense when the structure is not blocking:
        # awarding +4 while price is buried in a wall would paper over the
        # block penalty and let a chase still tier as A.
        out["gex_boundary"] = BOUNDARY_CLEAR_POINTS

    # B. Local trough — amplification both ways. Penalise breakouts entering
    #    the most negative strike; fades are less affected (they want the pin).
    if factors.get("at_local_trough") and not is_fade:
        out["gex_local_trough"] = TROUGH_POINTS

    # C. Reward-to-risk against the FIRST opposing level and the target beyond.
    #    A CALL breakout into a nearby wall, or a PUT into a nearby pit, is
    #    buying straight into dealer supply.
    wall_d = factors.get("wall_distance")
    pit_d = factors.get("pit_distance")
    wall_total = factors.get("wall_total") or 0
    pit_total = factors.get("pit_total") or 0

    if not is_fade:
        if is_call:
            room = _finite(pit_d) and 0.5 <= pit_d <= 3.0 and abs(pit_total) >= MAGNET_MIN
            if _blocked(signal_type, factors):
                out["gex_wall_block"] = STACK_POINTS
            elif room:
                out["gex_room"] = ROOM_POINTS
        else:
            room = _finite(wall_d) and 0.5 <= wall_d <= 3.0 and wall_total >= MAGNET_MIN
            if _blocked(signal_type, factors):
                out["gex_pit_block"] = STACK_POINTS
            elif room:
                out["gex_room"] = ROOM_POINTS

        # D. Chase — price already extended well past the magnet toward the
        #    slope. A PUT here has a fast target; a CALL is late.
        if factors.get("past_magnet"):
            ext = -factors.get("magnet_distance", 0.0)
            if ext >= 3.0 and not is_call:
                out["gex_chase"] = ROOM_POINTS
            elif ext >= 3.0 and is_call:
                out["gex_chase"] = CHASE_POINTS

    # E. Drift — the dominant side deepening over the lookback. Count-based
    #    shape cannot see this; it is why "shape unchanged" can still be a
    #    materially more bearish book.
    if factors.get("ladder_drift_state") == "strengthening":
        dominant_neg = (factors.get("ladder_drift") or 0) < 0
        agrees = (dominant_neg and not is_call) or (not dominant_neg and is_call)
        out["gex_drift"] = drift_points if (agrees and not is_fade) else 0
    return out
