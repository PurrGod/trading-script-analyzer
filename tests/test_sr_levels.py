"""S/R level builder and scorer: backward-looking inputs, symmetric scoring."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.sr_levels import atr_5m, build_levels, score_session  # noqa: E402


def make_bars(days=("2026-11-10", "2026-11-11", "2026-11-12"), base=100.0):
    rows, idx = [], []
    for d, day in enumerate(days):
        start = pd.Timestamp(day) + pd.Timedelta(hours=9, minutes=30)
        for i in range(78):
            price = base + d + np.sin(i / 6.0) * 1.5
            rows.append({"open": price, "high": price + 0.4,
                         "low": price - 0.4, "close": price + 0.1,
                         "volume": 1000.0})
            idx.append(start + pd.Timedelta(minutes=5 * i))
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))


def test_prior_day_levels_and_no_lookahead():
    bars = make_bars()
    as_of = pd.Timestamp("2026-11-12 09:30")
    result = build_levels(bars, as_of=as_of)
    prior = bars.loc[bars.index.normalize() == pd.Timestamp("2026-11-11")]
    prices = [lv for lv in result["levels"] if "prior_day" in lv["source"]]
    assert result["prior_session"] == "2026-11-11"
    assert any(abs(lv["price"] - prior.high.max()) < 0.01 for lv in prices)
    assert any(abs(lv["price"] - prior.low.min()) < 0.01 for lv in prices)
    # A huge spike AFTER as_of must not change anything.
    spike = make_bars(days=("2026-11-12",), base=500.0)
    combined = pd.concat([bars, spike])
    assert build_levels(combined, as_of=as_of) == result


def test_post_close_targets_next_session():
    bars = make_bars()
    as_of = pd.Timestamp("2026-11-12 16:30")
    result = build_levels(bars, as_of=as_of)
    assert result["target_session"] == "2026-11-13"
    assert result["prior_session"] == "2026-11-12"


def test_premarket_extremes_only_from_target_day():
    bars = make_bars()
    pre_idx = pd.DatetimeIndex([pd.Timestamp("2026-11-12 08:00"),
                                pd.Timestamp("2026-11-12 09:00")])
    pre = pd.DataFrame({"open": [101.0, 101.5], "high": [102.0, 101.8],
                        "low": [99.0, 101.0], "close": [101.5, 101.6],
                        "volume": [500.0, 500.0]}, index=pre_idx)
    result = build_levels(pd.concat([bars, pre]).sort_index(),
                          as_of=pd.Timestamp("2026-11-12 09:30"))
    pre_levels = [lv for lv in result["levels"] if "premarket" in lv["source"]]
    assert any(abs(lv["price"] - 102.0) <= 0.2 for lv in pre_levels)
    assert any(abs(lv["price"] - 99.0) <= 0.2 for lv in pre_levels)


def test_gamma_levels_labelled_and_capped():
    bars = make_bars()
    ladder = [{"strike": 95.0 + i, "total": (1e9 if i % 2 else -2e9)} for i in range(12)]
    gex = {"ladder": ladder, "ladder_stale": True,
           "ladder_as_of": "2026-11-11T20:59:00+00:00"}
    result = build_levels(bars, as_of=pd.Timestamp("2026-11-12 09:30"), gex=gex)
    gamma = [lv for lv in result["levels"] if "gamma" in lv["source"]]
    assert gamma and len(gamma) <= 6
    assert all(lv["gamma_stale"] is True for lv in gamma)
    assert all(lv.get("gamma_as_of", lv["source_as_of"]) == "2026-11-11T20:59:00+00:00"
               for lv in gamma)


def _session(closes, low=99.9, high=101.0, open_=101.0):
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-12 09:30")
                            + pd.Timedelta(minutes=5 * i) for i in range(len(closes))])
    return pd.DataFrame({"open": [open_] * len(closes), "high": [high] * len(closes),
                         "low": [low] * len(closes), "close": closes,
                         "volume": [100.0] * len(closes)}, index=idx)


def test_score_outcomes_symmetric():
    level = {"price": 100.0, "source": "prior_day", "kind": "support"}
    # Touch then close 0.8 above the zone edge -> held (approach from above).
    held = score_session([level], _session([100.8] + [100.0] * 7), atr=1.0)[0]
    assert held["outcome"] == "held"
    # Touch then close 0.8 below -> broke.
    broke = score_session([level], _session([99.2] + [100.0] * 7), atr=1.0)[0]
    assert broke["outcome"] == "broke"
    # Touch, closes stay inside -> chop.
    chop = score_session([level], _session([100.0] * 8), atr=1.0)[0]
    assert chop["outcome"] == "chop"
    # Never intersects the zone -> untouched.
    un = score_session([level], _session([101.0] * 8, low=100.5), atr=1.0)[0]
    assert un["outcome"] == "untouched"


def test_score_approach_from_below():
    level = {"price": 100.0, "source": "prior_day", "kind": "resistance"}
    session = _session([99.2] + [100.0] * 7, low=99.0, high=100.1, open_=99.0)
    assert score_session([level], session, atr=1.0)[0]["outcome"] == "held"
    session = _session([100.8] + [100.0] * 7, low=99.0, high=100.9, open_=99.0)
    assert score_session([level], session, atr=1.0)[0]["outcome"] == "broke"


def test_atr_requires_enough_bars():
    bars = make_bars()
    assert atr_5m(bars) is not None and atr_5m(bars) > 0
    assert atr_5m(bars.head(5)) is None


def test_empty_input_is_unavailable_not_zero():
    result = build_levels(make_bars().head(0), as_of=pd.Timestamp("2026-11-12 09:30"))
    assert result["levels"] == [] and result["spot"] is None


def test_expected_move_band_and_widened_rounds():
    bars = make_bars()
    as_of = pd.Timestamp("2026-11-12 09:30")
    base = build_levels(bars, as_of=as_of)
    prior_close = next(lv["price"] for lv in base["levels"]
                       if lv.get("note") == "prior close")
    em = {"points": 3.0, "pct": 0.03, "expiry": "2026-11-12", "method": "test"}
    result = build_levels(bars, as_of=as_of, expected_move=em)
    band = [lv for lv in result["levels"] if lv["source"] == "expected_move"]
    assert {round(lv["price"], 2) for lv in band} == {round(prior_close + 3.0, 2),
                                                     round(prior_close - 3.0, 2)}
    assert result["expected_move"]["expiry"] == "2026-11-12"
    # 3% implied move widens the round window from 2% to 6%.
    spot = result["spot"]
    rounds = [lv["price"] for lv in result["levels"] if "round_number" in lv["source"]]
    base_rounds = [lv["price"] for lv in base["levels"] if "round_number" in lv["source"]]
    assert max(abs(p - spot) / spot for p in rounds) > 0.02
    assert set(base_rounds) <= set(rounds)


def test_floor_pivots_arithmetic():
    bars = make_bars()
    result = build_levels(bars, as_of=pd.Timestamp("2026-11-12 09:30"))
    prior = bars.loc[bars.index.normalize() == pd.Timestamp("2026-11-11")]
    h, lo, c = prior.high.max(), prior.low.min(), prior.close.iloc[-1]
    pp = (h + lo + c) / 3
    want = {"PP": pp, "R1": 2 * pp - lo, "S1": 2 * pp - h,
            "R2": pp + (h - lo), "S2": pp - (h - lo),
            "R3": h + 2 * (pp - lo), "S3": lo - 2 * (h - pp)}
    pivots = [lv for lv in result["levels"] if "floor_pivot" in lv["source"]]
    # A pivot may merge into a nearby higher-priority zone (0.2 ATR), so the
    # surviving price can sit slightly off the raw formula value.
    for name, price in want.items():
        assert any(abs(lv["price"] - price) <= 0.2 for lv in pivots), name


def test_prior_vwap_value():
    bars = make_bars()
    result = build_levels(bars, as_of=pd.Timestamp("2026-11-12 09:30"))
    prior = bars.loc[bars.index.normalize() == pd.Timestamp("2026-11-11")]
    typical = (prior.high + prior.low + prior.close) / 3
    vwap = (typical * prior.volume).sum() / prior.volume.sum()
    assert any("prior_vwap" in lv["source"] and abs(lv["price"] - vwap) < 0.01
               for lv in result["levels"])


def test_fetch_bars_uses_webull_range(monkeypatch):
    import scripts.sr_levels as cli
    import src.data.webull as wb

    calls = {}

    class Stub:
        def get_range(self, symbol, start, end, interval):
            calls.update(symbol=symbol, start=start, end=end, interval=interval)
            idx = pd.DatetimeIndex([pd.Timestamp("2026-11-16 09:30")])
            return pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0],
                                 "close": [1.0], "volume": [1.0]}, index=idx)

    monkeypatch.setattr(wb, "get_webull", lambda: Stub())
    df = cli.fetch_bars("qqq", 10)
    assert calls["symbol"] == "qqq" and calls["interval"] == "5m"
    span = (pd.Timestamp(calls["end"]) - pd.Timestamp(calls["start"])).days
    assert span == 10
    assert not df.empty


def test_tz_aware_as_of_rejected():
    with pytest.raises(ValueError):
        build_levels(make_bars(), as_of=pd.Timestamp("2026-11-12 09:30", tz="UTC"))


# ── display condensation (window-only; never feeds scoring) ──────────────


def _lv(price, kind="pivot", source="floor_pivot", strength=None):
    return {"price": price, "kind": kind, "source": source,
            "strength_atr": strength}


def test_display_levels_clusters_and_caps():
    from src.engine.sr_levels import display_levels

    levels = [_lv(650.0, "pivot", "gamma+round_number"),
              _lv(656.12, "support", "expected_move"),
              _lv(656.97, "support", "premarket+gamma"),
              _lv(661.42, "pivot", "prior_profile"),
              _lv(661.75, "pivot", "prior_day"),
              _lv(690.0, "resistance", "swing")]
    zones, kept = display_levels(levels, 652.65, 1.11, cap=4)
    prices = [z["price"] for z in zones]
    assert 650.0 in prices                      # the watched wall survives
    assert 690.0 not in prices                  # far level excluded
    cluster = next(z for z in zones if 656 <= z["price"] <= 657)
    assert "expected_move" in cluster["source"] and "gamma" in cluster["source"]
    poc = next(z for z in zones if 661 <= z["price"] <= 662)
    assert "prior_profile" in poc["source"] and "prior_day" in poc["source"]
    assert len(zones) <= 4
    assert kept == {round(z["price"], 2) for z in zones}


def test_display_levels_hysteresis_keeps_watched_zone():
    from src.engine.sr_levels import display_levels

    # 665 is outside the 2% enter band at spot 650 (3.0%), but was shown
    # before -> retained until it leaves the 3.5% exit band.
    levels = [_lv(650.0), _lv(665.0, "resistance", "prior_profile+premarket")]
    zones, kept = display_levels(levels, 650.0, 1.0, previous={665.0})
    assert 665.0 in [z["price"] for z in zones]
    # Beyond the exit band it finally drops.
    zones2, _ = display_levels(levels, 640.0, 1.0, previous={665.0})
    assert 665.0 not in [z["price"] for z in zones2]
    # Without history it never enters from outside the band.
    zones3, _ = display_levels(levels, 645.0, 1.0)
    assert 665.0 not in [z["price"] for z in zones3]


def test_display_levels_empty_and_mixed_kind():
    from src.engine.sr_levels import display_levels

    assert display_levels([], 650.0, 1.0) == ([], set())
    assert display_levels([_lv(650.0)], None, 1.0) == ([], set())
    zones, _ = display_levels([_lv(650.0, "support"), _lv(650.2, "resistance")],
                              650.0, 1.0)
    assert len(zones) == 1 and zones[0]["kind"] == "zone"


def test_display_levels_wider_band_keeps_more_context():
    from src.engine.sr_levels import display_levels

    # +2.2% was outside the old 2% enter band; now retained by default.
    levels = [_lv(650.0), _lv(664.3, "resistance", "prior_vwap+floor_pivot")]
    zones, _ = display_levels(levels, 650.0, 1.0)
    assert 664.3 in [z["price"] for z in zones]


def test_display_levels_merges_one_atr_bounce_zone():
    from src.engine.sr_levels import display_levels

    # Nov 18 pattern: levels 0.7-1.3 pts apart at ATR 0.81 are one zone, not
    # a ladder of separate rows.
    levels = [_lv(654.97, "support", "prior_vwap"), _lv(655.65, "pivot", "floor_pivot"),
              _lv(659.13, "support", "premarket"), _lv(660.00, "pivot", "round_number")]
    zones, _ = display_levels(levels, 658.0, 0.81)
    assert len(zones) <= 3
    assert all(z["price"] for z in zones)
    # Clearly separated levels (> 1.25 ATR apart) stay separate.
    far, _ = display_levels([_lv(650.0), _lv(653.0, "resistance", "swing")], 651.0, 0.81)
    assert len(far) == 2


def test_display_levels_chain_does_not_hide_range_edges():
    from src.engine.sr_levels import display_levels

    # A choppy box: levels every ~1 ATR from floor to ceiling. Chaining merged
    # the floor into a middle zone; anchored clusters keep the floor visible.
    ladder = [652.6, 653.2, 654.16, 655.08, 655.65, 656.95, 659.13, 660.0, 662.97]
    levels = [_lv(p, "support" if p < 658 else "resistance", "swing") for p in ladder]
    zones, _ = display_levels(levels, 658.0, 0.81)
    floor = next(z for z in zones if z["lo"] <= 653.2 <= z["hi"] or z["lo"] <= 652.6 <= z["hi"])
    assert floor["lo"] <= 652.6 and floor["hi"] < 655.0
    ceiling = next(z for z in zones if z["lo"] <= 662.97 <= z["hi"])
    assert ceiling["lo"] >= 659.0
    assert all(z["hi"] - z["lo"] <= 1.25 * 0.81 + 1e-9 for z in zones)
