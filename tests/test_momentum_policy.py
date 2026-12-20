"""Operational correctness, not evidence of profitable trading."""

import pandas as pd
import pytest

from src.engine.decision import decide
from src.engine.entry_geometry import gamma_room
from src.engine.location import location_context, observed_profile
from src.engine.momentum_setups import detect_price_setups, post_trigger_state


def price_bars():
    bars = pd.DataFrame({"open": 99.8, "high": 100., "low": 99.4,
                         "close": 99.9, "volume": 1000.},
                        index=pd.date_range("2026-11-09 10:00", periods=23, freq="min"))
    bars.loc[bars.index[-1]] = [99.9, 100.3, 99.8, 100.2, 1600.]
    return bars


def extend(bars, values):
    out = bars.copy()
    out.loc[out.index[-1]+pd.Timedelta(minutes=1)] = values
    return out


def mirror(bars):
    out = bars.copy()
    out["open"], out["close"] = 200-bars.open, 200-bars.close
    out["high"], out["low"] = 200-bars.low, 200-bars.high
    return out


def detected(bars, symbol="QQQ", **kwargs):
    return detect_price_setups(bars, symbol, as_of=bars.index[-1]+pd.Timedelta(minutes=1),
                               atr=1., **kwargs)


@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "NVDA", "AAPL", "MSFT", "TSLA"])
def test_real_boundary_break_without_squeeze_or_rsi(symbol):
    found = detected(price_bars(), symbol)
    assert len(found) == 1
    signal = found[0]
    assert signal.symbol == symbol
    assert signal.signal_type.value == "CALL_PRICE_BREAKOUT"
    assert signal.indicator_snapshot["boundary"] == 100.
    assert signal.indicator_snapshot["closed_bar_guard"]
    assert signal.timestamp.utcoffset().total_seconds() == 0


def test_put_break_is_direction_symmetric():
    signal = detected(mirror(price_bars()))[0]
    assert signal.signal_type.value == "PUT_PRICE_BREAKOUT"
    assert signal.indicator_snapshot["direction"] == "down"
    assert signal.indicator_snapshot["boundary"] == 100.


def test_forming_or_future_break_is_never_a_completed_trigger():
    bars = price_bars()
    clock = bars.index[-1] + pd.Timedelta(seconds=59)
    assert detect_price_setups(bars, "QQQ", as_of=clock) == []
    assert detected(bars) == detect_price_setups(
        extend(bars, [100.2, 999., 1., 900., 1e9]), "QQQ",
        as_of=bars.index[-1]+pd.Timedelta(minutes=1))


def test_utc_and_et_inputs_detect_identically():
    bars = price_bars()
    utc = bars.copy()
    utc.index = utc.index.tz_localize("America/New_York").tz_convert("UTC")
    assert detected(bars) == detected(utc)


@pytest.mark.parametrize("invalid", ["gap", "duplicate", "nan", "bad_ohlc", "negative_volume"])
def test_bad_price_inputs_cannot_create_an_event(invalid):
    bars = price_bars()
    if invalid == "gap":
        bars = bars.drop(bars.index[10])
    elif invalid == "duplicate":
        bars.index = bars.index[:-1].append(bars.index[-2:-1])
    elif invalid == "nan":
        bars.iloc[-1, 0] = float("nan")
    elif invalid == "bad_ohlc":
        bars.iloc[-1, 1] = 90.
    else:
        bars.iloc[-1, -1] = -1.
    assert detected(bars) == []


def test_existing_run_does_not_fire_on_every_new_high():
    bars = extend(price_bars(), [100.2, 100.6, 100.1, 100.5, 1600.])
    assert detected(bars) == []


@pytest.mark.parametrize("put", [False, True])
def test_retest_uses_original_boundary_and_resumption(put):
    bars = extend(price_bars(), [100.2, 100.25, 100.02, 100.1, 900.])
    assert detected(mirror(bars) if put else bars) == []
    bars = extend(bars, [100.1, 100.5, 100.08, 100.4, 1600.])
    signal = detected(mirror(bars) if put else bars)[0]
    assert signal.signal_type.value == ("PUT_" if put else "CALL_") + "PULLBACK_CONTINUATION"
    assert signal.indicator_snapshot["boundary"] == 100.
    assert "10:22" in signal.indicator_snapshot["break_bar_ts"]


def context():
    return {
        "decision_policy": "momentum_v1", "setup_kind": "price_range_breakout",
        "entry_as_of": "2026-11-09 10:23:10", "entry_price": 100.2,
        "execution_reference_price": 100.2, "entry_stop": 99.4,
        "entry_path_contiguous": True, "entry_path_stop_lost": False,
        "entry_extension_atr": .3, "entry_min_gamma": 1e9,
        "regime": "trending_up", "indicator_snapshot": detected(price_bars())[0].indicator_snapshot,
        "gex": {"_stale": False, "_ladder_stale": False, "gex_spot": 999.,
                "_data_as_of": "2026-11-09T10:23:00-05:00",
                "_ladder_as_of": "2026-11-09T10:23:00-05:00",
                "ladder": [{"strike": 95., "total": -5e9},
                           {"strike": 105., "total": 5e9}]},
    }


def test_new_decision_ignores_legacy_scores_counts_velocity_ndf():
    ctx = context()
    original = decide("CALL_PRICE_BREAKOUT", ctx)
    assert original["entry_decision"] == "GO"
    assert original["risk"]["entry"] == 100.2  # never use the map's spot
    ctx.update(score=0, tier="C", setup_verdict="SKIP", verdict="SKIP",
               scoring_profile="experimental")
    ctx["gex"].update(gex_shape="positive", gex_velocity=-100., ndf=-1e20, gex_flip=100.2)
    assert decide("CALL_PRICE_BREAKOUT", ctx) == original


def test_new_explain_never_calls_legacy_interpreters(monkeypatch):
    from src.runner import watch

    def forbidden(*args, **kwargs):
        raise AssertionError("legacy interpretation used")

    for name in ("explain_setup", "gex_alignment", "gex_velocity_read", "gex_asymmetry"):
        monkeypatch.setattr(watch, name, forbidden)
    assert watch.explain("CALL_PRICE_BREAKOUT", context())[0] == "TAKE"


@pytest.mark.parametrize("source", ["_data_as_of", "_ladder_as_of"])
@pytest.mark.parametrize("stamp", [None, "invalid", "2026-11-09 10:20", "2026-11-09 10:24"])
def test_missing_stale_or_future_source_clock_is_wait(source, stamp):
    ctx = context()
    ctx["gex"][source] = stamp
    assert decide("CALL_PRICE_BREAKOUT", ctx)["entry_decision"] == "WAIT"


@pytest.mark.parametrize("change", [{"_stale": True}, {"_ladder_stale": True},
                                    {"_ladder_stale": None}, {"ladder": []}])
def test_unavailable_gamma_is_not_open_space(change):
    ctx = context()
    ctx["gex"].update(change)
    assert decide("CALL_PRICE_BREAKOUT", ctx)["entry_decision"] == "WAIT"
    assert decide("CALL_PRICE_BREAKOUT", ctx, require_gex=False)["entry_decision"] == "GO"


def test_symbol_floor_must_be_explicit_and_filter_precedes_nearest():
    ctx = context()
    ctx["entry_min_gamma"] = None
    assert decide("CALL_PRICE_BREAKOUT", ctx)["entry_decision"] == "WAIT"
    ctx["entry_min_gamma"] = 1e9
    ctx["gex"]["ladder"].extend([{"strike": 100.25, "total": .1e9},
                                   {"strike": 100.5, "total": 2e9}])
    result = decide("CALL_PRICE_BREAKOUT", ctx)
    assert result["entry_decision"] == "NO"
    assert result["risk"]["obstacle"] == 100.5
    assert gamma_room("CALL_PRICE_BREAKOUT", ctx, min_gamma=3e9).state == "clear"


@pytest.mark.parametrize("changes,action", [
    ({"entry_as_of": "2026-11-09 10:26"}, "WAIT"),
    ({"entry_as_of": "2026-11-09 10:22"}, "WAIT"),
    ({"entry_extension_atr": 1.5}, "WAIT"),
    ({"execution_reference_price": 99.8}, "WAIT"),
    ({"execution_reference_price": 99.3}, "NO"),
    ({"entry_stop": None}, "WAIT"),
    ({"volume_skip_reason": "dying volume"}, "NO"),
])
def test_validity_structure_and_extension(changes, action):
    ctx = context()
    ctx.update(changes)
    result = decide("CALL_PRICE_BREAKOUT", ctx)
    assert result["entry_decision"] == action
    assert (result["verdict"] == "TAKE") == (action == "GO")


def test_research_stream_can_never_authorize_a_main_entry():
    ctx = context()
    ctx["setup_kind"] = "squeeze_breakout"
    result = decide("CALL_BREAKOUT", ctx)
    assert result["stream"] == "research" and result["verdict"] == "CAUTION"
    assert result["management"]["mandatory_hold_minutes"] is None


def test_frozen_decision_not_recomputed_when_displaying(monkeypatch):
    from src.runner.watch import explain

    ctx = context()
    ctx["final_decision"] = decide("CALL_PRICE_BREAKOUT", ctx)
    ctx.update(entry_stop=500., score=0)
    assert explain("CALL_PRICE_BREAKOUT", ctx)[0] == "TAKE"


def test_profile_grid_alignment_and_volume_conservation():
    bars = price_bars()
    bars[["high", "low"]] = 100.10
    profile = observed_profile(bars, bin_size=.25)
    assert profile["poc"] == 100.125
    assert profile["total_volume"] == bars.volume.sum()
    assert profile["val"] == 100. and profile["vah"] == 100.25
    assert profile["approximate"]


def test_profile_value_area_expands_contiguously_from_poc():
    bars = price_bars().iloc[:3].copy()
    bars[["high", "low"]] = [[100., 100.], [101., 101.], [102., 102.]]
    bars["volume"] = [1000., 1., 900.]
    profile = observed_profile(bars, bin_size=1.)
    assert profile["val"] == 100. and profile["vah"] == 103.
    assert profile["value_area_volume"] >= .7*profile["total_volume"]
    assert profile["total_volume"] == 1901.


def test_profile_zero_or_invalid_volume_is_unavailable():
    bars = price_bars()
    bars["volume"] = 0.
    assert observed_profile(bars, bin_size=.1) is None
    bars.iloc[-1, -1] = float("nan")
    assert observed_profile(bars, bin_size=.1) is None


def test_zero_volume_trigger_cannot_create_price_setup():
    bars = price_bars()
    bars.iloc[-1, -1] = 0.
    assert detected(bars) == []


def test_live_profile_relay_uses_same_corrected_grid(tmp_path, monkeypatch):
    import json

    from src.runner.watch import _write_vp_state

    monkeypatch.chdir(tmp_path)
    bars = price_bars()
    bars[["high", "low"]] = 100.10
    bars.attrs["profile_bin_size"] = .25
    _write_vp_state("SPY", bars, "2026-11-09")
    payload = json.loads((tmp_path/"data"/"vp_live_SPY.json").read_text())
    assert payload["poc"] == 100.125
    assert payload["method"] == "ohlcv_uniform_grid_v1" and payload["approximate"]


def test_location_is_causal_scoped_and_advisory_not_a_gate():
    bars = price_bars()
    clock = "2026-11-09 10:23"
    first = location_context(bars, "CALL_PRICE_BREAKOUT", as_of=clock,
                             entry=100.2, risk=.8, atr=1.)
    later = extend(bars, [100., 999., 1., 100., 1e9])
    assert location_context(later, "CALL_PRICE_BREAKOUT", as_of=clock,
                            entry=100.2, risk=.8, atr=1.) == first
    profile = first["profiles"]["current_rth"]
    assert profile["coverage"] == "partial_observed_session"
    assert first["advisory_only"]
    assert "path_clear_up" not in profile
    ctx = context()
    original = decide("CALL_PRICE_BREAKOUT", ctx)
    ctx["location"] = first
    assert decide("CALL_PRICE_BREAKOUT", ctx)["verdict"] == original["verdict"]


def test_prior_session_never_borrows_later_bars_and_partial_is_labelled():
    prior = price_bars()
    current = price_bars().copy()
    current.index += pd.Timedelta(days=1)
    bars = pd.concat([prior, current])
    loc = location_context(bars, "CALL_PRICE_BREAKOUT", as_of="2026-11-10 10:23",
                           entry=100.2, risk=.8, atr=1.)
    profile = loc["profiles"]["prior_rth"]
    assert profile["coverage"] == "partial_observed_session"
    assert profile["last_bar"].startswith("2026-11-09")


def test_configuration_does_not_apply_qqq_floor_to_every_symbol():
    from pydantic import ValidationError

    from src.config import Settings

    settings = Settings(_env_file=None)
    assert set(settings.entry_gamma_min_by_symbol) == {"SPY", "QQQ"}
    with pytest.raises(ValidationError):
        Settings(_env_file=None, entry_gamma_min_by_symbol={"NVDA": -1})


def test_fill_recheck_does_not_authorize_a_lost_boundary():
    from scripts.backtest_momentum import fill_decisions

    signal = {"type": "CALL_PRICE_BREAKOUT", "ctx": context()}
    result = fill_decisions(signal, pd.Timestamp("2026-11-09 10:23"), 99.8)
    assert not result["momentum_price_only"]["take"]
    assert not result["momentum_price_gamma"]["take"]
    assert signal["ctx"]["execution_reference_price"] == 100.2


@pytest.mark.parametrize("put", [False, True])
def test_intrabar_stop_touch_cannot_revive_an_old_setup_on_recovery(put):
    bars = price_bars()
    origin = bars.index[-1]
    bars = extend(bars, [100.2, 100.3, 99.3, 100.2, 1000.])
    state = post_trigger_state(mirror(bars) if put else bars, trigger_bar=origin,
                               as_of=origin+pd.Timedelta(minutes=1, seconds=20),
                               stop=100.6 if put else 99.4, direction="down" if put else "up",
                               include_observed_forming=True)
    assert state["entry_path_contiguous"] and state["entry_path_stop_lost"]
    ctx = context()
    ctx.update(state)
    assert decide("CALL_PRICE_BREAKOUT", ctx)["entry_decision"] == "NO"
    # The trigger candle's own low/high is not a post-entry stop event.
    only_trigger = post_trigger_state(price_bars(), trigger_bar=origin,
                                       as_of=origin+pd.Timedelta(minutes=1),
                                       stop=99.8, direction="up")
    assert not only_trigger["entry_path_stop_lost"]
    # Saved final OHLC for the next minute is NOT an observed intrabar path
    # at its opening timestamp. Historical calls default to completed bars.
    offline = post_trigger_state(bars, trigger_bar=origin,
                                  as_of=origin+pd.Timedelta(minutes=1),
                                  stop=99.4, direction="up")
    assert not offline["entry_path_stop_lost"]


def test_research_visibility_never_hides_legacy_cards(monkeypatch):
    from scripts.signal_dashboard import research_record
    from src.config import settings
    from src.runner.watch import _visible_signal

    monkeypatch.setattr(settings, "signal_show_research", False)
    final = {"policy": "momentum_v1", "stream": "research"}
    assert research_record({"features": {"final_decision": final}})
    assert not research_record({"verdict": "TAKE", "type": "CALL_BREAKOUT"})
    signal = {"ctx": {"decision_policy": "momentum_v1", "signal_stream": "research"}}
    assert not _visible_signal(signal)
    monkeypatch.setattr(settings, "signal_show_research", True)
    assert _visible_signal(signal)


@pytest.mark.parametrize("failure", ["none", "location", "legacy", "decision"])
async def test_native_offline_pipeline_and_fail_closed(monkeypatch, failure):
    from types import SimpleNamespace

    import src.engine.decision as decision
    import src.engine.location as location
    import src.engine.regime as regime
    from src.runner import watch

    bars = pd.DataFrame({"open": 99.8, "high": 100., "low": 99.4,
                         "close": 99.9, "volume": 1000.},
                        index=pd.date_range("2026-11-09 09:00", periods=123, freq="min"))
    bars.loc[bars.index[-1]] = [99.9, 100.3, 99.8, 100.2, 1600.]

    class Replay:
        def at(self, as_of, **kwargs):
            gamma = context()["gex"]
            stamp = pd.Timestamp(as_of).tz_localize("America/New_York").isoformat()
            gamma.update(_data_as_of=stamp, _ladder_as_of=stamp, _replay_valid=True)
            return gamma

    def forbidden(*args, **kwargs):
        raise AssertionError("offline replay touched a live path")

    monkeypatch.setattr(watch, "_get_gex_context", forbidden)
    monkeypatch.setattr(watch, "_write_vp_state", forbidden)
    monkeypatch.setattr(watch, "_collect_outcomes", forbidden)
    monkeypatch.setattr(watch, "load_brief_state", lambda **kwargs: None)
    monkeypatch.setattr(regime, "detect_regime", lambda *args: SimpleNamespace(value="trending_up"))
    if failure != "none":
        def broken(*args, **kwargs):
            raise RuntimeError("broken optional/decision input")
        if failure == "location":
            monkeypatch.setattr(location, "location_context", broken)
        elif failure == "legacy":
            monkeypatch.setattr(watch, "_legacy_analysis", broken)
        else:
            monkeypatch.setattr(decision, "decide", broken)
    _, signals, _, _ = await watch._load_today(
        "SPY", day="2026-11-09", replay_bars=bars, replay_gex_override=Replay(),
        decision_policy="momentum_v1", collect=True)
    main = [s for s in signals if s["ctx"].get("signal_stream") == "main"]
    assert main
    ctx = main[-1]["ctx"]
    assert ctx["entry_min_gamma"] == 1e9
    assert ctx["decision_policy"] == "momentum_v1"
    assert ctx["verdict"] == ("CAUTION" if failure == "decision" else "TAKE")
    assert ctx["final_decision"]["entry_decision"] == ("WAIT" if failure == "decision" else "GO")
    if failure == "none":
        assert ctx["location"]["profiles"]["current_rth"]["first_bar"].endswith("09:30:00-05:00")
        assert ctx["entry_extension_anchor"] > 0
        assert ctx["final_decision"]["validation"] == "unvalidated"
    if failure == "location":
        assert ctx["location"]["status"] == "unavailable"
    if failure == "legacy":
        assert ctx["legacy_analysis_unavailable"]


async def test_offline_study_writes_new_report_without_qqq_gamma_for_spy(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from scripts import backtest_momentum as study
    from scripts.repair_signal_data import file_hash
    from src.runner import watch

    bars = pd.DataFrame({"open": 99.8, "high": 100., "low": 99.4,
                         "close": 99.9, "volume": 1000.},
                        index=pd.date_range("2026-11-09 09:30", periods=390, freq="min"))
    bars.loc[bars.index[122]] = [99.9, 100.3, 99.8, 100.2, 1600.]
    price_file = tmp_path/"prices.parquet"
    bars.to_parquet(price_file)
    manifest = tmp_path/"manifest.json"
    manifest.write_text(json.dumps({"price_and_archive_sources": {
        "archives": {"note": "not a symbol/date price source"},
        "SPY:2026-11-09": {"path": str(price_file), "sha256": file_hash(price_file)}}}))
    # An unprefixed QQQ history file must never be used for SPY.
    (tmp_path/"gex_2026-11-09.json").write_text("{}")

    def forbidden(*args, **kwargs):
        raise AssertionError("borrowed another symbol's history")

    monkeypatch.setattr(study, "HistoryGexReplay", forbidden)
    monkeypatch.setattr(watch, "load_brief_state", lambda **kwargs: None)
    import src.engine.regime as regime
    monkeypatch.setattr(regime, "detect_regime", lambda *a: SimpleNamespace(value="trending_up"))
    report = await study.run(manifest, tmp_path, tmp_path/"output", symbols=("SPY", "QQQ"))
    assert report["missing_price_symbols"] == ["QQQ"]
    assert report["symbols"]["SPY"]["gamma_sessions"] == []
    gamma = report["symbols"]["SPY"]["all_available"]["momentum_price_gamma"]
    assert gamma["fixed_30m"]["n"] == 0
    assert (tmp_path/"output"/"report.json").exists()
    assert (tmp_path/"output"/"events.jsonl").stat().st_size > 0
    with pytest.raises(FileExistsError):
        await study.run(manifest, tmp_path, tmp_path/"output")
