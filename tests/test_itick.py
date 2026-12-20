"""iTick index feed: quote -> 1-minute candle aggregation (pure/offline)."""

from __future__ import annotations


def test_ingest_builds_minute_candles():
    from src.data.itick import ItickIndexFeed

    f = ItickIndexFeed("SPX", "key")
    base = 1_700_000_000_000  # arbitrary ms
    for p in (100, 103, 99, 101):          # one minute
        f.ingest(p, base + 1000)
    for p in (101, 102):                   # next minute
        f.ingest(p, base + 60_000 + 1000)
    assert len(f.candles) == 2
    c0 = f.candles[0]
    assert (c0["open"], c0["high"], c0["low"], c0["close"]) == (100, 103, 99, 101)
    assert f.candles[1]["open"] == 101 and f.candles[1]["close"] == 102
    assert f.spot == 102
    assert f.forming()["close"] == 102


def test_bars_aggregate_and_chart_shape():
    from src.data.itick import ItickIndexFeed

    f = ItickIndexFeed("SPX", "key")
    t = 1_699_999_800_000         # aligned to a 5-minute boundary
    for i in range(10):                    # 10 consecutive minutes, prices 100..109
        f.ingest(100 + i, t + i * 60_000)
    b5 = f.bars("5m")
    assert len(b5) == 2
    assert b5[0]["open"] == 100 and b5[0]["close"] == 104
    assert b5[1]["open"] == 105 and b5[1]["close"] == 109
    ch = f.chart_bars("1m", "SPX")
    assert ch["source"] == "itick" and ch["bars"]["SPX"][0][1] == 100.0
    assert len(ch["bars"]["SPX"]) == 10


def test_ingest_ignores_out_of_order_and_garbage():
    from src.data.itick import ItickIndexFeed

    f = ItickIndexFeed("SPX", "key")
    t = 1_700_000_100_000
    f.ingest(100, t)
    f.ingest(101, t + 60_000)              # newer minute
    f.ingest(50, t)                        # older minute -> ignored
    f.ingest(None, t)                      # garbage -> ignored
    f.ingest(-1, t)
    assert [c["close"] for c in f.candles] == [100, 101]


def test_is_index():
    from src.data.itick import is_index

    assert is_index("spx") and is_index("NDX") and is_index("dji")
    assert not is_index("QQQ") and not is_index("MSFT")


def test_store_read_and_aggregate(tmp_path):
    import json

    from src.data.itick import index_bars, load_index_bars, store_path

    # 1767000000 is exactly a 5-minute boundary, so 6 minutes -> 2 five-min bars.
    rows = [{"time": 1767000000 + i * 60, "open": 100 + i, "high": 101 + i,
             "low": 99 + i, "close": 100.5 + i, "volume": i} for i in range(6)]
    with store_path("SPX", "2026-01-02", tmp_path).open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    assert len(load_index_bars("SPX", "2026-01-02", tmp_path)) == 6
    assert load_index_bars("SPX", "1999-01-01", tmp_path) == []   # missing -> []
    b5 = index_bars("SPX", "2026-01-02", "5m", tmp_path)
    assert len(b5) == 2
    assert b5[0]["open"] == 100 and b5[0]["close"] == 104.5
    assert b5[1]["open"] == 105 and b5[1]["close"] == 105.5
