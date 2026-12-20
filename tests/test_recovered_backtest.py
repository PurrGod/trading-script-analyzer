from copy import deepcopy

import pandas as pd

from scripts.backtest_recovered import (
    Variant, cluster_interval, evaluate, filter_rows, flow_fit, gamma_fit, nonoverlapping,
    paired_profiles, room_fit, summarize, variants,
)


def row(kind="CALL_BREAKOUT", value=10., day="2026-11-02"):
    t = pd.Timestamp(f"{day} 15:00", tz="UTC")
    return {"id": f"{kind}:{day}", "type": kind, "symbol": "QQQ", "day": day,
            "detected": t, "end": t + pd.Timedelta(minutes=31), "return_bps": value,
            "price_score": 60, "mfe_atr": 1., "mae_atr": .5,
            "ctx": {"detected_at": t.isoformat(), "repair": {"audit_line": 1},
                    "verdict_baseline": "TAKE", "verdict_experimental": "CAUTION",
                    "gex": {"_stale": False, "_data_as_of": (t - pd.Timedelta(seconds=1)).isoformat(),
                            "_flow_stale": False, "_flow_as_of": (t - pd.Timedelta(seconds=1)).isoformat(),
                            "gex_regime": "negative", "gex_spot": 700., "ndf": 100.,
                            "ladder": [{"strike": 701., "total": 2e9}]}}}


def test_gamma_is_setup_fit_not_direction():
    r = row()
    assert gamma_fit(r) is True
    assert gamma_fit(row("PUT_BREAKOUT")) is True
    r["type"] = "CALL_FADE"
    assert gamma_fit(r) is False
    r["ctx"]["gex"]["gex_regime"] = "positive"
    assert gamma_fit(r) is True


def test_call_only_date_exclusion_does_not_change_thresholds():
    rows = [row(), row("PUT_BREAKOUT"), row(day="2026-11-05"), row("CALL_FADE")]
    selected = filter_rows(rows, direction="CALL", exclude_dates=["2026-11-05"])
    assert len(selected) == 2
    assert all("CALL" in r["type"] and r["day"] != "2026-11-05" for r in selected)


def test_stale_future_and_reconstructed_fields_are_unavailable():
    r = row()
    r["ctx"]["gex"]["_stale"] = True
    assert gamma_fit(r) is None
    r = row()
    r["ctx"]["gex"]["_data_as_of"] = (r["detected"] + pd.Timedelta(seconds=1)).isoformat()
    assert gamma_fit(r) is None
    r = row()
    r["ctx"]["repair"]["gex_reconstructed_fields"] = ["gex_regime"]
    assert gamma_fit(r) is None


def test_room_uses_positive_support_not_negative_put_pit():
    r = row("PUT_BREAKOUT")
    r["ctx"]["gex"]["ladder"] = [{"strike": 699., "total": -5e9}]
    assert room_fit(r) is True
    r["ctx"]["gex"]["ladder"][0]["total"] = 5e9
    assert room_fit(r) is False
    r["ctx"]["repair"]["gex_reconstructed_fields"] = ["ladder"]
    assert room_fit(r) is None


def test_flow_missing_not_treated_as_zero_or_a_pass():
    r = row()
    assert flow_fit(r) is True
    r["ctx"]["gex"]["ndf"] = None
    assert flow_fit(r) is None


def test_common_cohort_excludes_missing_before_calculating_lift():
    rows = [row(value=10.), row(value=-10.), row(value=999.)]
    rows[0]["id"], rows[1]["id"], rows[2]["id"] = "a", "b", "c"
    gate = lambda r: None if r["id"] == "c" else r["id"] == "a"
    result, membership = evaluate(rows, Variant("test", "test", lambda r: True, gate), ["2026-11-02"])
    assert result["missing_n"] == 1
    assert result["common_parent"]["mean_bps"] == 0
    assert result["lift_vs_common_parent_bps"] == 10
    assert membership["c"] == "unavailable"


def test_combination_does_not_hide_missing_when_first_gate_fails():
    r = row()
    r["ctx"]["gex"]["gex_regime"] = "positive"  # false gamma fit
    r["ctx"]["gex"].pop("ladder")
    combo = next(v for v in variants() if v.name == "price_gamma_room")
    assert combo.gate(r) is None


def test_nonoverlap_uses_actual_detection_and_horizon():
    a = row()
    b = deepcopy(a)
    b["id"] = "later"
    b["detected"] += pd.Timedelta(minutes=2)
    c = deepcopy(a)
    c["id"] = "free"
    c["detected"] = a["end"]
    assert [r["id"] for r in nonoverlapping([c, b, a])] == [a["id"], "free"]


def test_profile_comparison_requires_both_verdicts():
    a, b = row(), row("PUT_BREAKOUT")
    b["ctx"].pop("verdict_experimental")
    result = paired_profiles([a, b])
    assert result["baseline_only"]["n"] == 1
    assert sum(x["n"] for x in result.values()) == 1


def test_summary_and_session_interval_are_deterministic():
    import json
    data = [row(value=10.), row(value=-5., day="2026-11-03")]
    assert summarize(data)["mean_bps"] == 2.5
    json.dumps(summarize(data), allow_nan=False)
    assert cluster_interval(data, ["2026-11-02", "2026-11-03"]) == cluster_interval(data, ["2026-11-02", "2026-11-03"])
    assert cluster_interval(data[:1], ["2026-11-02", "2026-11-03"]) is None
