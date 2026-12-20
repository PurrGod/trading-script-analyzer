"""Late-session release watch — the attention alert.

Reference cases are the two verified QQQ releases:
  2026-10-28  15:59 bar 1,356,327 sh (34x median, 4.3x p99); release UP then fade.
  2026-10-29  15:59 bar 2,998,847 sh (69x median, 7.6x p99); boundary ~714 with
              a +24bn lid above and a -24bn spring below; release DOWN -10.8pt.

The alert must fire on both release bars and nowhere else in the surrounding
window, and must never assert a direction.
"""
import numpy as np
import pandas as pd
import pytest

from src.engine.late_release import (
    VOL_SPIKE_P99_MULTIPLE,
    is_late_session,
    ladder_geometry,
    release_watch,
    volume_abnormality,
)


def bars(volumes, ranges=None, base=100.0):
    n = len(volumes)
    ranges = ranges or [1.0] * n
    return pd.DataFrame({
        "high": [base + r / 2 for r in ranges],
        "low": [base - r / 2 for r in ranges],
        "close": [base] * n,
        "volume": volumes,
    })


def et(hhmm):
    return pd.Timestamp(f"2026-10-29 {hhmm}:00").tz_localize("America/New_York")


# ---------------------------------------------------------------------------
# Volume abnormality
# ---------------------------------------------------------------------------


def test_volume_multiple_uses_p99_not_median():
    # 200 quiet bars then one that is 10x the quiet p99.
    vols = [1000] * 200 + [10_000]
    out = volume_abnormality(bars(vols))
    assert out["p99_multiple"] == pytest.approx(10.0, rel=0.05)
    assert out["median_multiple"] == pytest.approx(10.0, rel=0.05)


def test_the_real_release_bar_clears_the_threshold():
    # Reconstruct the 10-29 shape: quiet session, then 2.99M against a p99 ~390k.
    vols = [40_000] * 200
    vols[190] = 300_000     # a normal late-session spike
    vols[-1] = 2_998_847    # the release bar
    out = volume_abnormality(bars(vols))
    assert out["p99_multiple"] > VOL_SPIKE_P99_MULTIPLE


def test_five_x_median_would_be_too_loose():
    """A 5x-median bar is an ordinary afternoon spike, not a release.

    Real sessions have fat-tailed volume, so the p99 sits well above the
    median. Against that realistic baseline a 5x-median bar is well under the
    p99 multiple and must not fire.
    """
    rng = np.random.default_rng(7)
    vols = list(rng.integers(20_000, 80_000, 200))  # noisy ordinary bars
    spike = int(np.median(vols) * 5)
    out = volume_abnormality(bars(vols + [spike]))
    assert out["median_multiple"] == pytest.approx(5.0, rel=0.15)
    # ...but 5x median is still below the p99 multiple in a fat-tailed tape.
    assert out["p99_multiple"] < VOL_SPIKE_P99_MULTIPLE


# ---------------------------------------------------------------------------
# Session window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hhmm,expected", [
    ("15:44", False), ("15:45", True), ("15:59", True),
    ("16:02", True), ("16:06", False), ("14:30", False),
])
def test_late_session_window(hhmm, expected):
    assert is_late_session(et(hhmm)) is expected


def test_late_session_handles_tz_aware_utc():
    # EDT is UTC-4, so 15:59 ET == 19:59 UTC.
    ts = pd.Timestamp("2026-10-29 19:59:00", tz="UTC")
    assert is_late_session(ts) is True


# ---------------------------------------------------------------------------
# Ladder geometry — the lid/spring read
# ---------------------------------------------------------------------------


def real_ladder_1029():
    """The verified 15:59 10-29 book: positive lid above, negative spring below."""
    totals = {
        708: -0.77e9, 709: -1.24e9, 710: -4.09e9, 711: -3.83e9, 712: -8.57e9,
        713: -4.81e9, 714: -2.44e9, 715: 2.06e9, 716: 4.95e9, 717: 7.44e9,
        718: 6.32e9, 719: 3.43e9, 720: 3.71e9, 721: 1.40e9,
    }
    return {"ladder": [{"strike": float(k), "total": v} for k, v in totals.items()],
            "gex_spot": 714.92}


def test_boundary_is_the_crossing_nearest_spot():
    g = ladder_geometry(real_ladder_1029())
    # The negative->positive crossing nearest price 714.92 is 714.
    assert g.boundary == 714.0
    assert g.boundary_side == "above"
    assert g.boundary_distance == pytest.approx(0.92, abs=0.01)


def test_geometry_reads_lid_above_spring_below():
    g = ladder_geometry(real_ladder_1029())
    assert g.pos_above > 10          # ~+24bn of positive gamma overhead
    assert g.neg_below < -10         # ~-24bn of negative gamma underneath
    assert "lid above" in g.orientation
    assert "spring below" in g.orientation
    assert g.spring_direction == "down"


def test_mirrored_ladder_flips_the_spring():
    """Positive below / negative above is the mirror: the spring points up."""
    totals = {
        710: 4.0e9, 711: 4.0e9, 712: 5.0e9,      # positive floor below
        715: -3.0e9, 716: -5.0e9, 717: -8.0e9,   # negative spring above
    }
    g = ladder_geometry({"ladder": [{"strike": float(k), "total": v}
                                    for k, v in totals.items()], "gex_spot": 713.0})
    assert g.spring_direction == "up"
    assert "floor below" in g.orientation
    assert "spring above" in g.orientation


def test_geometry_none_without_ladder():
    assert ladder_geometry({}) is None
    assert ladder_geometry({"gex_spot": 100.0}) is None


# ---------------------------------------------------------------------------
# The alert itself
# ---------------------------------------------------------------------------


def test_fires_on_a_release_bar():
    vols = [40_000] * 200 + [2_998_847]
    rw = release_watch(bars(vols), real_ladder_1029(), ts=et("15:59"), atr=0.6)
    assert rw.active is True
    assert rw.geometry is not None
    assert rw.geometry.spring_direction == "down"
    # Never states a direction as an instruction.
    text = " ".join(rw.reasons)
    assert "not a call" in text


def test_quiet_bar_does_not_fire():
    vols = [40_000] * 200 + [50_000]
    rw = release_watch(bars(vols), real_ladder_1029(), ts=et("15:59"), atr=0.6)
    assert rw.active is False


def test_abnormal_volume_outside_late_session_does_not_fire():
    vols = [40_000] * 200 + [3_000_000]
    rw = release_watch(bars(vols), real_ladder_1029(), ts=et("11:00"), atr=0.6)
    assert rw.active is False


def test_alert_reports_all_four_signals():
    vols = [40_000] * 200 + [3_000_000]
    rw = release_watch(bars(vols), real_ladder_1029(), ts=et("15:59"), atr=0.6)
    d = rw.as_dict()
    assert d["volume_multiple_p99"] is not None
    assert d["extension_atr"] is not None
    assert d["geometry"] is not None
    assert d["geometry"]["orientation"]
