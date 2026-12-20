"""Provider factory and interface tests — the swappable GEX layer."""

from unittest.mock import AsyncMock

import pytest

from src.data.gex_provider import (
    FlashAlphaAdapter,
    GexFocusAdapter,
    NullGexProvider,
    build_provider,
)
from src.engine.scoring import score_signal


class FakeSettings:
    """Minimal stand-in for Settings, to exercise the factory branches."""

    gex_provider = "none"
    gexfocus_api_key = ""
    flashalpha_api_key = ""
    gexfocus_refresh_seconds = 60
    gexfocus_max_age_seconds = 120
    gexfocus_stream_max_age_seconds = 60
    gexfocus_score_enabled = True
    gexfocus_gex_points = 5
    gexfocus_flow_points = 5
    gexfocus_ladder_enabled = True
    gexfocus_velocity_points = 0
    flashalpha_refresh_seconds = 900
    flashalpha_max_age_seconds = 120
    flashalpha_daily_budget = 5


def test_factory_defaults_to_null_without_config():
    s = FakeSettings()
    assert isinstance(build_provider(s), NullGexProvider)
    s.gex_provider = "gexfocus"
    assert isinstance(build_provider(s), NullGexProvider)  # no key
    s.gexfocus_api_key = "k"
    assert isinstance(build_provider(s), GexFocusAdapter)


def test_factory_respects_symbol_support():
    s = FakeSettings()
    s.gex_provider = "gexfocus"
    s.gexfocus_api_key = "k"
    # GEXfocus serves a fixed universe; an unsupported symbol disables it.
    assert isinstance(build_provider(s, on_symbol="ZZZZ"), NullGexProvider)
    assert isinstance(build_provider(s, on_symbol="QQQ"), GexFocusAdapter)


def test_factory_multi_ws_override():
    s = FakeSettings()
    s.gex_provider = "gexfocus"
    s.gexfocus_api_key = "k"
    # settings default off (watch keeps per-ticker sockets)
    assert build_provider(s)._inner.multi_ws is False
    # gexpub opts in regardless of the settings flag
    assert build_provider(s, multi_ws=True)._inner.multi_ws is True
    s.gexfocus_multi_ws = True
    assert build_provider(s, multi_ws=False)._inner.multi_ws is False
    assert build_provider(s)._inner.multi_ws is True


def test_factory_flashalpha_branch():
    s = FakeSettings()
    s.gex_provider = "flashalpha"
    assert isinstance(build_provider(s), NullGexProvider)  # no key
    s.flashalpha_api_key = "k"
    assert isinstance(build_provider(s), FlashAlphaAdapter)


def test_factory_explicit_none():
    s = FakeSettings()
    for value in ("none", "off", "disabled", ""):
        s.gex_provider = value
        assert isinstance(build_provider(s), NullGexProvider)


@pytest.mark.asyncio
async def test_null_provider_is_inert():
    p = NullGexProvider()
    await p.start("SPY")
    assert p.context("SPY") is None
    assert p.status == "disabled"
    await p.close()


@pytest.mark.asyncio
async def test_gexfocus_adapter_forwards_lifecycle(monkeypatch):
    from src.data import gexfocus as mod

    started = {}
    closed = {}

    async def fake_start(self, symbol):
        started["symbol"] = symbol

    async def fake_close(self):
        closed["done"] = True

    monkeypatch.setattr(mod.GexFocusProvider, "start", fake_start)
    monkeypatch.setattr(mod.GexFocusProvider, "close", fake_close)

    adapter = GexFocusAdapter("key")
    await adapter.start("QQQ")
    await adapter.close()
    assert started["symbol"] == "QQQ"
    assert closed["done"] is True


def test_scoring_is_provider_agnostic():
    """Any provider filling the contract may adjust scores; vendor id is irrelevant."""
    base_context = {
        "regime": "trending_down", "session": "morning",
        "above_vwap": False, "above_prior_close": False,
        "vp_inside_value_area": True,
    }
    baseline = score_signal("PUT_BREAKOUT", base_context).total

    for vendor in ("gexfocus", "flashalpha", "somefuturevendor"):
        ctx = dict(base_context)
        ctx["gex_score_eligible"] = True
        ctx["gex"] = {
            "_provider": vendor, "_score_enabled": True,
            "_stale": False, "_flow_stale": True,
            "gex_regime": "negative", "gex_net": -2.0,
            "_gex_points": 5, "_flow_points": 5,
        }
        result = score_signal("PUT_BREAKOUT", ctx)
        assert result.total == baseline + 5, f"{vendor} did not apply the adjustment"
        assert result.breakdown["gex_structure"] == 5


def test_score_disabled_flag_is_honoured_across_providers():
    ctx = {
        "gex_score_eligible": True,
        "gex": {
            "_provider": "flashalpha", "_score_enabled": False,
            "_stale": False, "_flow_stale": True,
            "gex_regime": "negative", "_gex_points": 5, "_flow_points": 5,
        },
    }
    base = score_signal("PUT_BREAKOUT", {}).total
    assert score_signal("PUT_BREAKOUT", ctx).total == base


@pytest.mark.asyncio
async def test_watch_uses_factory_and_closes(monkeypatch):
    """watch() builds the provider from config and always closes it."""
    from src.config import settings
    from src.runner import watch as module

    monkeypatch.setattr(settings, "gex_provider", "gexfocus")
    monkeypatch.setattr(settings, "gexfocus_api_key", "test-key")

    fake = AsyncMock()
    fake.name = "gexfocus"
    fake.status = "receiving"
    fake.context = lambda *a, **k: None
    monkeypatch.setattr(module, "build_provider", lambda *a, **k: fake, raising=False)

    # build_provider is imported inside watch(); patch the module it comes from.
    monkeypatch.setattr("src.data.gex_provider.build_provider", lambda *a, **k: fake)
    monkeypatch.setattr(module, "_watch_feed", AsyncMock())
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())

    await module.watch(replay=False)
    fake.start.assert_awaited_once()
    fake.close.assert_awaited_once()
