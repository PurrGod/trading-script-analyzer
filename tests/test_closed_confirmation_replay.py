from copy import deepcopy

import pandas as pd
import pytest

from scripts.backtest_closed_confirmation import (
    controlled_pairs, event_outcome, exploratory_room, legacy_comparison, replay_day,
)


def bars():
    frame = pd.DataFrame({"open": 100., "high": 100.1, "low": 99.9, "close": 100.},
                         index=pd.date_range("2026-11-09 08:00", periods=200, freq="min"))
    frame.iloc[100] = [100.5, 101.2, 100.4, 101.]
    frame.iloc[101] = [101.5, 102.2, 101.4, 102.]
    frame.iloc[102:] = [102., 102.1, 101.9, 102.]
    return frame


def test_one_and_two_closes_use_next_open_and_same_origin():
    data = bars()
    one, _ = replay_day("QQQ", "2026-11-09", data, 1)
    two, _ = replay_day("QQQ", "2026-11-09", data, 2)
    assert len(one) == len(two) == 1
    a, b = one[0], two[0]
    assert a["first_break"] == b["first_break"] == pd.Timestamp("2026-11-09 09:40")
    assert a["entry_time"] == pd.Timestamp("2026-11-09 09:41")
    assert b["entry_time"] == pd.Timestamp("2026-11-09 09:42")
    assert a["entry"] == 101.5 and b["entry"] == 102.
    result = controlled_pairs(one, two)
    assert result["n"] == 1
    assert result["mean_entry_deterioration_bps"] > 0


def test_entry_bar_is_included_but_confirmation_bar_not_in_forward_excursions():
    data = bars()
    two, _ = replay_day("QQQ", "2026-11-09", data, 2)
    event = two[0]
    data.loc["2026-11-09 09:41", "high"] = 999.
    outcome = event_outcome(event, 5)
    assert outcome["mfe_bps"] == pytest.approx((102.1 / 102. - 1) * 10000)
    assert outcome["exit_time"] == "2026-11-09 09:47:00"


def test_room_snapshot_never_uses_future_and_negative_put_pit_is_not_support():
    data = bars()
    event = replay_day("QQQ", "2026-11-09", data, 2)[0][0]
    clock = event["entry_time"].tz_localize("America/New_York").tz_convert("UTC")
    frame = {"ts": clock.isoformat(), "ladder": [{"strike": 95., "total": -1e9},
                                                 {"strike": 103., "total": 2e9},
                                                 {"strike": 110., "total": -1e9}]}
    assert exploratory_room(event, ([clock], [frame]))[0] is False
    assert exploratory_room(event, ([clock + pd.Timedelta(seconds=1)], [frame]))[0] is None
    future_source = {**frame, "ladder_as_of": (clock + pd.Timedelta(seconds=1)).isoformat()}
    assert exploratory_room(event, ([clock], [future_source]))[0] is None
    event = deepcopy(event)
    event["direction"] = "PUT"
    assert exploratory_room(event, ([clock], [frame]))[0] is True


def test_recorded_intrabar_pattern_can_fail_before_close():
    data = bars()
    data.loc["2026-11-09 09:41", "close"] = 100.
    row = {"symbol": "QQQ", "type": "CALL_BREAKOUT_CONFIRMED", "bar": pd.Timestamp("2026-11-09 09:41"),
           "detected": pd.Timestamp("2026-11-09 09:41:20", tz="America/New_York"),
           "anchor": pd.Timestamp("2026-11-09 09:41"), "entry": 102., "bars": data}
    result = legacy_comparison([row], [])
    assert result["classification"]["pattern_failed_by_completed_close"] == 1
    assert result["paired_intrabar_survivors"] == 0


def test_horizon_cannot_run_into_afterhours_or_jump_missing_bar():
    event = replay_day("QQQ", "2026-11-09", bars(), 2)[0][0]
    event["bars"] = event["bars"].drop("2026-11-09 09:43")
    assert event_outcome(event, 5) is None
    event["entry_time"] = pd.Timestamp("2026-11-09 15:58")
    assert event_outcome(event, 5) is None
