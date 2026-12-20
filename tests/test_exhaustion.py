"""Amplifier exhaustion — the reversal tell.

The reference case is the 2026-10-30 QQQ 15:47→15:51 move: the 685 (−7.9bn)
filled to −6.4bn while the positives (695/697) grew, and price spiked +2 points.
"""
import pytest

from src.engine.exhaustion import exhaustion_read, exit_hint


def gex(now, prev, spot):
    return {
        "gex_spot": float(spot),
        "ladder": [{"strike": float(s), "total": float(t)} for s, t in now],
        "_ladder_prev": {float(s): float(t) for s, t in prev},
    }


def test_negatives_filling_positives_growing_is_up_reversal():
    now = [(690, -8e9), (689, -1e9), (688, -0.5e9),
           (695, 1.0e9), (697, 1.0e9)]
    prev = [(690, -12e9), (689, -1e9), (688, -0.5e9),
            (695, 0.2e9), (697, 0.2e9)]
    e = exhaustion_read(gex(now, prev, 690))
    assert e.direction == "up"
    assert "reversal UP" in e.note


def test_positives_filling_negatives_deepening_is_down_reversal():
    now = [(690, -12e9), (695, 0.2e9), (697, 0.2e9)]
    prev = [(690, -8e9), (695, 1.0e9), (697, 1.0e9)]
    e = exhaustion_read(gex(now, prev, 690))
    assert e.direction == "down"


def test_no_change_is_none():
    flat = [(690, -8e9), (695, 1e9)]
    e = exhaustion_read(gex(flat, flat, 690))
    assert e.direction == "none"


def test_small_fill_below_threshold_is_none():
    now = [(690, -7.9e9), (695, 1.0e9)]
    prev = [(690, -8.0e9), (695, 0.9e9)]
    e = exhaustion_read(gex(now, prev, 690))
    assert e.direction == "none"


def test_missing_prev_returns_none():
    assert exhaustion_read({"gex_spot": 690.0,
                            "ladder": [{"strike": 690.0, "total": -8e9}]}) is None
    assert exhaustion_read({}) is None


def test_exit_hint_maps_direction():
    up = exhaustion_read(gex([(690, -8e9), (695, 1e9)],
                             [(690, -12e9), (695, 0.2e9)], 690))
    assert "PUT" in exit_hint(up.direction, up)
    assert exit_hint("none", None) is None


def test_serialises():
    now = [(690, -8e9), (695, 1e9)]
    prev = [(690, -12e9), (695, 0.2e9)]
    d = exhaustion_read(gex(now, prev, 690)).as_dict()
    assert set(d) == {"direction", "neg_fill", "pos_grow", "note"}
