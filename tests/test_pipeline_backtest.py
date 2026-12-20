import json
from copy import deepcopy

import pandas as pd
import pytest

from scripts.backtest_pipeline import decisions, execute_book, exit_trade, geometry
from src.data.gex_history_replay import HistoryGexReplay


def event(direction="CALL", when="2026-11-09 10:00"):
    bars = pd.DataFrame({"open": 100., "high": 100.5, "low": 99.5, "close": 100.},
                        index=pd.date_range("2026-11-09 09:00", periods=600, freq="min"))
    return {"id": direction+when, "type": direction+"_BREAKOUT", "direction": direction,
            "day": "2026-11-09", "entry_time": pd.Timestamp(when), "entry": 100.,
            "bars": bars, "ctx": {},
            "geometry": {"stop": 99. if direction == "CALL" else 101., "target": None},
            "decisions": {"price_only": {"take": True}}}


def test_combined_book_never_opens_overlapping_call_and_put():
    a, b = event(), event("PUT", "2026-11-09 10:01")
    result, trades = execute_book([a, b], "price_only", "fixed_5m")
    assert result["signals_eligible"] == 2
    assert len(trades) == 1 and trades[0]["direction"] == "CALL"
    assert execute_book([a, b], "price_only", "fixed_5m", "PUT")[0]["n"] == 1


def test_structural_put_stop_gap_fills_at_worse_open():
    e = event("PUT")
    e["bars"].loc["2026-11-09 10:01", "open"] = 103.
    result = exit_trade(e, "structural_stop")
    assert result["reason"] == "stop_gap"
    assert result["exit_price"] == 103.
    assert result["return_bps"] == pytest.approx(-300.)


def test_stop_target_ambiguity_is_stop_first_for_both_directions():
    for direction in ("CALL", "PUT"):
        e = event(direction)
        e["geometry"]["target"] = 101. if direction == "CALL" else 99.
        e["bars"].loc["2026-11-09 10:00", ["high", "low"]] = [102., 98.]
        result = exit_trade(e, "structural_stop_target")
        assert result["reason"] == "stop"
        assert result["ambiguous_stop_first"]
        assert result["return_bps"] == pytest.approx(-100.)


def test_position_closes_at_session_end_and_missing_prices_are_not_interpolated():
    e = event(when="2026-11-09 15:50")
    result = exit_trade(e, "fixed_60m")
    assert result["exit_time"] == pd.Timestamp("2026-11-09 16:00")
    assert result["reason"] == "session_close"
    e["bars"] = e["bars"].drop("2026-11-09 15:55")
    with pytest.raises(ValueError, match="missing price"):
        exit_trade(e, "fixed_60m")


def test_price_only_entry_decision_cannot_read_gamma_or_ndf():
    ctx = {"regime": "trending_up", "momentum": "building up", "session": "morning",
           "above_vwap": True, "above_prior_close": True, "entry_extension_atr": .2,
           "volume_strength_pass": True, "score_baseline_profile": 75,
           "entry_stop": 98., "entry_price": 100.,
           "tier_baseline_profile": "A", "verdict_baseline": "TAKE",
           "gex": {"_stale": False, "_ladder_stale": False,
                   "gex_spot": 100., "gex_regime": "positive",
                   "ladder": [{"strike": 101., "total": 2e9}]}}
    first = decisions("CALL_BREAKOUT", ctx)
    assert first["price_only"]["take"]
    assert first["weighted_price_gamma"]["setup_headline"] == "TAKE"
    assert not first["weighted_price_gamma"]["take"]  # final action honors the risk gate
    assert not first["weighted_entry_go"]["take"]  # hidden entry gate blocks the same setup
    changed = deepcopy(ctx)
    changed["gex"] = {"_stale": False, "ndf": -1e15, "gex_spot": 900., "ladder": []}
    assert decisions("CALL_BREAKOUT", changed)["price_only"] == first["price_only"]


def test_geometry_uses_no_future_prices():
    e = event()
    initial = geometry(e)
    e["bars"].loc[e["entry_time"]:, "low"] = 1.
    assert geometry(e) == initial


def test_history_replay_preserves_source_clocks_and_never_uses_future(tmp_path):
    gex = {"ticker": "QQQ", "ts_iso": "2026-11-09T10:00:00-05:00",
           "spot": 100., "net_exposure": -1e9,
           "bars": [{"strike": 101., "calls": 2e9, "puts": -1e9, "total": 1e9}]}
    flow = {"ticker": "QQQ", "ts": "2026-11-09T10:00:05-05:00", "ndf": 1e7}
    gp, fp = tmp_path/"gex.json", tmp_path/"flow.json"
    gp.write_text(json.dumps({"data": [gex]}))
    fp.write_text(json.dumps({"data": [flow]}))
    reader = HistoryGexReplay("QQQ", gp, fp)
    before = reader.at("2026-11-09 09:59:59", price=100.)
    assert before["_stale"] and before["_flow_stale"]
    actual = reader.at("2026-11-09 10:00:00", price=100.)
    assert not actual["_stale"] and not actual["_ladder_stale"]
    assert actual["_flow_stale"]  # future flow print cannot be consumed
    later = reader.at("2026-11-09 10:00:10", price=100.)
    assert not later["_flow_stale"]
    assert reader.provider.client is None
    with pytest.raises(ValueError, match="chronologically"):
        reader.at("2026-11-09 09:59:59", price=100.)


async def test_live_watch_rejects_historical_input_injection():
    from src.runner.watch import _load_today

    with pytest.raises(ValueError, match="cannot be injected"):
        await _load_today("QQQ", live=True, replay_bars=pd.DataFrame())
