"""Tests for the NET GEX velocity factor.

Velocity is the rate of change of aggregate gamma. The absolute level says
which regime we are in; the rate says whether a squeeze is forming, which is
what preceded the 2026-10-26 ignition (NET GEX +0.6bn -> +10.2bn in 8 minutes).
"""

from datetime import UTC, datetime, timedelta

from src.data.gexfocus import GexFocusProvider, normalize_stream
from src.engine.scoring import score_signal

BULL = {
    "regime": "trending_up", "htf_15m_trend": "up", "session": "morning",
    "above_vwap": True, "above_prior_close": True,
    "vp_inside_value_area": False,
}


def _frame(when: datetime, net: float) -> dict:
    return normalize_stream(
        {
            "ticker": "QQQ", "ts": int(when.timestamp()),
            "ndf": -250e6, "price": 716.0, "fep": 714.7,
            "threshold_long": 16.5e6, "threshold_short": 20.1e6,
            "gex_total": net, "gamma_flip": 716.7,
        },
        "QQQ",
    )


def _ctx(velocity, points, window=480, samples=8, ladder=None):
    ctx = dict(BULL)
    ctx["gex_score_eligible"] = True
    ctx["gex"] = {
        "_stale": False, "_score_enabled": True, "_ladder_enabled": True,
        "gex_regime": "positive", "gex_spot": 709.0, "gex_flip": 707.5,
        "gex_velocity": velocity, "gex_velocity_window": window,
        "gex_velocity_samples": samples, "_velocity_points": points,
        "ladder": ladder or [],
    }
    return ctx


# ── provider-side velocity ────────────────────────────────────────────────

def test_velocity_none_with_a_single_sample():
    now = datetime.now(UTC)
    p = GexFocusProvider("test")
    p.streams["QQQ"] = _frame(now, 5.0e9)
    ctx = p.context("QQQ", now=now)
    assert ctx["gex_velocity"] is None
    assert ctx["gex_velocity_samples"] == 1


def test_velocity_matches_the_ignition_rate():
    """+0.6bn to +10.2bn over 8 minutes is ~1.2 bn/min."""
    now = datetime.now(UTC)
    p = GexFocusProvider("test")
    for mins, net in ((8, 0.6e9), (5, 4.0e9), (2, 7.0e9), (0, 10.2e9)):
        p.streams["QQQ"] = _frame(now - timedelta(minutes=mins), net)
        ctx = p.context("QQQ", now=now - timedelta(minutes=mins))
    assert ctx["gex_velocity"] is not None
    assert 0.9 <= ctx["gex_velocity"] <= 1.5, ctx["gex_velocity"]
    assert ctx["gex_velocity_samples"] == 4


def test_velocity_needs_a_real_window():
    """Two samples a second apart must not produce a velocity."""
    now = datetime.now(UTC)
    p = GexFocusProvider("test")
    for secs, net in ((1, 1.0e9), (0, 9.0e9)):
        p.streams["QQQ"] = _frame(now - timedelta(seconds=secs), net)
        ctx = p.context("QQQ", now=now - timedelta(seconds=secs))
    assert ctx["gex_velocity"] is None


def test_stale_data_is_not_recorded():
    now = datetime.now(UTC)
    p = GexFocusProvider("test")
    p.streams["QQQ"] = _frame(now - timedelta(days=1), 5.0e9)
    ctx = p.context("QQQ", now=now)
    assert ctx["gex_velocity"] is None
    assert p.net_history.get("QQQ", []) == []


# ── scoring side ──────────────────────────────────────────────────────────

def test_measure_only_mode_records_without_scoring():
    """`_velocity_points = 0` must not change any total."""
    measured = score_signal("CALL_BREAKOUT", _ctx(1.2, 0))
    absent = score_signal("CALL_BREAKOUT", _ctx(None, 0))
    assert measured.total == absent.total
    assert measured.breakdown.get("gex_velocity") == 0


def test_rising_gamma_favours_breakouts_and_penalises_fades():
    fast = _ctx(1.2, 6)
    assert score_signal("CALL_BREAKOUT", fast).breakdown["gex_velocity"] == 6
    assert score_signal("CALL_FADE", fast).breakdown["gex_velocity"] == -6


def test_flat_and_decaying_gamma_score_zero():
    for vel in (0.05, -0.05, -1.5):
        r = score_signal("CALL_BREAKOUT", _ctx(vel, 6))
        assert r.breakdown["gex_velocity"] == 0, vel


def test_insufficient_window_scores_zero():
    r = score_signal("CALL_BREAKOUT", _ctx(1.2, 6, window=30, samples=4))
    assert r.breakdown["gex_velocity"] == 0


def test_missing_velocity_is_a_noop():
    r = score_signal("CALL_BREAKOUT", _ctx(None, 6))
    assert r.breakdown.get("gex_velocity") is None


def test_totals_stay_bounded():
    r = score_signal("CALL_BREAKOUT", _ctx(5.0, 10))
    assert 0 <= r.total <= 100
