"""Tick quality: side-semantics evidence, archiving and dying-volume detection.

The dying-volume tests are the important ones: they define the exact bar shape
that should label a signal SKIP, using concrete paths rather than a mocked
oracle, so the threshold is auditable and adjustable.
"""
import json

import pandas as pd
import pytest

from src.data.tick_quality import (
    archive_ticks,
    drop_forming_bar,
    skip_reason,
    verify_side_semantics,
    volume_health,
)

# ---------------------------------------------------------------------------
# Side-semantics verification
# ---------------------------------------------------------------------------


def tick_frame(prices, sizes, sides):
    idx = pd.date_range("2026-10-29 10:00", periods=len(prices), freq="s")
    return pd.DataFrame({
        "price": prices, "size": sizes, "raw_side": sides,
        "side": sides, "trading_session": ["RTH"] * len(prices),
    }, index=idx)


def directional_tape(buy_code, sell_code, blocks=10, per_block=3):
    """A realistic aggressor tape: runs of buys while price climbs, then runs
    of sells while it falls. This is the shape signed volume is meant to fit."""
    prices, sides, price = [], [], 100.0
    for _ in range(blocks):
        for _ in range(per_block):
            price += 0.05
            sides.append(buy_code)
            prices.append(price)
        for _ in range(per_block):
            price -= 0.04
            sides.append(sell_code)
            prices.append(price)
    n = len(prices)
    return tick_frame(prices, [100] * n, sides)


def test_aggressor_hypothesis_detected():
    # Rising prices on B, falling on S: B is the aggressor buy side.
    v = verify_side_semantics(directional_tape("B", "S"))
    assert v.verdict == "aggressor"
    assert v.confidence > 0.3


def test_passive_when_codes_are_the_resting_side():
    # Prices rise on S and fall on B: S behaves like the buy side, so the
    # vendor is handing back the passive/resting side, not the aggressor.
    v = verify_side_semantics(directional_tape("S", "B"))
    assert v.verdict == "passive"


def test_single_code_cannot_distinguish_hypotheses():
    # Every print coded 'B' with rising prices fits both the aggressor mapping
    # (B=+1) and the passive mapping (B=-1) equally well. The honest verdict is
    # unknown, not a guess.
    n = 60
    prices = [100 + i * 0.01 for i in range(n)]
    v = verify_side_semantics(tick_frame(prices, [100] * n, ["B"] * n))
    assert v.verdict == "unknown"
    assert "single side code" in v.note


def test_too_few_prints_is_unknown():
    v = verify_side_semantics(tick_frame([100, 101], [10, 10], ["B", "S"]))
    assert v.verdict == "unknown"
    assert "need" in v.note


def test_uninformative_ticks_are_unknown():
    # Flat prices -> no correlation can be established.
    n = 60
    v = verify_side_semantics(tick_frame([100] * n, [10] * n, ["B"] * n))
    assert v.verdict == "unknown"


def test_missing_columns_is_unknown():
    v = verify_side_semantics(pd.DataFrame({"price": [1, 2]}))
    assert v.verdict == "unknown"


# ---------------------------------------------------------------------------
# Archiving
# ---------------------------------------------------------------------------


def test_archive_appends_one_line_per_tick(tmp_path):
    ticks = tick_frame([100, 101], [10, 20], ["B", "S"])
    path = archive_ticks("QQQ", ticks, directory=str(tmp_path))
    assert path is not None
    lines = [json.loads(line) for line in open(path)]
    assert len(lines) == 2
    assert lines[0]["raw_side"] == "B"
    assert lines[0]["size"] == 10.0
    assert "captured_at" in lines[0]


def test_archive_of_empty_returns_none():
    assert archive_ticks("QQQ", pd.DataFrame()) is None


# ---------------------------------------------------------------------------
# Dying-volume detection
# ---------------------------------------------------------------------------


def volume_frame(volumes, ranges=None):
    n = len(volumes)
    ranges = ranges or [1.0] * n
    return pd.DataFrame({
        "high": [100 + r / 2 for r in ranges],
        "low":  [100 - r / 2 for r in ranges],
        "close": [100.0] * n,
        "volume": volumes,
    })


def test_healthy_volume_is_not_fading():
    # Steady volume, steady range.
    h = volume_health(volume_frame([1000] * 20))
    assert h.fading is False
    assert h.ratio == pytest.approx(1.0, abs=0.05)


def test_dying_volume_is_fading():
    # Long stretch of steady volume, then a collapse: last bar 30% of average
    # AND three bars of consecutive shrinking.
    vols = [1000] * 17 + [700, 400, 150]
    h = volume_health(volume_frame(vols))
    assert h.fading is True
    assert h.ratio is not None and h.ratio < 0.7
    assert h.consecutive_down >= 3
    assert "fading" in h.note


def test_single_quiet_bar_is_not_enough():
    # One low bar with no trend and no range collapse must not trip the gate.
    vols = [1000] * 18 + [1000, 650]
    h = volume_health(volume_frame(vols))
    assert h.fading is False


def test_range_collapse_plus_volume_drop_trips_the_gate():
    # Volume falling below 70% of average AND a collapsed range: 2 of the 3
    # conditions, without relying on a run of shrinking bars.
    vols = [1000] * 18 + [1100, 620]
    ranges = [1.0] * 18 + [0.7, 0.3]
    h = volume_health(volume_frame(vols, ranges))
    assert h.fading is True
    assert h.ratio is not None and h.ratio < 0.7
    assert h.range_ratio is not None and h.range_ratio < 0.6


def test_range_collapse_alone_is_not_enough():
    # Range collapses but volume is steady and not shrinking: 1 condition.
    vols = [1000] * 19 + [1000]
    ranges = [1.0] * 19 + [0.2]
    h = volume_health(volume_frame(vols, ranges))
    assert h.fading is False


def test_too_few_bars_is_healthy_by_default():
    h = volume_health(volume_frame([1000]))
    assert h.fading is False
    assert h.note == "too few bars"


def test_empty_frame_is_safe():
    h = volume_health(pd.DataFrame())
    assert h.fading is False


# ---------------------------------------------------------------------------
# SKIP labelling
# ---------------------------------------------------------------------------


def test_breakout_into_dying_volume_is_skipped():
    h = volume_health(volume_frame([1000] * 17 + [700, 400, 150]))
    reason = skip_reason("CALL_BREAKOUT", h)
    assert reason is not None
    assert "dying volume" in reason
    assert "CALL_BREAKOUT" in reason


def test_fade_into_dying_volume_is_flagged_but_phrased_differently():
    h = volume_health(volume_frame([1000] * 17 + [700, 400, 150]))
    reason = skip_reason("PUT_FADE", h)
    assert reason is not None
    assert "collapsing range" in reason


def test_healthy_volume_yields_no_skip():
    h = volume_health(volume_frame([1000] * 20))
    assert skip_reason("CALL_BREAKOUT", h) is None


# ---------------------------------------------------------------------------
# Forming-bar exclusion (live only)
# ---------------------------------------------------------------------------


def timed_bars(volumes, ranges=None, start="2026-11-02 10:00"):
    n = len(volumes)
    ranges = ranges or [1.0] * n
    return pd.DataFrame({
        "high": [100 + r / 2 for r in ranges],
        "low":  [100 - r / 2 for r in ranges],
        "close": [100.0] * n,
        "volume": volumes,
    }, index=pd.date_range(start, periods=n, freq="min"))


def test_drop_forming_bar_removes_the_current_minute():
    bars = timed_bars([1000, 1000, 50])                 # last bar = 10:02
    out = drop_forming_bar(bars, now=pd.Timestamp("2026-11-02 10:02:15"))
    assert len(out) == 2
    assert out.index[-1] == pd.Timestamp("2026-11-02 10:01")


def test_drop_forming_bar_keeps_completed_bars():
    bars = timed_bars([1000, 1000, 800])                # last bar = 10:02
    out = drop_forming_bar(bars, now=pd.Timestamp("2026-11-02 10:05:00"))
    assert len(out) == 3


def test_drop_forming_bar_handles_empty_and_bad_index():
    assert len(drop_forming_bar(pd.DataFrame())) == 0
    odd = pd.DataFrame({"volume": [1, 2]}, index=["a", "b"])
    assert len(drop_forming_bar(odd, now=pd.Timestamp("2026-11-02 10:00"))) == 2


def test_partial_final_bar_reads_as_dying_volume_and_is_fixed():
    # A healthy tape whose FINAL bar is still forming: its volume is 5% and its
    # range is 10% of the completed bars — 2 of the gate's 3 conditions, so it
    # fires a false "dying volume" SKIP. This is exactly the 2026-11-02 bug
    # (every CALL_BREAKOUT_CONFIRMED in a +5pt rally was skipped this way).
    # Dropping the forming bar restores the true reading.
    bars = timed_bars([1000] * 19 + [50], ranges=[1.0] * 19 + [0.1])
    now = pd.Timestamp("2026-11-02 10:19:30")           # the 10:19 bar is forming
    assert volume_health(bars).fading is True           # the false positive
    assert volume_health(drop_forming_bar(bars, now=now)).fading is False
