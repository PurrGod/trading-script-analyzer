"""Confirmed breakout — a range break that has proved it holds.

The reference behaviour: a break that closes beyond the prior N-bar range for
K consecutive bars is confirmed; a single poke that closes back inside is not.
"""
import numpy as np
import pandas as pd
import pytest

from src.engine.confirmed_breakout import ConfirmedBreakout, confirmed_breakout


def frame(closes, highs=None, lows=None):
    closes = np.asarray(closes, dtype=float)
    highs = closes + 0.1 if highs is None else np.asarray(highs, dtype=float)
    lows = closes - 0.1 if lows is None else np.asarray(lows, dtype=float)
    return pd.DataFrame({"high": highs, "low": lows, "close": closes})


def test_confirmed_upside_break():
    # 20 flat bars at 100, then two closes clearly above the range high.
    closes = [100.0] * 20 + [101.5, 102.0]
    cb = confirmed_breakout(frame(closes), lookback=20, confirm=2)
    assert cb is not None
    assert cb.direction == "up"
    assert cb.level == pytest.approx(100.1, abs=0.01)  # prior high = 100 + 0.1
    assert cb.entry == cb.level
    assert cb.stop < cb.level


def test_confirmed_downside_break():
    closes = [100.0] * 20 + [98.5, 98.0]
    cb = confirmed_breakout(frame(closes), lookback=20, confirm=2)
    assert cb is not None
    assert cb.direction == "down"
    assert cb.stop > cb.level


def test_single_poke_is_not_confirmed():
    # first close above, but the second closes back inside the range
    closes = [100.0] * 20 + [101.5, 99.9]
    assert confirmed_breakout(frame(closes), lookback=20, confirm=2) is None


def test_no_break_is_none():
    closes = [100.0] * 22
    assert confirmed_breakout(frame(closes), lookback=20, confirm=2) is None


def test_requires_enough_bars():
    assert confirmed_breakout(frame([100.0] * 5), lookback=20, confirm=2) is None


def test_target_passed_through():
    closes = [100.0] * 20 + [101.5, 102.0]
    cb = confirmed_breakout(frame(closes), lookback=20, confirm=2, target_up=105.0)
    assert cb.target == 105.0


def test_confirm_three_bars():
    closes = [100.0] * 20 + [101.5, 102.0, 102.4]
    cb = confirmed_breakout(frame(closes), lookback=20, confirm=3)
    assert cb is not None and cb.confirm_bars == 3


def test_serialises():
    closes = [100.0] * 20 + [101.5, 102.0]
    cb = confirmed_breakout(frame(closes), lookback=20, confirm=2)
    d = cb.as_dict()
    assert set(d) >= {"direction", "level", "entry", "stop", "target"}


def test_dataclass_shape():
    cb = ConfirmedBreakout("up", 100.0, 2, 20, 100.0, 99.5, None, None, [])
    assert cb.direction == "up"


@pytest.mark.parametrize("direction", ["up", "down"])
def test_live_runner_waits_for_confirmation_minute_to_finish(direction):
    from src.runner.watch import _confirmed_signal

    bars = frame([100.] * 20 + ([101.5, 102.] if direction == "up" else [98.5, 98.]))
    bars.index = pd.date_range("2026-11-09 10:00", periods=len(bars), freq="min")
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-11-09 10:21:59") is None
    signal = _confirmed_signal("QQQ", bars, 1., as_of="2026-11-09 10:22:00")
    assert signal is not None
    assert signal.signal_type.value == ("CALL_BREAKOUT_CONFIRMED" if direction == "up" else "PUT_BREAKOUT_CONFIRMED")
    snap = signal.indicator_snapshot["confirmed_breakout"]
    assert snap["closed_bar_guard"] is True
    assert snap["confirmed_at"] == "2026-11-09T10:22:00-05:00"
    assert signal.timestamp == pd.Timestamp("2026-11-09 15:21", tz="UTC").to_pydatetime()


def test_runner_uses_same_guard_with_utc_and_et_clocks():
    from src.runner.watch import _confirmed_signal

    bars = frame([100.] * 20 + [101.5, 102.])
    bars.index = pd.date_range("2026-10-30 10:00", periods=len(bars), freq="min", tz="America/New_York")
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-10-30T14:21:59Z") is None
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-10-30T14:22:00Z") is not None


def test_runner_rejects_a_poke_that_fails_before_the_close():
    from src.runner.watch import _confirmed_signal

    bars = frame([100.] * 20 + [101.5, 102.])
    bars.index = pd.date_range("2026-11-09 10:00", periods=len(bars), freq="min")
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-11-09 10:21:10") is None
    bars.loc[bars.index[-1], "close"] = 99.9
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-11-09 10:22:00") is None


def test_runner_rejects_missing_minutes_in_held_range_pattern():
    from src.runner.watch import _confirmed_signal

    bars = frame([100.] * 20 + [101.5, 102.])
    bars.index = pd.date_range("2026-11-09 10:00", periods=len(bars), freq="min")
    bars.index = bars.index[:-1].append(pd.DatetimeIndex(["2026-11-09 10:23"]))
    assert _confirmed_signal("QQQ", bars, 1., as_of="2026-11-09 10:24:00") is None
