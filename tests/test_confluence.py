"""S/R confluence — annotate price/volume levels with the gamma at that strike.

A gamma strike and a volume-profile level are different things: gamma is where
dealers must hedge, a volume node is where the market actually traded. These
tests pin the matching rule (nearest strike within tolerance) and the sign
reading, since the window renders both.
"""
from src.engine.confluence import (
    annotate,
    gamma_at,
    levels_from_vp,
    strike_marks,
)


def ladder(pairs):
    return [{"strike": float(s), "total": float(t)} for s, t in pairs]


LAD = ladder([(694, -1e9), (695, 2e9), (696, -0.5e9), (700, 1e9)])


def test_gamma_at_matches_nearest_strike_within_tolerance():
    g = gamma_at(LAD, 694.70)
    assert g is not None
    assert g["strike"] == 695          # nearest to 694.70
    assert g["total"] == 2e9

    g = gamma_at(LAD, 695.00)
    assert g["strike"] == 695


def test_gamma_at_none_when_too_far():
    assert gamma_at(LAD, 697.0) is None      # 1.0 from 696 -> outside 0.75
    assert gamma_at(LAD, 650.0) is None


def test_annotate_marks_sign_and_missing_gamma():
    rows = annotate([("POC", 694.70), ("HVN", 697.00)], LAD)
    by = {r["label"]: r for r in rows}

    assert by["POC"]["gamma_strike"] == 695
    assert by["POC"]["sign"] == "positive"      # +2bn
    assert "dampens" in by["POC"]["note"]

    assert by["HVN"]["gamma_total"] is None
    assert by["HVN"]["sign"] == "none"


def test_annotate_negative_strike_reads_amplifying():
    rows = annotate([("VAL", 694.10)], LAD)     # nearest 694 -> -1bn
    assert rows[0]["gamma_strike"] == 694
    assert rows[0]["sign"] == "negative"
    assert "amplifies" in rows[0]["note"]


def test_levels_from_vp_orders_poc_vah_val_then_nearest_hvn():
    vp = {"poc": 694.6, "vah": 696.0, "val": 693.0,
          "hvn": [705.0, 695.2, 720.0], "price": 695.0}
    labels = [lbl for lbl, _ in levels_from_vp(vp)]
    assert labels[:3] == ["POC", "VAH", "VAL"]
    # HVNs are ordered nearest-to-price first.
    assert labels[3:] == ["HVN", "HVN", "HVN"]
    prices = [p for lbl, p in levels_from_vp(vp) if lbl == "HVN"]
    assert prices[0] == 695.2


def test_strike_marks_groups_labels_by_ladder_strike():
    rows = annotate([("POC", 694.70), ("VAH", 695.10)], LAD)
    marks = strike_marks(rows)
    assert marks[695] == ["POC", "VAH"]         # both land on the 695 strike


def test_adjacent_hvn_bins_collapse_to_one_node():
    # A profile returns runs of adjacent HVN bins (0.25 apart). They are ONE
    # node; listing each bin is the noise that filled the panel.
    vp = {"poc": 800.0, "vah": 810.0, "val": 790.0, "price": 694.0,
          "hvn": [693.41, 693.66, 693.91, 694.16, 694.41]}
    hvn_prices = [p for lbl, p in levels_from_vp(vp) if lbl == "HVN"]
    assert len(hvn_prices) == 1


def test_hvn_on_top_of_a_value_area_level_is_dropped():
    vp = {"poc": 694.6, "vah": 700.0, "val": 690.0,
          "price": 694.0, "hvn": [694.4, 696.0]}
    prices = [p for lbl, p in levels_from_vp(vp) if lbl == "HVN"]
    assert 694.4 not in prices        # coincides with POC
    assert 696.0 in prices


def test_strike_marks_dedupes_repeated_labels():
    rows = annotate([("HVN", 694.16), ("HVN", 694.41)], LAD)
    assert strike_marks(rows)[694] == ["HVN"]


def test_empty_inputs_are_safe():
    assert levels_from_vp({}) == []
    assert annotate([], LAD) == []
    assert annotate([("POC", 695)], [])[0]["gamma_total"] is None
    assert strike_marks([]) == {}
