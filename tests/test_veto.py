"""Entry gates use observed obstacles and price risk, not gamma gravity."""
from copy import deepcopy

import pandas as pd

from src.engine.entry_geometry import gamma_room, structural_stop
from src.engine.veto import Veto, discretionary_vetoes, entry_decision, final_action


def context(*, call=True, shape="mixed"):
    return {"verdict": "TAKE", "entry_price": 100., "entry_stop": 99. if call else 101.,
            "entry_extension_atr": .3,
            "gex": {"_stale": False, "_ladder_stale": False, "gex_spot": 100.,
                    "gex_shape": shape, "ladder": [
                        {"strike": 95., "total": -5e9},
                        {"strike": 105., "total": 5e9}]}}


def test_negative_slope_below_is_not_a_directional_call_veto():
    ctx = context()
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "GO"


def test_positive_magnet_above_is_not_a_directional_put_veto():
    ctx = context(call=False)
    assert entry_decision("PUT_BREAKOUT", ctx)[0] == "GO"


def test_filter_significant_gamma_before_choosing_nearest():
    ctx = context()
    ctx["entry_stop"] = 96.
    ctx["gex"]["ladder"].extend([{"strike": 100.25, "total": .1e9},
                                  {"strike": 102., "total": 2e9}])
    room = gamma_room("CALL_BREAKOUT", ctx)
    assert room.obstacle == 102. and room.room_r == .5
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "NO"


def test_room_is_measured_against_stop_not_a_three_point_window():
    ctx = context()
    ctx["gex"]["ladder"].append({"strike": 102., "total": 2e9})
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "GO"  # 2R, despite <3 points
    ctx["entry_stop"] = 97.
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "NO"  # same wall, <1R


def test_put_obstacle_is_positive_support_not_negative_gamma():
    ctx = context(call=False)
    ctx["gex"]["ladder"].append({"strike": 99.5, "total": -5e9})
    assert entry_decision("PUT_BREAKOUT", ctx)[0] == "GO"
    ctx["gex"]["ladder"][-1]["total"] = 5e9
    assert entry_decision("PUT_BREAKOUT", ctx)[0] == "NO"


def test_mixed_shape_and_sandwich_are_context_not_automatic_blocks():
    ctx = context()
    ctx["entry_stop"] = 99.9
    ctx["gex"]["ladder"].extend([{"strike": 99.5, "total": -3e9},
                                  {"strike": 100.4, "total": 3e9}])
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "GO"
    assert any(v.severity == "warn" and "mixed" in v.text
               for v in discretionary_vetoes("CALL_BREAKOUT", ctx))


def test_stale_or_unknown_gamma_cannot_mean_verified_entry_go():
    for change in ({"_stale": True}, {"_ladder_stale": True}, {"_ladder_stale": None}):
        ctx = context()
        ctx["gex"].update(change)
        assert entry_decision("CALL_BREAKOUT", ctx)[0] == "WAIT"
        assert entry_decision("CALL_BREAKOUT", ctx, require_gex=False)[0] == "GO"
    ctx = context()
    ctx["entry_as_of"] = "2026-11-09 16:00:30"
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "WAIT"
    assert entry_decision("CALL_BREAKOUT", ctx, require_gex=False)[0] == "GO"


def test_risk_unknown_or_already_lost_is_not_clear():
    ctx = context()
    del ctx["entry_stop"]
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "WAIT"
    ctx["entry_stop"] = 101.
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "NO"


def test_extension_waits_and_ndf_conflict_does_not_veto():
    ctx = context()
    ctx["gex"].update(ndf=-1e8, _flow_stale=False)
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "GO"
    assert any("flow conflicts" in v.text for v in discretionary_vetoes("CALL_BREAKOUT", ctx))
    ctx["entry_extension_atr"] = 2.
    assert entry_decision("CALL_BREAKOUT", ctx)[0] == "WAIT"


def test_final_action_never_says_take_with_entry_no_or_wait():
    ctx = context()
    for setup in ("TAKE", "CAUTION", "SKIP"):
        for ext in (.3, 2.):
            for stale in (True, False):
                c = deepcopy(ctx)
                c.update(verdict=setup, entry_extension_atr=ext)
                c["gex"]["_stale"] = stale
                result = final_action("CALL_BREAKOUT", c)
                assert (result["verdict"] == "TAKE") == (result["entry_decision"] == "GO")


def test_stop_uses_only_completed_price_structure():
    bars = pd.DataFrame({"low": [99.]*21, "high": [101.]*21},
                        index=pd.date_range("2026-11-09 10:00", periods=21, freq="min"))
    bars.loc[bars.index[-1], "low"] = 1.  # still forming at 10:20:30
    stop = structural_stop(bars, "CALL_BREAKOUT", as_of="2026-11-09 10:20:30")
    assert stop["stop"] == 99.


def test_card_uses_final_action_without_rewriting_legacy_history():
    from scripts.signal_dashboard import recorded_verdict

    assert recorded_verdict({"verdict": "TAKE", "final_decision": {"verdict": "SKIP"}}) == "SKIP"
    assert recorded_verdict({"verdict": "TAKE", "score": 99}) == "TAKE"
    assert recorded_verdict({"score": 99}) == "UNKNOWN"


def test_veto_serialization():
    assert Veto("veto", "x").as_dict() == {"severity": "veto", "text": "x"}
