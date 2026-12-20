from copy import deepcopy

import pandas as pd
import pytest

from scripts.backtest_timing_exits import (
    fixed_hold, forward_bars, pair_results, simulate_exit, strict_pairs, structural_levels,
)


def row(kind="CALL_BREAKOUT", start="2026-11-04 09:30", periods=180):
    bars = pd.DataFrame({"open": 100., "high": 100.5, "low": 99.5, "close": 100.},
                        index=pd.date_range(start, periods=periods, freq="min"))
    t = pd.Timestamp("2026-11-04 10:01:30", tz="America/New_York").tz_convert("UTC")
    return {"id": kind, "symbol": "QQQ", "type": kind, "bar": pd.Timestamp("2026-11-04 10:00"),
            "detected": t, "anchor": t.tz_convert("America/New_York").tz_localize(None).floor("min"),
            "entry": 100., "day": "2026-11-04", "bars": bars,
            "ctx": {"detected_at": t.isoformat(), "repair": {"gex_reconstructed_fields": []},
                    "gex": {"_stale": False, "_data_as_of": (t-pd.Timedelta(seconds=1)).isoformat(),
                            "ladder": [{"strike": 101., "total": 2e9}]}}}


def test_horizon_starts_after_detection_minute():
    r = row()
    bars = forward_bars(r, 5)
    assert bars.index[0] == pd.Timestamp("2026-11-04 10:02")
    assert bars.index[-1] == pd.Timestamp("2026-11-04 10:06")
    r["bars"].loc[pd.Timestamp("2026-11-04 10:01"), "high"] = 9999.
    result = fixed_hold(r, 5)
    assert result["mfe_bps"] == pytest.approx(50.)
    assert result["exit_time"] == "2026-11-04 10:07:00"


def test_gaps_and_afterhours_do_not_complete_horizon():
    r = row()
    r["bars"] = r["bars"].drop(pd.Timestamp("2026-11-04 10:04"))
    assert fixed_hold(r, 5) is None
    r = row(start="2026-11-04 15:00")
    r["anchor"] = pd.Timestamp("2026-11-04 15:57")
    assert fixed_hold(r, 5) is None


def test_stop_levels_do_not_use_detection_or_future_candles():
    r = row()
    levels, error = structural_levels(r)
    assert error is None and levels["stop"] == 99.5
    r["bars"].loc[r["anchor"]:, "low"] = 1.
    later, error = structural_levels(r)
    assert later["stop"] == levels["stop"]
    r["ctx"]["repair"]["gex_reconstructed_fields"] = ["ladder"]
    no_target, error = structural_levels(r)
    assert error is None and no_target["target"] is None
    assert no_target["target_unavailable"] == "no_original_usable_target_snapshot"


def test_intrabar_ambiguity_uses_stop_first():
    r = row()
    r["bars"].loc["2026-11-04 10:02", ["open", "low", "high"]] = [100., 98., 102.]
    result = simulate_exit(r, {"stop": 99., "target": 101.})
    assert result["reason"] == "stop"
    assert result["same_bar_ambiguous"]
    assert result["return_bps"] == pytest.approx(-100.)


def test_stop_gap_fills_at_open_not_stale_stop():
    r = row()
    r["bars"].loc["2026-11-04 10:02", "open"] = 97.
    result = simulate_exit(r, {"stop": 99., "target": 101.})
    assert result["reason"] == "stop_gap"
    assert result["exit_price"] == 97.


def test_target_and_stop_only_are_distinct_fixed_rules():
    r = row()
    r["bars"].loc["2026-11-04 10:02", "high"] = 102.
    levels = {"stop": 99., "target": 101.}
    assert simulate_exit(r, levels)["reason"] == "target"
    assert simulate_exit(r, levels, with_target=False)["reason"] == "time"


def test_exact_same_break_pair_and_common_endpoint():
    a = row()
    a["bars"].loc[:"2026-11-04 09:59", "high"] = 99.
    a["detected"] = a["detected"] - pd.Timedelta(minutes=1)
    a["anchor"] -= pd.Timedelta(minutes=1)
    b = deepcopy(a)
    b.update(id="confirmed", type="CALL_BREAKOUT_CONFIRMED", bar=a["bar"]+pd.Timedelta(minutes=1),
             detected=a["detected"]+pd.Timedelta(minutes=1), anchor=a["anchor"]+pd.Timedelta(minutes=1), entry=100.2)
    pairs, failures = strict_pairs([a, b])
    assert len(pairs) == 1 and not failures
    assert pairs[0]["level"] == 99.
    assert pairs[0]["delay_seconds"] == 60.
    assert pairs[0]["entry_deterioration_bps"] == pytest.approx(20.)
    result, detail = pair_results(pairs)
    assert result["5"]["common_exit_early"]["mean_bps"] == 0.
    assert result["5"]["common_exit_confirmed"]["mean_bps"] < 0.
    a["bar"] -= pd.Timedelta(minutes=1)
    assert strict_pairs([a, b])[0] == []
