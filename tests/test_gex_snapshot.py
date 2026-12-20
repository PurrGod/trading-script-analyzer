"""Tests for the frozen GEX snapshot stored with each signal.

The signal dashboard re-renders old cards. It used to recompute shape/skew
from LIVE state, so a 10:00 signal showed 13:30's gamma and the numbers
changed on every restart. The audit record now stores the ladder and the
derived values as they were at detection time.
"""

import json

from src.runner.watch import _snapshot_gex, explain


class _Rec:
    """Minimal audit record, as written by _audit_gexfocus."""

    @staticmethod
    def build(**over):
        base = {
            "type": "CALL_BREAKOUT", "regime": "trending_up", "tier": "B",
            "score": 60, "baseline_score": 60, "adjustment": 0,
            "at_level": False, "above_vwap": True, "momentum": "building up",
        }
        base.update(over)
        return base


def _ladder(pairs):
    return [{"strike": float(s), "total": float(t), "calls": 0.0, "puts": 0.0}
            for s, t in pairs]


BULL = _ladder([(726, 1585e6), (725, 3025e6), (724, 2906e6), (723, 2481e6),
                (722, -22e6), (721, -2304e6), (720, -2686e6)])


def _gex(**over):
    base = {
        "_stale": False, "gex_spot": 723.93, "gex_net": 0.70,
        "gex_regime": "positive", "gex_shape": "mixed", "gex_flip": 725.68,
        "ndf": 395e6, "fep": 722.0, "gex_velocity": 0.02,
        "_data_as_of": "2026-10-28T15:47:00-04:00", "ladder": BULL,
    }
    base.update(over)
    return base


def test_snapshot_captures_everything_the_card_needs():
    snap = _snapshot_gex(_gex())
    for key in ("as_of", "price", "net_gex", "regime", "shape", "shape_pos",
                "shape_neg", "flip", "ndf", "fep", "velocity",
                "above_bn", "below_bn", "ladder"):
        assert key in snap, key
    assert len(snap["ladder"]) == 7


def test_snapshot_derives_shape_and_skew():
    snap = _snapshot_gex(_gex())
    assert snap["shape_pos"] + snap["shape_neg"] == 7
    assert snap["above_bn"] > 0 > snap["below_bn"]


def test_snapshot_is_json_serialisable_and_small():
    snap = _snapshot_gex(_gex())
    blob = json.dumps(snap)
    assert len(blob) < 20_000, "snapshot should stay in the low KB"


def test_stale_context_yields_no_derived_values():
    """A stale snapshot must not invent a shape."""
    snap = _snapshot_gex(_gex(_stale=True))
    assert snap["shape_pos"] is None
    assert snap["above_bn"] is None


def test_explain_uses_the_stored_snapshot_not_live_state():
    """The whole point: a 10:00 card must describe 10:00's ladder.

    Two snapshots with opposite skew are rendered for the same signal type.
    Each must produce its own reasoning; neither may reflect the other.
    """
    bull = _snapshot_gex(_gex())
    bear_ladder = [{"strike": float(s), "total": -float(t), "calls": 0.0,
                    "puts": 0.0} for s, t in
                   [(726, 1585e6), (725, 3025e6), (724, 2906e6),
                    (723, 2481e6), (722, 22e6), (721, 2304e6), (720, 2686e6)]]
    bear = _snapshot_gex(_gex(ladder=bear_ladder, gex_shape="negative"))

    ctx = _Rec.build()
    _, bull_reasons = explain("CALL_BREAKOUT", ctx, gex_snapshot=bull)
    _, bear_reasons = explain("CALL_BREAKOUT", ctx, gex_snapshot=bear)

    bull_txt = " ".join(t for _, t in bull_reasons)
    bear_txt = " ".join(t for _, t in bear_reasons)
    assert "+" in bull_txt and "above" in bull_txt
    assert bull_txt != bear_txt, "snapshots must not render identically"


def test_missing_snapshot_adds_no_gex_lines():
    ctx = _Rec.build()
    _, reasons = explain("CALL_BREAKOUT", ctx, gex_snapshot=None)
    assert not any("GEX" in t for _, t in reasons)
