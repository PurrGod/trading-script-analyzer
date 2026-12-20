"""Signal quality scoring — ranks signals 0–100 from context factors.

Combines all measured filters (regime, HTF, session, VWAP, prior close,
value area, volume) into a single quality score.  Higher scores reflect
signals that sit in contexts historically correlated with wins.

Weights are configurable.  Default weights represent a coarse starting
point to be validated in the backtest engine (Phase III methodology).
"""

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Legacy control weights (weighted votes, NOT calibrated win probabilities)
# ---------------------------------------------------------------------------

DEFAULT_WEIGHTS: dict[str, int] = {
    "regime_aligned":       20,
    "htf_aligned":          15,
    "session_favorable":    15,
    "vwap_aligned":         10,
    "prior_close_aligned":  10,
    "outside_value_area":   10,
    "volume_strength":      10,
    "near_poc":             10,
}
# sum = 100

# ---------------------------------------------------------------------------
# Experimental profile — derived from the 2026-10-23..29 backfilled labels
# ---------------------------------------------------------------------------
# HYPOTHESIS, not validated. 128 labels over 5 correlated QQQ sessions cannot
# establish weights; this exists so the change can be A/B-tested live with
# SCORING_PROFILE=experimental and reverted with one setting. See
# the README for the per-factor evidence and the caveats.
#
# The raw edges measured (avg forward return bps, factor fired minus not):
#   prior_close_aligned +13.74   vwap_aligned +6.07   session +2.84
#   regime_aligned       -5.53   outside_value_area -5.50
# ...plus two NEW gates the evidence and the literature both support:
#   entry not extended  (breakouts -5.57 extended vs +2.82 not: an 8.4bp gap)
#   gamma regime for breakouts (mixed/pinning -12.4 vs negative -2.2)
EXPERIMENTAL_WEIGHTS: dict[str, int] = {
    # Ranked by how strongly the LITERATURE supports the concept, not by the
    # 5-day fit (which over-rewarded prior_close — a period artifact in a
    # falling week, not a strategy principle). Data only breaks ties.
    "regime_aligned":        5,   # was 20 — concept sound, but same-TF ER lags
    "htf_aligned":          15,   # was 15 — the classic higher-TF trend filter
    "session_favorable":     5,   # was 15 — weak intraday effect
    "vwap_aligned":         10,   # was 10 — institutional reference level
    "prior_close_aligned":   5,   # was 10 — momentum proxy, no direct literature
    "outside_value_area":    0,   # was 10 — weak concept + negative data
    "volume_strength":      10,   # was 10 — breakout confirmation
    "near_poc":              5,   # was 10 — weak (market profile)
    # new factors: the options-structural edge and the anti-chase rule
    "gamma_regime":         25,   # dealer hedging governs index behavior
    "entry_not_extended":   20,   # don't chase — the retest principle
}
# sums to 100

EXTENSION_MILD_ATR = 1.0
EXTENSION_STRONG_ATR = 1.5
"""Entry is 'extended' when |close - EMA9| exceeds this many ATR (5-min)."""


# ---------------------------------------------------------------------------
# QualityScore
# ---------------------------------------------------------------------------

@dataclass
class QualityScore:
    """Score 0–100 with per-factor breakdown and tier."""

    total: int
    breakdown: dict[str, int]
    tier: str  # "A" (>=75), "B" (50–74), "C" (<50)


# ---------------------------------------------------------------------------
# Scoring function
# ---------------------------------------------------------------------------

def score_signal(
    signal_type: str,
    context: dict,
    weights: dict[str, int] | None = None,
    profile: str = "baseline",
) -> QualityScore:
    """Compute a weighted quality score for a trading signal.

    Args:
        signal_type: "CALL_FADE", "PUT_FADE", "CALL_BREAKOUT", "PUT_BREAKOUT".
        context: Dict of signal context flags from backtest replay.
        weights: Factor → points. Uses the profile's weights if None.
        profile: "baseline" (shipped) or "experimental" (the proposed reweight
            + entry-extension and gamma-regime gates). Default baseline, so
            nothing changes unless explicitly opted in.

    Returns:
        QualityScore with total (0–100), breakdown dict, and tier label.
    """
    experimental = (weights is None and profile == "experimental")
    if weights is not None:
        w = weights
    elif experimental:
        w = EXPERIMENTAL_WEIGHTS
    else:
        w = DEFAULT_WEIGHTS
    scores: dict[str, int] = {}
    is_call = "CALL" in signal_type.upper()
    is_fade = "FADE" in signal_type.upper()

    # 1. Regime-aligned: signal direction matches price regime
    regime = context.get("regime", "")
    if regime == "trending_up" and is_call:
        scores["regime_aligned"] = w.get("regime_aligned", 0)
    elif regime == "trending_down" and not is_call:
        scores["regime_aligned"] = w.get("regime_aligned", 0)
    elif regime == "choppy" and is_fade:
        scores["regime_aligned"] = w.get("regime_aligned", 0)
    else:
        scores["regime_aligned"] = 0

    # 2. HTF-aligned: matches 15-min trend
    htf = context.get("htf_15m_trend", "")
    if context.get("htf_score_eligible", True) and (
        (htf == "up" and is_call) or (htf == "down" and not is_call)
    ):
        scores["htf_aligned"] = w.get("htf_aligned", 0)
    else:
        scores["htf_aligned"] = 0

    # 3. Session favorable: morning / close > lunch
    session = context.get("session", "")
    if session in ("morning", "close"):
        scores["session_favorable"] = w.get("session_favorable", 0)
    else:
        scores["session_favorable"] = 0

    # 4. VWAP-aligned: calls above VWAP, puts below
    above_vwap = context.get("above_vwap", None)
    if above_vwap is not None:
        if (is_call and above_vwap) or (not is_call and not above_vwap):
            scores["vwap_aligned"] = w.get("vwap_aligned", 0)
        else:
            scores["vwap_aligned"] = 0
    else:
        scores["vwap_aligned"] = 0

    # 5. Prior-close aligned
    above_prior = context.get("above_prior_close", None)
    if above_prior is not None:
        if (is_call and above_prior) or (not is_call and not above_prior):
            scores["prior_close_aligned"] = w.get("prior_close_aligned", 0)
        else:
            scores["prior_close_aligned"] = 0
    else:
        scores["prior_close_aligned"] = 0

    # 6. Outside value area: extremes (Phase II finding)
    inside_va = context.get("vp_inside_value_area", None)
    if inside_va is False:
        scores["outside_value_area"] = w.get("outside_value_area", 0)
    elif inside_va is True:
        scores["outside_value_area"] = 0
    else:
        scores["outside_value_area"] = 0

    # Ordinary triggers already require high volume; confirmed range breaks
    # do not. New contexts explicitly measure it instead of granting all
    # confirmations an automatic 10 points. Missing legacy contexts retain
    # their historical behavior for reproducible comparisons.
    scores["volume_strength"] = (w.get("volume_strength", 0)
                                  if "volume_strength_pass" not in context
                                  or context["volume_strength_pass"] is True else 0)

    # 8. Near POC: fades at the magnet get points
    near_poc = context.get("vp_near_poc", None)
    if near_poc and is_fade:
        scores["near_poc"] = w.get("near_poc", 0)
    else:
        scores["near_poc"] = 0

    # 9-10. Experimental gates only. Absent from the baseline profile.
    if experimental:
        scores.update(_experimental_factors(signal_type, context, w, is_fade))

    # Experimental live-only vendor adjustments; baseline weights remain intact.
    # The caller explicitly marks recent live bars, never historical replay.
    # Vendor-agnostic: any provider filling the shared context contract works.
    gex = context.get("gex") or {}
    if (context.get("gex_score_eligible") is True
            and gex.get("_score_enabled") is True):
        if gex.get("_stale") is False and gex.get("gex_regime") in ("positive", "negative"):
            points = max(0, min(10, int(gex.get("_gex_points", 5))))
            aligned = (is_fade and gex["gex_regime"] == "positive") or (
                not is_fade and gex["gex_regime"] == "negative")
            scores["gex_structure"] = points if aligned else -points
        if gex.get("_flow_stale") is False:
            ndf, fep = gex.get("ndf"), gex.get("fep")
            spot = gex.get("gex_spot")
            long, short = gex.get("threshold_long"), gex.get("threshold_short")
            if all(v is not None for v in (ndf, fep, spot, long, short)):
                bullish = long > 0 and ndf >= long and spot > fep
                bearish = short < 0 and ndf <= short and spot < fep
                if bullish or bearish:
                    points = max(0, min(10, int(gex.get("_flow_points", 5))))
                    scores["options_flow"] = points if bullish == is_call else -points

        # Ladder-derived factors: distance to the flip, the magnet and the
        # nearest wall. These are what the GEX dashboard exposes, and the
        # ±5 regime/flow adjustments above do not see any of it.
        if gex.get("_stale") is False and gex.get("_ladder_enabled") is True:
            scores.update(_ladder_scores(signal_type, context, gex))

        # Structural factors: boundary side, wall/pit reward-to-risk, ladder
        # drift. Separate kill switch so they can be disabled independently of
        # the older ladder factors. Direction always comes from the signal
        # type; the ladder supplies conviction and reward-to-risk only.
        if (gex.get("_stale") is False
                and gex.get("_structure_enabled", True) is True):
            from src.engine.gex_structure import score_structure, structural_factors

            factors = structural_factors(
                gex,
                atr=context.get("atr") or context.get("atr5"),
                ladder_prev=gex.get("_ladder_prev"),
                drift_seconds=gex.get("_ladder_prev_seconds"),
            )
            context["gex_structural"] = factors
            scores.update(score_structure(
                signal_type, factors,
                drift_points=int(gex.get("_structure_drift_points", 4))))

        # NET GEX velocity. The absolute level says which regime we are in;
        # the rate of change says whether a squeeze is forming — which is what
        # preceded the 2026-10-26 ignition (NET GEX +0.6 -> +10bn in 8 min).
        # `_velocity_points` may be 0 to measure without affecting the score.
        if gex.get("_stale") is False:
            vel = _velocity_score(signal_type, gex)
            if vel:
                scores.update(vel)

    total = max(0, min(100, sum(scores.values())))
    tier = "A" if total >= 75 else ("B" if total >= 50 else "C")

    return QualityScore(total=total, breakdown=scores, tier=tier)


def _experimental_factors(
    signal_type: str, context: dict, w: dict[str, int], is_fade: bool,
) -> dict[str, int]:
    """The two new gates in the experimental profile. No-ops without data.

    1. Entry extension — the measured 'last candle' effect. Signals fired when
       price had already run from its mean (>= 1.5 ATR from EMA9) returned
       ~8 bps worse for breakouts. This vetoes the late entry directly, which
       no reweighting can do.
    2. Gamma regime — the literature's breakout filter. Breakouts need
       amplifying (negative-shape) gamma; pinning (mixed/positive) gamma caps
       them. Measured: mixed -12.4 vs negative -2.2 bps for breakouts.
    """
    out: dict[str, int] = {}

    ext = context.get("entry_extension_atr")
    if isinstance(ext, (int, float)) and not isinstance(ext, bool):
        pts = w.get("entry_not_extended", 0)
        if ext < EXTENSION_MILD_ATR:
            out["entry_not_extended"] = pts
        elif ext >= EXTENSION_STRONG_ATR:
            out["entry_not_extended"] = -pts
        else:
            out["entry_not_extended"] = 0

    gex = context.get("gex") or {}
    if not gex.get("_stale", True):
        shape = gex.get("gex_shape")
        pts = w.get("gamma_regime", 0)
        if shape in ("negative", "mixed", "positive"):
            if is_fade:
                out["gamma_regime"] = pts if shape in ("mixed", "positive") else -pts
            else:
                out["gamma_regime"] = pts if shape == "negative" else -pts
    return out


def _velocity_score(signal_type: str, gex: dict) -> dict[str, int]:
    """Score NET GEX rate-of-change.

    A rising NET GEX means call buying is arriving faster than existing gamma
    decays. That is the squeeze condition, and it leads price: on 2026-10-26
    NET GEX went +0.6bn -> +10.2bn between 10:07 and 10:20 while the momentum
    detector did not fire until 10:15.

    The magnitude is deliberately small and symmetric so it breaks ties rather
    than driving the decision. `_velocity_points` of 0 records the factor
    without changing any score — the measurement mode.
    """
    vel = gex.get("gex_velocity")
    if not isinstance(vel, (int, float)):
        return {}

    points = gex.get("_velocity_points")
    points = 6 if points is None else max(0, min(10, int(points)))
    samples = gex.get("gex_velocity_samples") or 0
    window = gex.get("gex_velocity_window") or 0

    # Require a real window and enough samples: a velocity from two frames a
    # second apart is noise.
    if samples < 3 or window < 60:
        return {"gex_velocity": 0}

    is_call = "CALL" in signal_type.upper()
    is_fade = "FADE" in signal_type.upper()

    # Thresholds in bn/min, chosen from the 2026-10-26 ignition (roughly
    # +1.0 bn/min sustained) and scaled down for a normal session.
    STRONG, MILD = 1.0, 0.25

    if vel >= STRONG:
        # Gamma being created fast: breakouts run, fades get run over.
        return {"gex_velocity": -points if is_fade else points}
    if vel <= -STRONG:
        # Gamma bleeding off: the pin is dissolving, dampening weakens.
        return {"gex_velocity": 0}
    if abs(vel) >= MILD:
        return {"gex_velocity": 0}
    return {"gex_velocity": 0}


def _ladder_scores(signal_type: str, context: dict, gex: dict) -> dict[str, int]:
    """Score the strike ladder: flip distance, magnet pull, wall blocks.

    Every factor is deliberately small so the baseline price factors still
    dominate. The goal is to break ties and veto bad entries, not to replace
    the momentum read — the ladder tells you where price is likely to stall,
    which the momentum factors cannot see.

    Returns only the keys that apply, so a missing ladder is a no-op.
    """
    ladder = gex.get("ladder") or []
    spot = gex.get("gex_spot")
    flip = gex.get("gex_flip")
    if not ladder or not isinstance(spot, (int, float)):
        return {}

    is_call = "CALL" in signal_type.upper()
    is_fade = "FADE" in signal_type.upper()
    out: dict[str, int] = {}

    def magnitude(b: dict) -> float:
        t = b.get("total")
        return abs(t) if isinstance(t, (int, float)) else 0.0

    pos = [b for b in ladder if isinstance(b.get("total"), (int, float))
           and b["total"] > 0]
    neg = [b for b in ladder if isinstance(b.get("total"), (int, float))
           and b["total"] < 0]
    magnet = max(pos, key=magnitude) if pos else None
    pit = min(neg, key=lambda b: b["total"]) if neg else None

    # 1. Flip distance — the regime is undefined right at the line, so a
    #    signal fired there is a coin flip rather than a setup.
    if isinstance(flip, (int, float)):
        gap = spot - flip
        if abs(gap) < 0.30:
            out["gex_flip_distance"] = -8          # straddling: no edge
        elif abs(gap) > 0.75:
            out["gex_flip_distance"] = 5           # clear regime
        else:
            out["gex_flip_distance"] = 0

    # 2. Magnet pull — reward an entry with a big positive level still ahead
    #    of it and room to run; penalise chasing once price is inside the
    #    magnet's own strike, where dealer hedging reverses.
    if magnet is not None and magnet["total"] >= 1_000e6:
        dist = magnet["strike"] - spot
        # 0.55 points is the practical floor: below that the dealer-hedging
        # reversal at the strike dominates and the pull stalls.
        room = 0.55 <= abs(dist) <= 3.0
        if is_call and not is_fade:
            if dist > 0 and room:
                out["gex_magnet_pull"] = 8         # target ahead, distance to travel
            elif -0.35 <= dist <= 0.35:
                out["gex_magnet_pull"] = -6        # entering at the pin: dampening
        elif is_call and is_fade:
            if dist > 0 and not room:
                out["gex_magnet_pull"] = 6         # fading into an exhausted magnet
        elif not is_call and not is_fade:
            if pit is not None and pit["strike"] < spot:
                d = spot - pit["strike"]
                if 1.0 <= d <= 3.0:
                    out["gex_magnet_pull"] = 8     # pit below, room to fall
        elif not is_call and is_fade:
            if (pit is not None and pit["strike"] < spot
                    and spot - pit["strike"] <= 0.4):
                out["gex_magnet_pull"] = 6         # fading into a defended pit

    # 3. Sandwiched — a big positive wall close overhead AND a big negative
    #    pit close underneath. Price is pinned between them; dealer hedging
    #    sells every push up and buys every dip, so a directional entry gets
    #    stopped out by noise. This vetoes far more than advice in the
    #    ±5-point regime/flow factors ever did.
    wall_near = None
    pit_near = None
    if pos:
        above = [b for b in pos if b["strike"] > spot]
        if above:
            w = min(above, key=lambda b: b["strike"])
            if (w["strike"] - spot) <= 1.0 and w["total"] >= 1_000e6:
                wall_near = w
    if neg:
        below = [b for b in neg if b["strike"] < spot]
        if below:
            v = max(below, key=lambda b: b["strike"])
            if (spot - v["strike"]) <= 1.0 and v["total"] <= -1_000e6:
                pit_near = v
    if wall_near is not None and pit_near is not None and not is_fade:
        out["gex_sandwiched"] = -12

    # 4. Wall block — a call bought straight into a large positive wall has
    #    dealer selling overhead; a put into a large pit has support.
    if is_call and not is_fade and pos:
        above = [b for b in pos if b["strike"] > spot]
        if above:
            w = min(above, key=lambda b: b["strike"])
            if (w["strike"] - spot) <= 0.25 and w["total"] >= 1_000e6:
                out["gex_wall_block"] = -6
    if not is_call and not is_fade and neg:
        below = [b for b in neg if b["strike"] < spot]
        if below:
            v = max(below, key=lambda b: b["strike"])
            if (spot - v["strike"]) <= 0.25 and v["total"] <= -1_000e6:
                out["gex_wall_block"] = -6

    return out


# ---------------------------------------------------------------------------
# Tier threshold helper
# ---------------------------------------------------------------------------

def tier_threshold(mode: str) -> int:
    """Minimum score needed for a tier ("A", "B", or "C")."""
    return {"A": 75, "B": 50, "C": 0}.get(mode, 0)
