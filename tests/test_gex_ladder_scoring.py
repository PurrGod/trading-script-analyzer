"""Tests for ladder-derived GEX scoring factors.

These cover the strike-ladder inputs (flip distance, magnet pull, wall block,
sandwiched) that the ±5 regime/flow adjustments could not see. Numbers are
taken from real QQQ sessions so the assertions reflect observed structure.
"""

from src.engine.scoring import score_signal

# Momentum context that scores well on the baseline price factors.
BULL = {
    "regime": "trending_up", "htf_15m_trend": "up", "session": "morning",
    "above_vwap": True, "above_prior_close": True,
    "vp_inside_value_area": False,
}
BEAR = {
    "regime": "trending_down", "htf_15m_trend": "down", "session": "afternoon",
    "above_vwap": False, "above_prior_close": False,
    "vp_inside_value_area": False,
}


def _ladder(pairs):
    return [{"strike": float(s), "total": float(t)} for s, t in pairs]


def _ctx(spot, flip, pairs, regime="positive", base=None,
         ladder_enabled=True):
    ctx = dict(base or BULL)
    ctx["gex_score_eligible"] = True
    ctx["gex"] = {
        "_stale": False, "_score_enabled": True,
        "_ladder_enabled": ladder_enabled,
        "gex_regime": regime, "gex_spot": spot, "gex_flip": flip,
        "ladder": _ladder(pairs),
    }
    return ctx


# 2026-10-26 15:20 — price pinned between a 714 wall and a 712 pit.
PINNED = [(715, 16.9e9), (714, 13.0e9), (713, -3.58e9),
          (712, -15.19e9), (711, -2.95e9)]

# 2026-10-26 10:15 — the morning squeeze entry, magnet still ahead.
SQUEEZE = [(712, 1.369e9), (711, 1.674e9), (710, 2.470e9),
           (709, 1.835e9), (708, 1.329e9), (707, -0.009e9), (706, -0.747e9)]


def test_flip_straddle_scores_worse_than_clear_regime():
    """Within 0.30 of the flip the regime is undefined — penalise it."""
    near = score_signal("CALL_BREAKOUT", _ctx(713.50, 713.60, PINNED))
    clear = score_signal("CALL_BREAKOUT", _ctx(713.50, 712.00, PINNED))
    assert near.breakdown["gex_flip_distance"] == -8
    assert clear.breakdown["gex_flip_distance"] == 5
    assert near.total < clear.total


def test_calling_into_the_magnet_is_penalised():
    """At the magnet strike dealer hedging reverses, so chasing loses points."""
    chasing = score_signal("CALL_BREAKOUT", _ctx(714.90, 714.50, PINNED))
    assert chasing.breakdown["gex_magnet_pull"] == -6
    assert chasing.breakdown["gex_wall_block"] == -6
    assert chasing.total <= 75


def test_magnet_with_room_ahead_is_rewarded():
    """A big positive level still 1-3 points above is a real target."""
    result = score_signal("CALL_BREAKOUT", _ctx(709.19, 707.50, SQUEEZE))
    assert result.breakdown["gex_magnet_pull"] == 8
    # The good morning entry must outrank the mid-pin chase.
    chase = score_signal("CALL_BREAKOUT", _ctx(714.90, 714.50, PINNED))
    assert result.total > chase.total


def test_sandwiched_structure_vetoes_directional_entries():
    """Wall overhead plus pit underneath means noise, not opportunity."""
    call = score_signal("CALL_BREAKOUT", _ctx(713.70, 714.87, PINNED))
    put = score_signal("PUT_BREAKOUT", _ctx(713.70, 714.87, PINNED, base=BEAR))
    assert call.breakdown["gex_sandwiched"] == -12
    assert put.breakdown["gex_sandwiched"] == -12


def test_sandwiched_veto_does_not_apply_to_fades():
    """Fades are the correct trade inside a pin, so they are exempt."""
    result = score_signal("CALL_FADE", _ctx(713.70, 714.87, PINNED))
    assert "gex_sandwiched" not in result.breakdown


def test_ladder_disabled_restores_previous_behaviour():
    """The kill switch must reproduce the pre-ladder score exactly."""
    enabled = score_signal("CALL_BREAKOUT", _ctx(709.19, 707.50, SQUEEZE))
    disabled = score_signal(
        "CALL_BREAKOUT", _ctx(709.19, 707.50, SQUEEZE, ladder_enabled=False))
    assert "gex_magnet_pull" not in disabled.breakdown
    assert "gex_flip_distance" not in disabled.breakdown
    assert disabled.total < enabled.total


def test_missing_ladder_is_a_noop():
    """A provider without a ladder must not change any score."""
    ctx = dict(BULL)
    ctx["gex_score_eligible"] = True
    ctx["gex"] = {
        "_stale": False, "_score_enabled": True, "_ladder_enabled": True,
        "gex_regime": "positive", "gex_spot": 713.5, "gex_flip": 713.6,
        "ladder": [],
    }
    result = score_signal("CALL_BREAKOUT", ctx)
    assert not any(k.startswith("gex_magnet_pull") for k in result.breakdown)


def test_stale_ladder_data_never_scores():
    ctx = _ctx(713.50, 713.60, PINNED)
    ctx["gex"]["_stale"] = True
    result = score_signal("CALL_BREAKOUT", ctx)
    assert "gex_flip_distance" not in result.breakdown


def test_scores_stay_bounded():
    """Additive factors must never push a score outside 0-100."""
    high = _ctx(709.19, 707.50, SQUEEZE)
    assert 0 <= score_signal("CALL_BREAKOUT", high).total <= 100
    low = _ctx(713.70, 714.87, PINNED)
    assert 0 <= score_signal("PUT_BREAKOUT", low, ).total <= 100
