"""The experimental scoring profile — proposal, not validation.

Locks in that the baseline is untouched by default and that the two new gates
fire in the direction the evidence supports, so the A/B is meaningful.
"""
from src.engine.scoring import (
    DEFAULT_WEIGHTS,
    EXPERIMENTAL_WEIGHTS,
    score_signal,
)


def ctx(*, regime="trending_down", extension=1.9, shape="mixed"):
    return {
        "regime": regime, "htf_15m_trend": "down", "session": "lunch",
        "above_vwap": False, "above_prior_close": False,
        "vp_inside_value_area": True, "gex_score_eligible": True,
        "entry_extension_atr": extension,
        "gex": {"_stale": False, "_score_enabled": True,
                "gex_regime": "negative", "gex_shape": shape,
                "_gex_points": 5, "_flow_points": 5,
                "_ladder_enabled": False, "_structure_enabled": False},
    }


def test_default_profile_is_baseline():
    assert score_signal("PUT_BREAKOUT", ctx()).total == \
        score_signal("PUT_BREAKOUT", ctx(), profile="baseline").total


def test_weights_both_sum_to_100():
    assert sum(DEFAULT_WEIGHTS.values()) == 100
    assert sum(EXPERIMENTAL_WEIGHTS.values()) == 100


def test_experimental_penalises_extended_entry():
    not_ext = score_signal("PUT_BREAKOUT", ctx(extension=0.4),
                           profile="experimental")
    extended = score_signal("PUT_BREAKOUT", ctx(extension=1.9),
                            profile="experimental")
    assert extended.breakdown["entry_not_extended"] < 0
    assert not_ext.breakdown["entry_not_extended"] > 0
    assert not_ext.total > extended.total


def test_experimental_penalises_pinning_gamma_for_breakouts():
    neg = score_signal("PUT_BREAKOUT", ctx(shape="negative"),
                       profile="experimental")
    mixed = score_signal("PUT_BREAKOUT", ctx(shape="mixed"),
                         profile="experimental")
    assert neg.breakdown["gamma_regime"] > 0
    assert mixed.breakdown["gamma_regime"] < 0
    assert neg.total > mixed.total


def test_experimental_favours_fades_in_pinning_gamma():
    fade = score_signal("PUT_FADE", ctx(shape="mixed"), profile="experimental")
    assert fade.breakdown.get("gamma_regime", 0) > 0


def test_baseline_ignores_the_new_gates():
    b = score_signal("PUT_BREAKOUT", ctx(extension=1.9, shape="mixed"))
    assert "entry_not_extended" not in b.breakdown
    assert "gamma_regime" not in b.breakdown


def test_experimental_noop_without_data():
    # No extension, no gex -> the new factors are absent, not zero-scored.
    bare = {"regime": "choppy", "session": "lunch"}
    e = score_signal("CALL_BREAKOUT", bare, profile="experimental")
    assert "entry_not_extended" not in e.breakdown
    assert "gamma_regime" not in e.breakdown


# ---------------------------------------------------------------------------
# The verdict gates (explain)
# ---------------------------------------------------------------------------


def verdict_ctx(**over):
    base = {
        "regime": "trending_down", "momentum": "building down",
        "session": "afternoon", "tier": "B", "score": 60,
        "gex": {"_stale": False, "gex_shape": "negative"},
    }
    base.update(over)
    return base


def test_baseline_verdict_unchanged_by_experimental_code():
    from src.runner.watch import explain

    v, _ = explain("PUT_BREAKOUT", verdict_ctx())
    assert v == "TAKE"


def test_experimental_skips_extended_breakout():
    from src.runner.watch import explain

    ctx = verdict_ctx(scoring_profile="experimental", entry_extension_atr=1.8)
    v, reasons = explain("PUT_BREAKOUT", ctx)
    assert v == "SKIP"
    assert any("last candle" in t for _, t in reasons)


def test_experimental_allows_non_extended_breakout():
    from src.runner.watch import explain

    ctx = verdict_ctx(scoring_profile="experimental", entry_extension_atr=0.4)
    v, _ = explain("PUT_BREAKOUT", ctx)
    assert v == "TAKE"


def test_experimental_holds_pinning_gamma_breakout_to_caution():
    from src.runner.watch import explain

    ctx = verdict_ctx(scoring_profile="experimental", entry_extension_atr=0.4,
                      gex={"_stale": False, "gex_shape": "mixed"})
    v, reasons = explain("PUT_BREAKOUT", ctx)
    assert v == "CAUTION"
    assert any("Pinning gamma" in t for _, t in reasons)


def test_experimental_fade_in_negative_gamma_held_to_caution():
    from src.runner.watch import explain

    ctx = verdict_ctx(regime="choppy", scoring_profile="experimental",
                      entry_extension_atr=0.4)
    v, _ = explain("PUT_FADE", ctx)
    assert v == "CAUTION"
