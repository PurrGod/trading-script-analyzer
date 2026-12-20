"""Tests for exchange-time clocks and the shape-regime label.

Two related confusions:
  - the windows showed local Pacific time while the user trades the ET
    session, so every clock was three hours off the broker charts;
  - `REGIME` is only the SIGN of net gamma, so +0.7bn printed "positive"
    even when the local ladder was 6pos/4neg with a 5bn negative pocket.
"""

from datetime import datetime

from src.data.gexfocus import GexFocusProvider


# ── shape regime ──────────────────────────────────────────────────────────

def _ladder(pairs):
    return [{"strike": float(s), "total": float(t)} for s, t in pairs]


def test_shape_mixed_when_counts_are_balanced():
    """The 2026-10-28 11:47 case: +3bn above, -5bn below, still 'mixed'."""
    bars = _ladder([(724, 3025e6), (723, 2481e6), (722, -22e6),
                    (721, -2304e6), (720, -2686e6)])
    assert GexFocusProvider._shape_label(bars, 723.93) == "mixed"


def test_shape_positive_when_dominated_by_positive_strikes():
    bars = _ladder([(s, 1e9) for s in range(718, 725)])
    assert GexFocusProvider._shape_label(bars, 721.0) == "positive"


def test_shape_negative_when_dominated_by_negative_strikes():
    bars = _ladder([(s, -1e9) for s in range(718, 725)])
    assert GexFocusProvider._shape_label(bars, 721.0) == "negative"


def test_shape_ignores_distant_strikes():
    """Only +/-5 of spot counts; a big strike 10 points away must not skew it."""
    bars = _ladder([(s, -1e9) for s in range(716, 723)] + [(735, 50e9)])
    assert GexFocusProvider._shape_label(bars, 720.0) == "negative"


def test_shape_unknown_without_data():
    assert GexFocusProvider._shape_label([], 720.0) == "unknown"
    assert GexFocusProvider._shape_label(_ladder([(720, 1e9)]), None) == "unknown"


# ── market clock ──────────────────────────────────────────────────────────

def test_windows_use_exchange_time():
    """Both windows must format their clock in America/New_York.

    Verified by import: the helpers exist and return ET, which is 3-4 hours
    ahead of the user's Pacific local time.
    """
    import scripts.gex_window as gw
    import scripts.signal_dashboard as sd

    et = gw.market_now()
    local = datetime.now().astimezone()
    # ET is never behind Pacific.
    assert et.utcoffset() is not None
    assert et.utcoffset() >= local.utcoffset()
    assert sd._market_now().tzinfo is not None
    assert sd._market_now().tzinfo.key == "America/New_York"
