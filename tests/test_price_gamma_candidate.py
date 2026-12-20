from src.engine.price_gamma import PRICE_FACTORS, assess
from src.engine.scoring import score_signal


def context():
    return {"regime": "trending_up", "entry_extension_atr": .5, "entry_stop": 699.,
            "score_breakdown": {k: 10 for k in PRICE_FACTORS},
            "gex": {"_stale": False, "_ladder_stale": False, "_flow_stale": False,
                    "gex_spot": 700., "ndf": -1e8,
                    "ladder": [{"strike": 695., "total": -1e9}, {"strike": 705., "total": 2e9}]}}


def test_call_does_not_require_generic_score_threshold_or_ndf_agreement():
    ctx = context()
    ctx["score_breakdown"] = {k: 0 for k in PRICE_FACTORS}
    read = assess("CALL_BREAKOUT", ctx)
    assert read.verdict == "TAKE" and read.price_points == 0
    assert read.flow == "conflicts" and read.shadow_only


def test_call_obstacle_and_put_support_are_both_positive_gamma():
    ctx = context()
    ctx["gex"]["ladder"].append({"strike": 700.5, "total": 2e9})
    assert assess("CALL_BREAKOUT", ctx).verdict == "SKIP"
    ctx["regime"] = "trending_down"
    ctx["entry_stop"] = 701.
    ctx["gex"]["ladder"].append({"strike": 699.5, "total": -3e9})
    assert assess("PUT_BREAKOUT", ctx).verdict == "TAKE"
    ctx["gex"]["ladder"][-1]["total"] = 3e9
    assert assess("PUT_BREAKOUT", ctx).verdict == "SKIP"


def test_unverified_ladder_is_never_live_candidate_take():
    ctx = context()
    del ctx["gex"]["_ladder_stale"]
    assert assess("CALL_BREAKOUT", ctx).verdict == "CAUTION"
    assert assess("CALL_BREAKOUT", ctx, allow_unverified_ladder=True).verdict == "TAKE"
    assert assess("CALL_BREAKOUT", ctx, require_gamma=False).verdict == "TAKE"


def test_ready_five_minute_trend_can_resolve_one_minute_chop():
    ctx = context()
    ctx.update(regime="choppy", htf_5m_trend="up", htf_5m_ready=True)
    assert assess("CALL_BREAKOUT", ctx).verdict == "TAKE"
    ctx["htf_5m_ready"] = False
    assert assess("CALL_BREAKOUT", ctx).verdict == "CAUTION"


def test_qqq_point_thresholds_are_not_silently_applied_to_other_symbols():
    assert assess("CALL_BREAKOUT", context(), symbol="SPY").verdict == "CAUTION"


def test_new_volume_credit_requires_measured_strength():
    base = score_signal("CALL_BREAKOUT", {})
    weak = score_signal("CALL_BREAKOUT", {"volume_strength_pass": False})
    strong = score_signal("CALL_BREAKOUT", {"volume_strength_pass": True})
    unknown = score_signal("CALL_BREAKOUT", {"volume_strength_pass": None})
    assert base.total == strong.total == 10
    assert weak.total == unknown.total == 0


def test_htf_can_be_available_as_context_without_unvalidated_score_bonus():
    ctx = {"htf_15m_trend": "up", "htf_score_eligible": False}
    assert score_signal("CALL_BREAKOUT", ctx).breakdown["htf_aligned"] == 0
    ctx["htf_score_eligible"] = True
    assert score_signal("CALL_BREAKOUT", ctx).breakdown["htf_aligned"] == 15
