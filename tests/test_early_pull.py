"""Early pull — growth of the level as a leading directional read.

The reference case is the trader's rule: a growing magnet with price far below
it is early bullish; a static one is a range day to fade.
"""
from src.engine.early_pull import pull_read


def gex(spot, ladder, prev=None, stale=False):
    return {"gex_spot": spot, "ladder": ladder, "_ladder_prev": prev,
            "_stale": stale}


def test_growing_magnet_above_is_early_bullish():
    g = gex(710.0, [{"strike": 714.0, "total": 9e9}, {"strike": 713.0, "total": -2e9}],
            prev={714.0: 5e9, 713.0: -2e9})
    r = pull_read(g)
    assert r.direction == "up" and r.mode == "trend" and r.growing
    assert "target a strike below" in r.note


def test_static_magnet_above_is_range_fade():
    g = gex(710.0, [{"strike": 714.0, "total": 9e9}, {"strike": 713.0, "total": -2e9}],
            prev={714.0: 9.05e9, 713.0: -2e9})
    r = pull_read(g)
    assert r.direction == "up" and r.mode == "range" and not r.growing
    assert "fade the extreme" in r.note


def test_growing_slope_below_is_early_bearish():
    g = gex(718.0, [{"strike": 712.0, "total": -9e9}, {"strike": 716.0, "total": 2e9}],
            prev={712.0: -5e9, 716.0: 2e9})
    r = pull_read(g)
    assert r.direction == "down" and r.mode == "trend"


def test_price_close_to_level_is_no_pull():
    g = gex(713.7, [{"strike": 714.0, "total": 9e9}], prev={714.0: 5e9})
    r = pull_read(g)
    assert r.direction == "none"


def test_stale_or_empty_returns_none():
    assert pull_read({"gex_spot": 710.0, "_stale": True,
                      "ladder": [{"strike": 714.0, "total": 1e9}]}) is None
    assert pull_read({}) is None


def test_no_prev_means_range_not_trend():
    # Without a prior snapshot we cannot claim growth -> treated as range.
    g = gex(710.0, [{"strike": 714.0, "total": 9e9}], prev=None)
    r = pull_read(g)
    assert r.direction == "up" and r.mode == "range"


def test_serialises():
    g = gex(710.0, [{"strike": 714.0, "total": 9e9}], prev={714.0: 5e9})
    assert set(pull_read(g).as_dict()) >= {"direction", "mode", "growing", "note"}
