"""Unit tests for the multi-symbol GEX publisher (pure/offline)."""

from __future__ import annotations

import asyncio


def test_parse_symbols_splits_and_uppercases():
    from src.runner.gexpub import parse_symbols

    assert parse_symbols("qqq, spy nvda") == ["QQQ", "SPY", "NVDA"]
    assert parse_symbols("") == []
    assert parse_symbols("  qqq ,, spy ") == ["QQQ", "SPY"]


def test_select_symbols_filters_dedupes_and_caps():
    from src.data.gexfocus import MAX_STREAMS, SUPPORTED, select_symbols

    assert MAX_STREAMS == 3
    # unsupported dropped, order kept, duplicates removed, capped
    assert select_symbols(["qqq", "AMD", "spy", "QQQ", "nvda", "aapl"]) == \
        ["QQQ", "SPY", "NVDA"]
    assert select_symbols(["AMD"]) == []
    assert len(select_symbols(sorted(SUPPORTED))) == MAX_STREAMS
    # cap is a parameter (never below 1)
    assert select_symbols(sorted(SUPPORTED), max_streams=2) == sorted(SUPPORTED)[:2]
    assert select_symbols(["qqq"], max_streams=0) == ["QQQ"]


def test_provider_start_many_noop_cases():
    from src.data.gex_provider import NullGexProvider
    from src.data.gexfocus import GexFocusProvider

    assert asyncio.run(NullGexProvider().start_many(["QQQ", "SPY"])) == []

    # Unsupported-only and no-key never start tasks (no network).
    assert asyncio.run(GexFocusProvider("").start_many(["AMD"])) == []
    assert asyncio.run(GexFocusProvider("key").start_many(["AMD"])) == []


def test_base_start_many_default_starts_first_only():
    from src.data.gex_provider import GexProvider

    class Fake(GexProvider):
        name = "fake"

        def __init__(self):
            self.started = []

        async def start(self, symbol):
            self.started.append(symbol)

        async def close(self):
            return None

        def context(self, symbol, price=None):
            return None

    f = Fake()
    assert asyncio.run(f.start_many(["QQQ", "SPY"])) == ["QQQ"]
    assert f.started == ["QQQ"]
    assert asyncio.run(f.start_many([])) == []


def test_watch_multi_one_provider_many_feeds(monkeypatch):
    """--symbols runs ONE provider with multi_ws=True and one feed per symbol."""
    import asyncio

    from src.runner import watch as watch_mod

    started_calls = {}

    class FakeProvider:
        name = "gexfocus"
        status = "ok"

        async def start_many(self, syms):
            started_calls["syms"] = list(syms)
            started_calls["multi"] = self._multi
            return list(syms)

        async def close(self):
            started_calls["closed"] = True

    def fake_build(settings, *, on_symbol=None, multi_ws=None):
        p = FakeProvider()
        p._multi = multi_ws
        started_calls["on_symbol"] = on_symbol
        return p

    feeds, publishes = [], []

    async def fake_feed(symbol, poll=15, replay=False, replay_date=None, *,
                        gexfocus=None, tag=None):
        feeds.append((symbol, tag))
        await asyncio.sleep(3600)

    async def fake_publish(symbol, provider, interval=1):
        publishes.append(symbol)
        await asyncio.sleep(3600)

    monkeypatch.setattr("src.data.gex_provider.build_provider", fake_build)
    monkeypatch.setattr(watch_mod, "_watch_feed", fake_feed)
    monkeypatch.setattr(watch_mod, "_publish_gex_loop", fake_publish)
    monkeypatch.setattr(watch_mod, "MULTI_WARMUP_SECONDS", 0)

    async def run():
        task = asyncio.create_task(watch_mod.watch_multi(["qqq", "spx"], poll=5))
        for _ in range(200):                 # real time: init_db does I/O
            await asyncio.sleep(0.01)
            if len(feeds) >= 2 and len(publishes) >= 2:
                break
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert started_calls["multi"] is True and started_calls["on_symbol"] is None
    assert started_calls["syms"] == ["QQQ", "SPX"]
    assert sorted(s for s, _ in feeds) == ["QQQ", "SPX"]
    assert sorted(t for _, t in feeds) == ["QQQ", "SPX"]      # tagged output
    assert sorted(publishes) == ["QQQ", "SPX"]                # one publisher per symbol
    assert started_calls.get("closed") is True
