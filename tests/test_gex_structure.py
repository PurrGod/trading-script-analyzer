"""Structural GEX factors: boundary, wall/pit reward-to-risk, drift.

The 2026-10-29 QQQ 13:20 PUT_BREAKOUT is the reference case: shape stayed
5pos/5neg for 35 minutes while the negative strikes deepened from -3,838M to
-5,338M at 712. A count-based shape label read "mixed" throughout and could
not see the book getting materially more bearish.
"""
from datetime import UTC, datetime, timedelta

import pytest

from src.data.gexfocus import GexFocusProvider, normalize_maps
from src.engine.gex_structure import score_structure, structural_factors
from src.engine.scoring import score_signal


def ladder(pairs, spot):
    return {"ladder": [{"strike": float(s), "total": float(v)} for s, v in pairs],
            "gex_spot": float(spot)}


# The real 13:19 ET ladder, price 714.02.
REAL = ladder([(719, 2154e6), (718, 3552e6), (717, 3791e6), (716, 1481e6),
               (715, -1132e6), (714, -3521e6), (713, -3891e6), (712, -5338e6),
               (711, -2545e6), (710, -3787e6)], 714.02)

# The same book 34 minutes earlier: shape identical, numbers shallower.
REAL_EARLIER = ladder([(720, 3323e6), (719, 2477e6), (718, 3690e6),
                       (717, 3947e6), (716, 1063e6), (715, -874e6),
                       (714, -2798e6), (713, -2970e6), (712, -3838e6),
                       (711, -1867e6)], 715.40)


def test_wall_and_pit_are_nearest_but_magnet_and_slope_are_largest():
    """The four roles are different questions and must not be conflated."""
    f = structural_factors(REAL)
    # Magnet/slope: largest positive / negative anywhere in the book.
    assert f["magnet_strike"] == 717      # +3,791M, the largest positive
    assert f["slope_strike"] == 712       # -5,338M, the largest negative
    # Wall/pit: the first level price actually meets.
    assert f["wall_strike"] == 716        # nearest positive above 714.02
    # Price sits just above the 714 strike, so 714 IS the nearest negative
    # below it — not 713. The wall/pit roles must reflect real geometry.
    assert f["pit_strike"] == 714
    # Wall differs from magnet: the first level met is not the biggest one.
    assert f["wall_strike"] != f["magnet_strike"]
    assert f["slope_strike"] == 712


def test_boundary_detects_sign_flip_and_reports_side():
    f = structural_factors(REAL)
    assert f["boundary"] == pytest.approx(715.0)   # highest negative strike
    assert f["boundary_side"] == "below"           # price 714.02
    assert f["boundary_state"] == "clear"          # ~0.98 away


def test_local_trough_is_amplification_not_direction():
    """Price on the most negative nearby strike: no directional claim."""
    f = structural_factors(REAL)
    assert f["at_local_trough"] is True           # price 0.02 from -3,521M
    away = structural_factors(ladder(
        [(716, 1500e6), (715, -1000e6), (714, -3521e6), (713, -3891e6)], 715.90))
    assert away["at_local_trough"] is False
    # Scoring it must not favour either direction equally for a breakout.
    assert score_structure("CALL_BREAKOUT", f)["gex_local_trough"] == -4
    assert score_structure("PUT_BREAKOUT", f)["gex_local_trough"] == -4


def test_put_breakout_gets_room_reward_for_a_defined_target():
    """The real signal: a pit below is a target, so the setup has room."""
    out = score_structure("PUT_BREAKOUT", structural_factors(REAL))
    # A pit sitting on price is the local trough, handled by its own factor;
    # it must not be scored twice as both a block and a trough.
    assert out.get("gex_local_trough", 0) < 0
    assert out.get("gex_pit_block", 0) == 0

    # A PUT with a genuine pit 2 points below has a defined target.
    target = ladder([(717, 1500e6), (716, -800e6), (714.5, -900e6),
                     (712, -5000e6), (711, -1500e6)], 714.00)
    assert score_structure("PUT_BREAKOUT", structural_factors(target)
                           ).get("gex_room", 0) > 0


def test_call_breakout_into_a_near_wall_is_blocked():
    """Buying calls into nearby dealer supply must be penalised, not rewarded."""
    # Wall 0.7 above price, well inside the 1.5-point band.
    blocked = structural_factors(ladder(
        [(715, 3000e6), (714.5, -500e6), (714, -1200e6), (713, -900e6)], 714.30))
    out = score_structure("CALL_BREAKOUT", blocked)
    assert out.get("gex_wall_block", 0) < 0
    assert "gex_room" not in out

    # The same book 3 points lower has no overhead wall: no block.
    clear = structural_factors(ladder(
        [(715, 3000e6), (714.5, -500e6), (714, -1200e6), (713, -900e6)], 712.00))
    assert score_structure("CALL_BREAKOUT", clear).get("gex_wall_block", 0) == 0


def test_stacked_opposing_gamma_blocks_without_a_single_wall():
    """Several moderate strikes stacked above are as bad as one large wall."""
    stacked = structural_factors(ladder(
        [(716, 1200e6), (715.5, 1300e6), (715, 1100e6),
         (714, -900e6), (713, -400e6)], 714.50))
    out = score_structure("CALL_BREAKOUT", stacked)
    assert out.get("gex_wall_block", 0) < 0


def test_chase_rewards_put_and_penalises_call_past_the_magnet():
    """User's example: magnet 725, slope 720, price spikes to 730 and stalls."""
    stretched = ladder([(730, -800e6), (728, -900e6), (726, -700e6),
                        (725, 2500e6), (724, 1800e6), (722, -600e6),
                        (720, -2600e6)], 730.10)
    f = structural_factors(stretched)
    assert f["past_magnet"] is True
    assert score_structure("PUT_BREAKOUT", f).get("gex_chase", 0) > 0
    assert score_structure("CALL_BREAKOUT", f).get("gex_chase", 0) < 0


def test_drift_sees_numbers_moving_while_shape_is_unchanged():
    """The core blind spot: identical counts, materially deeper negatives."""
    prev = {b["strike"]: b["total"] for b in REAL_EARLIER["ladder"]}
    f = structural_factors(REAL, ladder_prev=prev, drift_seconds=300.0)
    assert f["ladder_drift"] < 0                  # dominant negative side deepened
    assert f["ladder_drift_state"] == "strengthening"
    assert score_structure("PUT_BREAKOUT", f).get("gex_drift", 0) > 0
    # A fade against a strengthening negative book gets no boost.
    assert score_structure("CALL_FADE", f).get("gex_drift", 0) == 0


def test_no_drift_claim_without_a_baseline():
    f = structural_factors(REAL, ladder_prev=None)
    assert "ladder_drift" not in f
    assert "gex_drift" not in score_structure("PUT_BREAKOUT", f)


def test_stale_or_empty_ladder_is_a_noop():
    assert structural_factors({**REAL, "_stale": True}) == {}
    assert structural_factors({"ladder": [], "gex_spot": 714.0}) == {}
    assert score_structure("PUT_BREAKOUT", {}) == {}


def test_missing_atr_falls_back_to_points_without_crashing():
    f = structural_factors(REAL, atr=None)
    assert f["wall_distance"] == pytest.approx(1.98)
    assert score_structure("CALL_BREAKOUT", f)  # must not raise


def test_atr_normalisation_scales_with_volatility():
    """A 2-point wall is close in a quiet tape, far in a volatile one."""
    quiet = structural_factors(REAL, atr=0.5)
    wild = structural_factors(REAL, atr=4.0)
    assert quiet["boundary_state"] != wild["boundary_state"]


def test_scoring_ignores_structure_when_disabled():
    gex = {**REAL, "_stale": False, "_score_enabled": True,
           "_gex_points": 5, "_flow_points": 5, "_ladder_enabled": False,
           "_structure_enabled": False, "gex_regime": "negative"}
    context = {"gex": gex, "gex_score_eligible": True}
    scored = score_signal("PUT_BREAKOUT", context)
    for key in ("gex_boundary", "gex_room", "gex_wall_block", "gex_chase",
                "gex_drift", "gex_local_trough"):
        assert key not in scored.breakdown


def test_scoring_applies_structure_when_enabled():
    gex = {**REAL, "_stale": False, "_score_enabled": True,
           "_gex_points": 5, "_flow_points": 5, "_ladder_enabled": False,
           "_structure_enabled": True, "gex_regime": "negative"}
    context = {"gex": gex, "gex_score_eligible": True}
    scored = score_signal("PUT_BREAKOUT", context)
    # The boundary factor always fires when a sign flip exists.
    assert scored.breakdown.get("gex_boundary", 0) > 0
    # The structural read is stashed for the audit snapshot.
    assert context["gex_structural"]["boundary"] == pytest.approx(715.0)
    assert context["gex_structural"]["wall_strike"] == 716


def test_ladder_history_advances_only_on_vendor_time():
    """Twelve reads of one 60s-cadence map are ONE sample, not twelve."""
    p = GexFocusProvider("key")
    now = datetime(2026, 10, 29, 17, 20, tzinfo=UTC)
    stamp = now.isoformat()
    payload = {"ticker": "QQQ", "gex": {
        "ticker": "QQQ", "ts_iso": stamp, "spot": 714.0, "net_exposure": -1e9,
        "max_strike": 717.0, "bars": [
            {"strike": s, "calls": None, "puts": None, "total": t, "gross": None}
            for s, t in [(716, 1500e6), (715, -1000e6), (714, -3000e6)]]}}
    p.maps["QQQ"] = normalize_maps(payload, "QQQ")
    for _ in range(12):
        ctx = p.context("QQQ", now=now)
        assert ctx["_ladder_prev"] is None       # no baseline from duplicates
    history = p.ladder_history["QQQ"]
    assert len(history) == 1                     # deduplicated by vendor time


def test_ladder_history_provides_five_minute_baseline():
    p = GexFocusProvider("key")
    base = datetime(2026, 10, 29, 17, 10, tzinfo=UTC)

    def feed(offset, values):
        when = base + timedelta(seconds=offset)
        payload = {"ticker": "QQQ", "gex": {
            "ticker": "QQQ", "ts_iso": when.isoformat(), "spot": 714.0,
            "net_exposure": -1e9, "max_strike": 717.0, "bars": [
                {"strike": s, "calls": None, "puts": None, "total": t,
                 "gross": None} for s, t in values]}}
        p.maps["QQQ"] = normalize_maps(payload, "QQQ")
        return p.context("QQQ", now=when)

    feed(0, [(716, 1500e6), (715, -1000e6), (714, -2000e6)])
    feed(60, [(716, 1500e6), (715, -1000e6), (714, -2500e6)])
    ctx = feed(300, [(716, 1500e6), (715, -1000e6), (714, -4000e6)])
    assert ctx["_ladder_prev"] is not None
    assert ctx["_ladder_prev_seconds"] == pytest.approx(300.0)
    assert ctx["_ladder_prev"][714] == pytest.approx(-2000e6)
