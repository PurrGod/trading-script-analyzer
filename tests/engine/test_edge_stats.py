"""Tests for conditional edge statistics."""

from src.engine.edge_stats import EdgeStats


def test_fallback_without_file(tmp_path):
    e = EdgeStats(path=str(tmp_path / "missing.json"))
    assert e.available is False
    edge = e.lookup(signal_type="PUT_BREAKOUT")
    assert edge is not None and edge.n > 0
    assert e.overall().wr > 0


def test_lookup_prefers_most_specific():
    data = {
        "meta": {"overall": {"n": 1000, "wr": 47, "avg": 0.04}},
        "by_type": {"PUT_BREAKOUT": {"n": 900, "wr": 48, "avg": 0.04}},
        "by_type_session": {"PUT_BREAKOUT|lunch": {"n": 200, "wr": 52, "avg": 0.08}},
        "by_type_session_regime": {"PUT_BREAKOUT|lunch|trending_down": {"n": 60, "wr": 55, "avg": 0.10}},
    }
    e = EdgeStats(data=data)
    edge = e.lookup(signal_type="PUT_BREAKOUT", session="lunch", regime="trending_down", min_n=40)
    assert edge.n == 60
    assert edge.avg == 0.10


def test_lookup_skips_thin_bucket():
    data = {
        "meta": {"overall": {"n": 1000, "wr": 47, "avg": 0.04}},
        "by_type": {"PUT_BREAKOUT": {"n": 900, "wr": 48, "avg": 0.04}},
        "by_type_session_regime": {"PUT_BREAKOUT|lunch|trending_down": {"n": 5, "wr": 55, "avg": 0.10}},
    }
    e = EdgeStats(data=data)
    edge = e.lookup(signal_type="PUT_BREAKOUT", session="lunch", regime="trending_down", min_n=40)
    assert edge.n == 900  # thin specific bucket skipped, fell back


def test_lookup_level_dimension():
    data = {
        "meta": {"overall": {"n": 1000, "wr": 47, "avg": 0.04}},
        "by_type_level": {"PUT_BREAKOUT|True": {"n": 300, "wr": 50, "avg": 0.06}},
    }
    e = EdgeStats(data=data)
    edge = e.lookup(signal_type="PUT_BREAKOUT", at_level=True, min_n=40)
    assert edge.n == 300
