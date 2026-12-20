"""Tests for GEX alignment and asymmetry on the signal card.

The card's `regime` field is the PRICE regime. GEX regime is a different
thing, and the two were being conflated: a card could print "Regime-aligned
(PUT_BREAKOUT in trending_down)" while the gamma ladder was 9pos/1neg, i.e.
strongly positive. These tests lock in that the card now says so.
"""

from src.runner.watch import explain, gex_alignment, gex_asymmetry


def _ladder(pairs):
    return [{"strike": float(s), "total": float(t)} for s, t in pairs]


# 2026-10-27 13:58 — the real case that exposed the gap.
BULL = _ladder([
    (726, 0.30e9), (725, 0.88e9), (724, 2.02e9), (723, 6.42e9),
    (722, 17.86e9), (721, 8.45e9), (720, -2.65e9), (719, -2.27e9),
    (718, 1.55e9),
])
BEAR = _ladder([(s, -t) for s, t in [
    (726, 0.30e9), (725, 0.88e9), (724, 2.02e9), (723, 6.42e9),
    (722, 17.86e9), (721, 8.45e9), (720, -2.65e9), (719, -2.27e9),
    (718, 1.55e9),
]])

BASE = {"regime": "trending_down", "momentum": "", "session": "afternoon",
        "at_level": False, "above_vwap": False, "score": 45, "tier": "C"}


def _ctx(ladder, spot=720.57, **over):
    ctx = dict(BASE)
    ctx.update(over)
    ctx["gex"] = {"_stale": False, "gex_spot": spot, "ladder": ladder}
    return ctx


def test_put_breakout_into_positive_gamma_reports_conflict():
    a = gex_alignment("PUT_BREAKOUT", _ctx(BULL))
    assert a is not None
    assert a["label"] == "positive"
    assert a["verdict"] == "conflicts"


def test_call_breakout_into_positive_gamma_also_conflicts():
    """Positive gamma dampens, so it caps breakouts in BOTH directions."""
    a = gex_alignment("CALL_BREAKOUT", _ctx(BULL))
    assert a["verdict"] == "conflicts"


def test_fade_into_positive_gamma_agrees():
    a = gex_alignment("CALL_FADE", _ctx(BULL))
    assert a["verdict"] == "agrees"


def test_put_breakout_into_negative_gamma_agrees():
    a = gex_alignment("PUT_BREAKOUT", _ctx(BEAR))
    assert a["label"] == "negative"
    assert a["verdict"] == "agrees"


def test_asymmetry_detects_the_skew_count_misses():
    """6 pos / 2 neg on count, but 10:1 by weight."""
    a = gex_asymmetry(_ctx(BULL))
    assert a is not None
    assert a["skew"] == "up"
    assert a["above"] > 10 * max(abs(a["below"]), 1)


def test_card_shows_gex_reasons():
    verdict, reasons = explain("PUT_BREAKOUT", _ctx(BULL))
    text = " ".join(t for _, t in reasons)
    assert "GEX conflicts" in text
    assert "GEX skew" in text
    assert verdict in ("CAUTION", "SKIP"), (
        "a PUT breaking out into +35bn overhead must not be a clean TAKE")


def test_missing_gex_adds_no_reasons():
    ctx = dict(BASE)
    ctx["gex"] = {"_stale": True, "ladder": BULL, "gex_spot": 720.57}
    verdict, reasons = explain("PUT_BREAKOUT", ctx)
    assert not any("GEX" in t for _, t in reasons)


def test_asymmetry_none_without_a_ladder():
    assert gex_asymmetry({"gex": {}}) is None


# ---------------------------------------------------------------------------
# Volume gate — the tick-quality finding, wired into the verdict
# ---------------------------------------------------------------------------


def _aligned_call():
    """A CALL_BREAKOUT that would otherwise be a TAKE: regime trending_up."""
    return _ctx(BULL, momentum="building up", regime="trending_up")


def test_dying_volume_forces_skip_even_when_momentum_aligns():
    """A call into a fading tape has no fuel, whatever the momentum says.

    This is the one factor that overrides the regime/momentum verdict, so it
    must downgrade a setup that would otherwise tier as TAKE.
    """
    ctx = _aligned_call()
    ctx["volume_skip_reason"] = "CALL_BREAKOUT into dying volume — no fuel"
    verdict, reasons = explain("CALL_BREAKOUT", ctx)
    assert verdict == "SKIP"
    assert any("dying volume" in t for _, t in reasons)
    # The gate short-circuits, so no downstream factor is appended.
    assert len(reasons) == 1


def test_healthy_volume_does_not_force_skip():
    ctx = _aligned_call()
    ctx["volume_health"] = {"fading": False}
    verdict, reasons = explain("CALL_BREAKOUT", ctx)
    assert verdict != "SKIP"
    assert not any("dying volume" in t for _, t in reasons)


# ---------------------------------------------------------------------------
# NET GEX velocity — the "fuel" line
# ---------------------------------------------------------------------------


def _with_velocity(base, vel, samples=8, window=480, stale=False):
    ctx = dict(base)
    ctx["gex"] = dict(base.get("gex") or {})
    ctx["gex"].update({
        "_stale": stale, "gex_velocity": vel,
        "gex_velocity_window": window, "gex_velocity_samples": samples,
    })
    return ctx


def _aligned_call_no_ladder():
    """A TAKE-tier CALL_BREAKOUT with no ladder, so the only thing that can
    hold it back is the velocity line."""
    return _ctx([], momentum="building up", regime="trending_up")


def test_fuel_fading_flags_a_breakout_and_downgrades_take():
    from src.runner.watch import gex_velocity_read

    ctx = _with_velocity(_aligned_call_no_ladder(), -0.40)
    ok, text = gex_velocity_read("CALL_BREAKOUT", ctx)
    assert ok is False                       # a bleeding driver starves a breakout
    assert "fading" in text.lower()

    verdict, reasons = explain("CALL_BREAKOUT", ctx)
    assert verdict == "CAUTION"              # would be TAKE, held back by the fuel
    assert any("Fuel fading" in t for _, t in reasons)


def test_fuel_building_is_favorable_for_a_breakout():
    from src.runner.watch import gex_velocity_read

    ok, text = gex_velocity_read("CALL_BREAKOUT",
                                 _with_velocity(_aligned_call(), 0.5))
    assert ok is True
    assert "building" in text.lower()


def test_fuel_fading_is_favorable_for_a_fade():
    from src.runner.watch import gex_velocity_read

    ok, text = gex_velocity_read("PUT_FADE", _with_velocity(_aligned_call(), -0.4))
    assert ok is True                        # a fade WANTS the driver to leave
    assert "improving" in text.lower()


def test_no_fuel_line_without_a_real_reading():
    from src.runner.watch import gex_velocity_read

    base = _aligned_call()
    assert gex_velocity_read("CALL_BREAKOUT",
                             _with_velocity(base, -0.9, window=10)) is None
    assert gex_velocity_read("CALL_BREAKOUT",
                             _with_velocity(base, -0.9, samples=1)) is None
    assert gex_velocity_read("CALL_BREAKOUT",
                             _with_velocity(base, -0.9, stale=True)) is None
    assert gex_velocity_read("CALL_BREAKOUT", _ctx([])) is None   # no velocity
