"""Directional price/GEX decision candidate, separate from baseline verdicts.

No fitted weights or flow-direction inference. Gamma supplies obstacles;
price supplies direction. This is shadow-only until evaluated independently.
"""

import math
from dataclasses import asdict, dataclass

from src.engine.entry_geometry import gamma_room, price_risk

PRICE_FACTORS = ("regime_aligned", "htf_aligned", "session_favorable", "vwap_aligned",
                 "prior_close_aligned", "outside_value_area", "volume_strength", "near_poc")


def finite(value):
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


@dataclass(frozen=True)
class Assessment:
    verdict: str
    direction: str
    price_points: int | None
    obstacle_strike: float | None
    obstacle_distance: float | None
    flow: str
    reasons: tuple[str, ...]
    shadow_only: bool = True
    risk_points: float | None = None
    room_r: float | None = None

    def as_dict(self):
        return asdict(self)


def assess(signal_type, ctx, *, price_breakdown=None, allow_unverified_ladder=False,
           symbol="QQQ", require_gamma=True):
    """Fixed candidate: calls do not inherit the put score threshold.

    Candidate points remove constant volume credit and outside-value-area
    credit; calls also remove the session bonus. Existing remaining point
    values are retained, not fitted. PUT floor=40 is the previous B floor 50
    less constant volume credit 10. NDF is advisory, never a gate.
    """
    call = "CALL" in signal_type
    direction = "CALL" if call else "PUT"
    factors = price_breakdown if price_breakdown is not None else ctx.get("score_breakdown", {})
    complete = all(finite(factors.get(k)) for k in PRICE_FACTORS)
    omit = {"volume_strength", "outside_value_area"} | ({"session_favorable"} if call else set())
    points = int(sum(factors[k] for k in PRICE_FACTORS if k not in omit)) if complete else None
    gex = ctx.get("gex") or {}
    ndf = gex.get("ndf")
    flow = "unavailable"
    if gex.get("_flow_stale") is False and finite(ndf):
        flow = "flat" if ndf == 0 else "agrees" if (ndf > 0) == call else "conflicts"
    wall, distance, risk, room_r = None, None, None, None

    def result(verdict, *reasons):
        return Assessment(verdict, direction, points, wall, distance, flow, reasons,
                          risk_points=risk, room_r=room_r)

    if symbol.upper() != "QQQ":
        return result("CAUTION", "point_and_gamma_thresholds_unvalidated_for_symbol")
    if ctx.get("volume_skip_reason"):
        return result("SKIP", "existing_volume_gate")
    if "FADE" in signal_type:
        return result("CAUTION", "fade_requires_separate_validation")
    expected = "up" if call else "down"
    aligned = (ctx.get("regime") == f"trending_{expected}"
               or str(ctx.get("momentum", "")).replace("_", " ") == f"building {expected}"
               or (ctx.get("htf_5m_ready") is True and ctx.get("htf_5m_trend") == expected))
    if not aligned:
        return result("CAUTION", "price_direction_not_aligned")
    extension = ctx.get("entry_extension_atr")
    if not finite(extension):
        return result("CAUTION", "entry_extension_unavailable")
    if finite(extension) and extension >= 1.5:
        return result("CAUTION", "extended_wait_for_retest")
    if not call and (points is None or points < 40):
        return result("CAUTION", "put_price_points_below_fixed_floor")
    _, _, risk = price_risk(signal_type, ctx)
    if risk is None:
        return result("CAUTION", "structural_risk_unavailable")
    if risk <= 0:
        return result("SKIP", "structural_stop_already_lost")
    if not require_gamma:
        return result("TAKE", "research_price_backbone_only")
    room = gamma_room(signal_type, ctx, min_room_r=ctx.get("entry_min_room_r", 1.),
                      allow_unverified=allow_unverified_ladder)
    wall, distance, risk, room_r = room.obstacle, room.distance, room.risk, room.room_r
    if room.state in ("blocked", "invalid"):
        return result("SKIP", room.reason)
    if room.state != "clear":
        return result("CAUTION", room.reason)
    return result("TAKE", "price_trigger_and_clear_gamma_path",
                  "verified_ladder" if room.verified else "research_unverified_ladder")
