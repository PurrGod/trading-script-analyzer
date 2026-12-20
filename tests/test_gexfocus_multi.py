"""One websocket for several tickers (ws/ndf-multi): routing and the cap of eight."""

import asyncio
import json
import logging

import pytest

from src.data import gexfocus
from src.data.gexfocus import MULTI_MAX_STREAMS, GexFocusProvider, select_symbols

TICK = {"ticker": "QQQ", "ts": "2026-12-15T09:31:02-05:00", "price": 633.1,
        "ndf": 1.5e8, "fep": 632.9}


class _FakeSocket:
    def __init__(self, messages, provider):
        self._messages = list(messages)
        self._provider = provider

    async def recv(self):
        if self._messages:
            return self._messages.pop(0)
        # End the stream loop cleanly once the scripted messages are consumed.
        self._provider.auth_failed = True
        return "{}"


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    real_sleep = asyncio.sleep

    async def _instant(_seconds=0, *args, **kwargs):
        await real_sleep(0)          # skip the backoff but still yield to the loop
    monkeypatch.setattr(gexfocus.asyncio, "sleep", _instant)


def _patch_connect(monkeypatch, messages, provider, urls, *, connections=1):
    """Serve `messages` on the first connection; any later connection ends the loop."""
    count = {"n": 0}

    class _Connect:
        def __init__(self, url, **kwargs):
            urls.append(url)
            count["n"] += 1
            self.number = count["n"]

        async def __aenter__(self):
            if self.number > connections:
                provider.auth_failed = True
                return _FakeSocket([], provider)
            return _FakeSocket(messages, provider)

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(gexfocus.websockets, "connect", _Connect)


def _provider(symbols):
    p = GexFocusProvider("test-key", multi_ws=True)
    p.ws_logger = logging.getLogger("test.gexfocus.multi")
    p.statuses = {s: "connecting" for s in symbols}
    p.status = "connecting"
    return p


def test_select_symbols_cap_is_eight_for_multi():
    names = ["SPX", "QQQ", "SPY", "NVDA", "TSLA", "META", "AAPL", "MSFT", "AMZN", "GOOGL", "AMD"]
    assert MULTI_MAX_STREAMS == 8
    assert len(select_symbols(names, MULTI_MAX_STREAMS)) == 8
    assert select_symbols(["qqq", "QQQ", "nope", "spy"], 8) == ["QQQ", "SPY"]


def test_multi_stream_routes_each_tick_to_its_ticker(monkeypatch):
    provider = _provider(["QQQ", "SPY"])
    spy_tick = {**TICK, "ticker": "SPY", "ts": "2026-12-15T09:31:03-05:00", "ndf": -2.0e8}
    stranger = {**TICK, "ticker": "AAPL"}
    messages = [
        json.dumps({"type": "ws_subscribed", "tickers": ["QQQ", "SPY"], "connection_id": "c1"}),
        json.dumps(TICK),
        json.dumps(spy_tick),
        json.dumps(stranger),                       # not subscribed here: ignored
        json.dumps(TICK),                           # same timestamp: not newer, ignored
    ]
    urls = []
    _patch_connect(monkeypatch, messages, provider, urls)
    asyncio.run(provider._stream_multi(["QQQ", "SPY"]))

    assert urls[0].startswith(gexfocus.MULTI_URL + "?")
    assert "tickers=QQQ%2CSPY" in urls[0]
    assert provider.streams["QQQ"]["ndf"] == pytest.approx(1.5e8)
    assert provider.streams["SPY"]["ndf"] == pytest.approx(-2.0e8)
    assert "AAPL" not in provider.streams
    assert provider.statuses["QQQ"] == "stream receiving (multi)"


def test_multi_stream_reports_rejection(monkeypatch):
    provider = _provider(["QQQ", "SPY"])
    messages = [json.dumps({"type": "ws_rejected", "reason": "duplicate_active_connection",
                            "retry_after_seconds": 60})]
    history = []
    original = provider._set_status

    def _record(symbol, text):
        history.append((symbol, text))
        original(symbol, text)

    provider._set_status = _record
    _patch_connect(monkeypatch, messages, provider, [])
    asyncio.run(provider._stream_multi(["QQQ", "SPY"]))
    rejected = "ws_rejected: duplicate_active_connection"
    assert ("QQQ", rejected) in history and ("SPY", rejected) in history


def test_normalize_stream_keeps_per_side_premium_split():
    tick = {**TICK, "call_buy_premium": 4.0e6, "call_sell_premium": 3.5e6,
            "put_buy_premium": 2.0e6, "put_sell_premium": 2.6e6,
            "call_buy_premium_0dte": 1.0e6, "call_sell_premium_0dte": 0.7e6,
            "put_buy_premium_0dte": 0.5e6, "put_sell_premium_0dte": 0.9e6}
    item = gexfocus.normalize_stream(tick, "QQQ")
    for key in gexfocus.PREMIUM_SIDE_KEYS:
        assert item[key] is not None
    assert item["call_buy_premium_0dte"] == pytest.approx(1.0e6)
    assert item["put_sell_premium_0dte"] == pytest.approx(0.9e6)


def test_normalize_stream_keeps_filtered_ndf_and_gex_sign():
    item = gexfocus.normalize_stream({**TICK, "ndf_filtered": -8.1e8, "gex_positive": False}, "QQQ")
    assert item["ndf_filtered"] == pytest.approx(-8.1e8)
    assert item["gex_positive"] is False
    odd = gexfocus.normalize_stream({**TICK, "gex_positive": 1}, "QQQ")
    assert odd["gex_positive"] is None          # non-bool is not a flag


def test_normalize_maps_keeps_gross_per_strike():
    payload = {"ticker": "QQQ", "gex": {
        "ticker": "QQQ", "ts_iso": "2026-12-15T15:00:00+00:00", "spot": 630.0,
        "net_exposure": 1e9, "max_strike": 630.0,
        "bars": [{"strike": 630.0, "calls": 2e8, "puts": -1e8, "total": 1e8, "gross": 3e8}]}}
    bar = gexfocus.normalize_maps(payload, "QQQ")["gex"]["bars"][0]
    assert bar["gross"] == pytest.approx(3e8)


def test_default_provider_keeps_one_socket_per_ticker():
    p = GexFocusProvider("test-key")
    assert p.multi_ws is False


def test_unsupported_ticker_parse():
    msg = "unsupported ticker: MU. Valid: ['aapl', 'qqq', 'spy']"
    assert gexfocus._unsupported_ticker(msg) == "MU"
    assert gexfocus._unsupported_ticker("duplicate_active_connection") is None
    assert gexfocus._unsupported_ticker(None) is None


def test_multi_stream_drops_unsupported_ticker_and_resubscribes(monkeypatch):
    provider = _provider(["QQQ", "MU", "SPY"])
    conn1 = [json.dumps({"type": "ws_rejected", "reason": "invalid_subscription",
                         "message": "unsupported ticker: MU. Valid: ['qqq', 'spy']"})]
    spy_tick = {**TICK, "ticker": "SPY", "ts": "2026-12-15T09:31:04-05:00"}
    conn2 = [json.dumps({"type": "ws_subscribed", "tickers": ["QQQ", "SPY"]}),
             json.dumps(TICK), json.dumps(spy_tick)]
    urls = []
    count = {"n": 0}

    class _Connect:
        def __init__(self, url, **kwargs):
            urls.append(url)
            count["n"] += 1
            self.number = count["n"]

        async def __aenter__(self):
            if self.number == 1:
                return _FakeSocket(conn1, provider)
            if self.number == 2:
                return _FakeSocket(conn2, provider)
            provider.auth_failed = True
            return _FakeSocket([], provider)

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(gexfocus.websockets, "connect", _Connect)
    asyncio.run(provider._stream_multi(["QQQ", "MU", "SPY"]))
    assert "tickers=QQQ%2CMU%2CSPY" in urls[0]
    assert "tickers=QQQ%2CSPY" in urls[1]          # MU dropped, rest resubscribed
    assert "MU" not in provider.streams
    assert provider.streams["QQQ"]["ndf"] == pytest.approx(1.5e8)
    assert provider.streams["SPY"]["ndf"] == pytest.approx(1.5e8)
    assert provider.statuses["MU"] == "not vendor-streamable; dropped"


def test_start_many_task_layout_both_modes():
    """Weekly polling runs per symbol in BOTH modes; multi adds exactly one socket."""
    for multi in (False, True):
        p = GexFocusProvider("test-key", multi_ws=multi, weekly_enabled=True)
        calls = []

        def recorder(name):
            async def _run(arg):
                calls.append((name, arg))
            return _run

        p._poll_maps = recorder("maps")
        p._stream = recorder("stream")
        p._poll_weekly = recorder("weekly")
        p._stream_multi = recorder("multi")

        async def run():
            started = await p.start_many(["QQQ", "SPY"])
            await asyncio.gather(*p.tasks)
            await p.close()
            return started

        assert asyncio.run(run()) == ["QQQ", "SPY"]
        assert sorted(c for c in calls if c[0] == "maps") == [("maps", "QQQ"), ("maps", "SPY")]
        assert sorted(c for c in calls if c[0] == "weekly") == [
            ("weekly", "QQQ"), ("weekly", "SPY")]
        streams = [c for c in calls if c[0] == "stream"]
        multis = [c for c in calls if c[0] == "multi"]
        if multi:
            assert streams == [] and multis == [("multi", ["QQQ", "SPY"])]
        else:
            assert len(streams) == 2 and multis == []
