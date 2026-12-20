"""Power-hour gamma-pin detector — pure geometry, no I/O.

Reference case is the 2026-12-02 QQQ session the trader flagged: price parked
in a 668-670 +GEX block, above the VWAP, with the positive gamma beneath the
block dried up. The card must fire for that shape, mirror for the up case, and
stay quiet when the release path is still walled or the window is closed.
"""
import pytest

from src.engine.power_hour import (
    PowerHourTracker,
    analyze,
    in_window,
    window_phase,
)


def ladder(*pairs):
    return [{"strike": s, "total": v} for s, v in pairs]


# 2026-12-02-ish: pin 668-670, vacuum beneath down to the 665.5 VWAP.
DEC2 = ladder((664, -3.4), (665, -3.7), (666, -0.1), (667, 5),
              (668, 30), (669, 40), (670, 28), (671, 4))
# Same pin, but the positive block runs all the way down to the VWAP: the price
# has support the whole way, so there is no gap to release into.
WALLED = ladder((665, 22), (666, 25), (667, 28), (668, 30), (669, 40),
                (670, 28), (671, 20))


def test_window_phase_boundaries():
    assert window_phase("2026-12-02 14:59") == "pre"
    assert window_phase("2026-12-02 15:00") == "open"
    assert window_phase("2026-12-02 15:44") == "open"
    assert window_phase("2026-12-02 15:45") == "snap"
    assert window_phase("2026-12-02 15:59") == "snap"
    assert window_phase("2026-12-02 16:00") == "closed"
    assert in_window("2026-12-02 15:30")
    assert not in_window("2026-12-02 09:30")


def test_window_phase_aware_utc_and_bad_clock():
    # 20:30 UTC == 15:30 ET in December (EST).
    assert window_phase("2026-12-02T20:30:00+00:00") == "open"
    assert window_phase("not-a-time") == "closed"


def test_down_release_detected():
    r = analyze(price=668.6, ladder=DEC2, target=665.5, target_kind="vwap",
                atr=1.5, above_vwap=True, phase="open")
    assert r.active and r.direction == "down"
    assert r.geometry.pin == 669 and r.geometry.pin_bn == 40
    assert r.geometry.pin_lo == 668 and r.geometry.pin_hi == 670
    assert r.geometry.inside_pin
    assert r.geometry.vacuum
    assert r.geometry.support_bn == 5
    assert r.geometry.release_points == 3.1
    assert r.variants == ["PUT"]


def test_release_path_walled_is_inactive():
    r = analyze(price=668.6, ladder=WALLED, target=665.5, target_kind="vwap",
                atr=1.5, above_vwap=True, phase="open")
    assert not r.active
    assert not r.geometry.vacuum       # the block reaches the target: no gap
    assert r.geometry.support_bn == 0


def test_up_release_mirror():
    up = ladder((667, -3), (668, 35), (669, 40), (670, 5),
                (671, 1), (672, 0.5))
    r = analyze(price=668.4, ladder=up, target=671.0, target_kind="vwap",
                atr=1.5, above_vwap=False, phase="open")
    assert r.active and r.direction == "up"
    assert r.variants == ["CALL"]


def test_thresholds_are_relative_to_frame_peak():
    # Multiplying every strike by 100 must not change the read (no absolute bn).
    a = analyze(price=668.6, ladder=DEC2, target=665.5, phase="open")
    big = ladder(*[(s, v * 100) for s, v in
                   [(664, -3.4), (665, -3.7), (666, -0.1), (667, 5),
                    (668, 30), (669, 40), (670, 28), (671, 4)]])
    b = analyze(price=668.6, ladder=big, target=665.5, phase="open")
    assert a.active == b.active and a.direction == b.direction
    assert a.geometry.vacuum == b.geometry.vacuum


@pytest.mark.parametrize("phase", ["pre", "closed"])
def test_closed_window_is_inactive(phase):
    r = analyze(price=668.6, ladder=DEC2, target=665.5, phase=phase)
    assert not r.active and r.direction is None


def test_missing_or_bad_ladder_is_inactive():
    assert not analyze(price=668.6, ladder=[], target=665.5, phase="open").active
    bad = [{"strike": "x", "total": None}, {"strike": 1, "total": 2}]
    assert not analyze(price=100, ladder=bad, target=99, phase="open").active


def test_erosion_flags_release():
    # Pin 40 -> 20 over the baseline is a 50% fade: releasing, still a down bias.
    r = analyze(price=668.6, ladder=DEC2, target=665.5, atr=1.5,
                pin_baseline_bn=80.0, baseline_age_s=900, phase="snap")
    assert r.active and r.releasing
    assert r.pin_delta_pct == pytest.approx(-0.5, abs=1e-6)
    # Building instead of fading is NOT a release.
    build = analyze(price=668.6, ladder=DEC2, target=665.5, atr=1.5,
                    pin_baseline_bn=20.0, phase="snap")
    assert build.active and not build.releasing


def test_target_is_required():
    # No VWAP/POC target -> no release bias, so no card (never guess a side).
    r = analyze(price=668.6, ladder=DEC2, atr=1.5, phase="open")
    assert not r.active and r.direction is None


def test_tracker_baseline_and_emit_dedup():
    tr = PowerHourTracker(baseline_minutes=15)
    t0 = "2026-12-02 15:20"
    r0 = tr.assess(symbol="QQQ", now=t0, price=668.6, ladder=DEC2,
                   target=665.5, atr=1.5)
    assert tr.should_emit("QQQ", t0, r0)          # first appearance
    assert not tr.should_emit("QQQ", t0, r0)      # same state -> no repeat

    # 20 minutes later the pin has halved: it should read as releasing.
    faded = ladder((667, 5), (668, 12), (669, 20), (670, 10), (671, 2),
                   (666, -0.1), (665, -3.7))
    t1 = "2026-12-02 15:40"
    r1 = tr.assess(symbol="QQQ", now=t1, price=668.6, ladder=faded,
                   target=665.5, atr=1.5)
    assert r1.pin_delta_pct == pytest.approx(-0.5, abs=1e-6)
    assert r1.releasing
    assert tr.should_emit("QQQ", t1, r1)          # state changed


def test_as_dict_round_trips_json():
    import json

    r = analyze(price=668.6, ladder=DEC2, target=665.5, atr=1.5, phase="snap")
    blob = r.as_dict()
    json.dumps(blob)  # must be JSON-serialisable for the audit log
    assert blob["geometry"]["pin"] == 669
    assert "down" in blob["summary"]
