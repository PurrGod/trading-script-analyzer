"""Signal quality scoring — ranks signals 0–100 from context factors.

Combines all measured filters (regime, HTF, session, VWAP, prior close,
value area, volume) into a single quality score.  Higher scores reflect
signals that sit in contexts historically correlated with wins.

Weights are configurable.  Default weights represent a coarse starting
point to be validated in the backtest engine (Phase III methodology).
"""

from dataclasses import dataclass, field
from typing import Dict


# ---------------------------------------------------------------------------
# Default weights (coarse starting point — validated by train/test split)
# ---------------------------------------------------------------------------

DEFAULT_WEIGHTS: Dict[str, int] = {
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
# QualityScore
# ---------------------------------------------------------------------------

@dataclass
class QualityScore:
    """Score 0–100 with per-factor breakdown and tier."""

    total: int
    breakdown: Dict[str, int]
    tier: str  # "A" (>=75), "B" (50–74), "C" (<50)


# ---------------------------------------------------------------------------
# Scoring function
# ---------------------------------------------------------------------------

def score_signal(
    signal_type: str,
    context: dict,
    weights: Dict[str, int] | None = None,
) -> QualityScore:
    """Compute a weighted quality score for a trading signal.

    Args:
        signal_type: "CALL_FADE", "PUT_FADE", "CALL_BREAKOUT", "PUT_BREAKOUT".
        context: Dict of signal context flags from backtest replay.
        weights: Factor → points. Uses DEFAULT_WEIGHTS if None.

    Returns:
        QualityScore with total (0–100), breakdown dict, and tier label.
    """
    w = weights or DEFAULT_WEIGHTS
    scores: Dict[str, int] = {}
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
    if (htf == "up" and is_call) or (htf == "down" and not is_call):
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

    # 7. Volume strength: already a gate, proxy for conviction
    scores["volume_strength"] = w.get("volume_strength", 0)

    # 8. Near POC: fades at the magnet get points
    near_poc = context.get("vp_near_poc", None)
    if near_poc and is_fade:
        scores["near_poc"] = w.get("near_poc", 0)
    else:
        scores["near_poc"] = 0

    total = sum(scores.values())
    tier = "A" if total >= 75 else ("B" if total >= 50 else "C")

    return QualityScore(total=total, breakdown=scores, tier=tier)


# ---------------------------------------------------------------------------
# Tier threshold helper
# ---------------------------------------------------------------------------

def tier_threshold(mode: str) -> int:
    """Minimum score needed for a tier ("A", "B", or "C")."""
    return {"A": 75, "B": 50, "C": 0}.get(mode, 0)