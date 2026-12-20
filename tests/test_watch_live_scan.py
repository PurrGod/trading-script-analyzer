"""Live watch optimisations: session gating and incremental scan cache."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd


def test_live_extended_open_boundaries():
    from src.runner.watch import _live_extended_open

    assert _live_extended_open(pd.Timestamp("2026-12-18 04:00", tz="America/New_York"))
    assert _live_extended_open(pd.Timestamp("2026-12-18 19:59:59", tz="America/New_York"))
    assert not _live_extended_open(pd.Timestamp("2026-12-18 03:59:59", tz="America/New_York"))
    assert not _live_extended_open(pd.Timestamp("2026-12-18 20:00", tz="America/New_York"))
    assert not _live_extended_open(pd.Timestamp("2026-12-19 10:00", tz="America/New_York"))


async def test_live_load_today_uses_incremental_cache(monkeypatch):
    import src.data.bars as source
    import src.engine.regime as regime_mod
    import src.engine.signal_detector as detector_mod
    import src.runner.watch as watch
    from src.config import settings

    monkeypatch.setattr(settings, "signal_policy", "risk_v2")
    now = pd.Timestamp.now(tz="America/New_York").tz_localize(None).floor("min")
    idx = pd.date_range(now - pd.Timedelta(minutes=149), periods=150, freq="min")
    close = pd.Series([100.0 + i * 0.01 for i in range(150)], index=idx)
    bars = pd.DataFrame({
        "open": close, "high": close + 0.05, "low": close - 0.05,
        "close": close, "volume": 1000.0,
    }, index=idx)
    bars.attrs = {"bars_provider": "webull"}
    monkeypatch.setattr(source, "fetch_live_bars", AsyncMock(return_value=bars))
    monkeypatch.setattr(watch, "_write_vp_state", lambda *a, **k: None)
    monkeypatch.setattr(watch, "load_brief_state", lambda **k: None)
    monkeypatch.setattr(watch, "_confirmed_signal", lambda *a, **kw: None)
    monkeypatch.setattr(watch, "_current_signal_bar", lambda ts: True)
    monkeypatch.setattr(watch, "_gex_session_bar", lambda ts: True)

    regime_calls = {"n": 0}

    def fake_regime(w):
        regime_calls["n"] += 1
        return SimpleNamespace(value="trending_up")

    monkeypatch.setattr(regime_mod, "detect_regime", fake_regime)

    class Detector:
        def evaluate(self, w, symbol):
            return []

    monkeypatch.setattr(detector_mod, "SignalDetector", Detector)
    gex = {"_stale": False, "_flow_stale": True, "_provider": "test",
           "_data_as_of": "2026-01-01T00:00:00-05:00",
           "gex_spot": float(close.iloc[-1]), "ladder": []}
    provider = SimpleNamespace(context=lambda *a: gex)

    cache = {}
    alert_seen = set()
    await watch._load_today("QQQ", live=True, alert_seen=alert_seen,
                            gexfocus=provider, live_cache=cache)
    first_calls = regime_calls["n"]
    assert first_calls >= 50  # first call primes the session cache
    assert cache["primed"] is True
    assert len(cache["regime_order"]) >= 50

    # Next poll: one new bar appended. Only the trailing window should be
    # evaluated; previous completed bars reuse the cached regime labels.
    regime_calls["n"] = 0
    new_idx = pd.date_range(now + pd.Timedelta(minutes=1), periods=1, freq="min")
    new_row = pd.DataFrame({
        "open": [101.5], "high": [101.55], "low": [101.45],
        "close": [101.51], "volume": [1100.0],
    }, index=new_idx)
    refreshed = pd.concat([bars, new_row])
    refreshed.attrs = {"bars_provider": "webull"}
    monkeypatch.setattr(source, "fetch_live_bars", AsyncMock(return_value=refreshed))

    await watch._load_today("QQQ", live=True, alert_seen=alert_seen,
                            gexfocus=provider, live_cache=cache)
    assert 1 <= regime_calls["n"] <= 3  # last bar + the newly completed bar
    assert len(cache["regime_order"]) > first_calls


async def test_watch_feed_skips_load_when_market_closed(monkeypatch):
    import src.runner.watch as watch

    monkeypatch.setattr(watch, "_live_extended_open", lambda now=None: False)
    load = AsyncMock(return_value=(None, [], [], []))
    monkeypatch.setattr(watch, "_load_today", load)
    task = asyncio.create_task(watch._watch_feed("QQQ", poll=1))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert load.await_count == 0
