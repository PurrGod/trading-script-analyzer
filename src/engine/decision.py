"""One auditable momentum entry policy. Legacy scores never choose its action.

GO means the configured checks pass, NOT a calibrated probability or a proven
profitable trade. Gamma significance, room and extension are fixed assumptions.
"""

from src.engine.entry_geometry import Room, finite, gamma_room, price_risk
from src.engine.momentum_setups import market_clock

POLICY = "momentum_v1"
MAIN_SETUPS = {"price_range_breakout", "price_pullback_continuation"}


def trend_context(ctx, direction: str) -> str | None:
    """Informational trend read for the card. NEVER used to authorise an entry.

    Shows the fast 1-min EMA/MACD state and how it sits against the 2-min
    frame, so the card can say 'continuation' or 'COUNTER-TREND bounce'. This
    is context for a discretionary decision, not a gate.
    """
    state = ctx.get("fast_trend")
    if state is None:
        return None
    run = ctx.get("fast_trend_run")
    if state == "flat":
        bits = ["1-min EMA/MACD: flat (no trend)"]
    else:
        bits = [f"1-min EMA/MACD: {state}, {run} bar(s)"]
    tf2 = ctx.get("tf2_bias")
    if tf2 == "flat":
        bits.append("2-min: flat")
    elif tf2:
        relation = "continuation" if tf2 == direction else "COUNTER-TREND"
        bits.append(f"2-min: {tf2} ({relation})")
    return "Trend context (informational, NOT an entry gate): " + " \u00b7 ".join(bits)


def decide(signal_type, ctx, *, require_gex=None):
    required = ctx.get("entry_require_gex", True) if require_gex is None else require_gex
    call = signal_type.startswith("CALL_")
    direction = "up" if call else "down"
    entry, stop, risk = price_risk(signal_type, {**ctx, "gex": {}})
    # Only an actual price reference may define execution risk, never a map's spot.
    room = gamma_room(signal_type, {**ctx, "execution_reference_price": entry},
                      min_room_r=ctx.get("entry_min_room_r", 1.),
                      min_gamma=ctx.get("entry_min_gamma")) if required and entry is not None else (
                          Room("unknown", "price_reference_unavailable") if required else None)
    evidence = []
    location = ctx.get("location") or {}
    pattern = ctx.get("indicator_snapshot") or {}

    def result(action, reason):
        return {
            "policy": POLICY, "verdict": {"GO": "TAKE", "WAIT": "CAUTION", "NO": "SKIP"}[action],
            "entry_decision": action, "reason": reason, "gamma_required": required,
            "setup_verdict": "DETECTED" if ctx.get("setup_kind") in MAIN_SETUPS else "RESEARCH",
            "direction": direction, "setup_kind": ctx.get("setup_kind"),
            "gamma_context": location.get("gamma") or {},
            "location_status": location.get("status", "available" if location else "unavailable"),
            "stream": "main" if ctx.get("setup_kind") in MAIN_SETUPS else "research",
            "validation": "unvalidated", "evidence": list(evidence),
            "risk": room.as_dict() if room else {"entry": entry, "stop": stop, "risk": risk},
            "trend_context": trend_context(ctx, direction),
            "management": {"stop": stop, "stop_rule": "structural_invalidation_not_close_only",
                           "next_reference": location.get("next_reference"),
                           "reference_is_guaranteed_target": False,
                           "research_horizon_minutes": 30, "mandatory_hold_minutes": None},
            "validity": {"confirmed_at": pattern.get("confirmed_at"),
                         "max_age_seconds": ctx.get("entry_max_age_seconds", 120),
                         "max_extension_atr": ctx.get("entry_max_extension_atr", 1.5)},
        }

    if ctx.get("setup_kind") not in MAIN_SETUPS:
        return result("WAIT", "research-only setup; does not authorize a momentum entry")
    if not signal_type.startswith(("CALL_", "PUT_")):
        return result("WAIT", "unknown price direction")
    if pattern.get("closed_bar_guard") is not True:
        return result("WAIT", "completed price trigger unavailable")
    try:
        clock = market_clock(ctx.get("entry_as_of"))
        confirmed = market_clock(pattern.get("confirmed_at"))
        age = (clock - confirmed).total_seconds()
    except (ValueError, TypeError):
        return result("WAIT", "price trigger clock unavailable")
    max_age = ctx.get("entry_max_age_seconds", 120)
    if not finite(max_age) or max_age <= 0 or age < 0 or age > max_age:
        return result("WAIT", "price trigger expired or future-dated; wait for a new setup")
    boundary = pattern.get("boundary")
    if not finite(entry) or entry <= 0 or not finite(stop) or stop <= 0:
        return result("WAIT", "structural price risk unavailable")
    if risk <= 0:
        return result("NO", "structural stop already lost")
    if ctx.get("entry_path_contiguous") is not True:
        return result("WAIT", "post-trigger price path incomplete")
    if ctx.get("entry_path_stop_lost") is True:
        return result("NO", "structural stop touched since trigger; wait for a new setup")
    sign = 1 if call else -1
    if not finite(boundary) or sign * (entry-boundary) <= 0:
        return result("WAIT", "price no longer holds beyond the trigger boundary")
    evidence.append([True, f"Price: {ctx['setup_kind']} beyond {boundary:.2f}"])
    # Fast intraday trend state (1-min EMA5/9/21 stack + MACD sign) is the
    # primary source: it runs at the trigger's own timescale. The slow regime
    # label is kept only as a fallback because it needs a whole efficient
    # 100-bar window and was measured 12.96 points late on 2026-11-20.
    # Alignment stays NON-AUTHORITATIVE for the fast trend state. The 1-min
    # EMA/MACD state is DISPLAYED as context (see trend_context below) but it
    # does not authorise or block an entry: it is a lagged transform of price
    # and on 2026-11-20 it would have promoted a counter-trend CALL at 13:54
    # (alignment was its only failing check) that then lost 5.5 points.
    aligned = (ctx.get("regime") == f"trending_{direction}"
               or str(ctx.get("momentum", "")).replace("_", " ") == f"building {direction}"
               or (ctx.get("htf_5m_ready") is True and ctx.get("htf_5m_trend") == direction))
    evidence.append([aligned, "Price context: regime, momentum or ready 5m trend "
                     + ("agrees" if aligned else "not aligned")])
    if not aligned:
        return result("WAIT", "price direction not aligned")
    if ctx.get("volume_skip_reason"):
        return result("NO", "configured completed-bar volume-quality gate failed")
    extension, limit = ctx.get("entry_extension_atr"), ctx.get("entry_max_extension_atr", 1.5)
    if not finite(extension) or not finite(limit) or limit <= 0:
        return result("WAIT", "entry extension unavailable")
    if extension >= limit:
        return result("WAIT", "extended price; wait for a new retest setup")
    if required:
        if clock.weekday() >= 5 or not 930 <= clock.hour*100+clock.minute < 1600:
            return result("WAIT", "outside regular-hours gamma entry policy")
        gamma = ctx.get("gex") or {}
        max_age = ctx.get("entry_gex_max_age_seconds", 120)
        for source in ("_data_as_of", "_ladder_as_of"):
            try:
                source_age = (clock - market_clock(gamma.get(source))).total_seconds()
            except (ValueError, TypeError):
                return result("WAIT", "gamma source clock unavailable")
            if not finite(max_age) or max_age <= 0 or not 0 <= source_age <= max_age:
                return result("WAIT", "gamma source stale or future-dated")
        if room.state in ("blocked", "invalid"):
            return result("NO", room.reason.replace("_", " "))
        if room.state != "clear":
            return result("WAIT", room.reason.replace("_", " "))
        evidence.append([True, "GEX: fresh observed ladder meets configured room/R budget"])
    else:
        evidence.append([False, "Price-only evaluation; GEX intentionally excluded"])
    return result("GO", "price setup and configured risk/location checks pass; unvalidated")


def decision_reasons(final):
    """Shared terminal/card explanation from the frozen decision, not re-scoring."""
    risk = final.get("risk") or {}
    reasons = [[final.get("entry_decision") == "GO", f"Final entry: {final['reason']}"]]
    reasons.extend(final.get("evidence") or [])
    if finite(risk.get("stop")):
        reasons.append([True, f"Structural stop {risk['stop']:.2f}; not a close-only stop"])
    if finite(risk.get("obstacle")):
        reasons.append([risk.get("state") == "clear",
                        f"Positive gamma {risk['obstacle']:.2f}: {risk['room_r']:.2f}R room"])
    reference = (final.get("management") or {}).get("next_reference") or {}
    if finite(reference.get("price")):
        reasons.append([True, f"Reference {reference['price']:.2f}: {reference['source']} "
                        f"{reference['kind']} (advisory, not a promised target)"])
    gamma = final.get("gamma_context") or {}
    if gamma:
        reasons.append([gamma.get("ladder_fresh") is True,
                        f"GEX scope: {gamma.get('scope', 'unknown')}; "
                        f"ladder source {gamma.get('ladder_as_of') or 'unavailable'}"])
    if final.get("location_status") == "unavailable":
        reasons.append([False, "S/R/profile context unavailable (advisory; not an entry veto)"])
    trend = final.get("trend_context")
    if trend:
        reasons.append([False, trend])
    reasons.append([False, "Unvalidated policy; scores are informational, not probabilities"])
    return reasons
