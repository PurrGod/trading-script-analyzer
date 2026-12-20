"""OpenRouter client + live context panel tests (no network)."""

from unittest.mock import AsyncMock, patch

import pytest

from src.data.openrouter import build_prompt, summarize


def test_build_prompt_includes_all_sections():
    ctx = {
        "macro": {"ES": {"chg_pct": -0.42}, "VIX": {"chg_pct": 5.1}},
        "flow": {"in": [("OIL", 3.59), ("XLE", 2.63)],
                 "out": [("XLP", -2.01)]},
        "rotation": {"note": "Energy/inflation rotation"},
        "events": [{"time": "09:45 ET", "name": "Flash PMI"}],
        "headlines": [{"title": "Brent tops $116"}],
    }
    p = build_prompt(ctx)
    assert "MACRO" in p
    assert "ES futures -0.42%" in p
    assert "SECTORS IN" in p and "OIL +3.59%" in p
    assert "SECTORS OUT" in p
    assert "ROTATION" in p
    assert "CALENDAR" in p
    assert "Brent tops $116" in p


def test_build_prompt_handles_empty_context():
    # The ET clock is always present now — it anchors the model so a dated
    # event cannot be read as undated.
    out = build_prompt({})
    assert out.startswith("NOW: ")
    assert "ET" in out


def test_build_prompt_calendar_and_headlines_carry_dates():
    ctx = {
        "events": [{"date": "2026-11-05", "time": "14:00 ET",
                    "name": "FOMC Statement"}],
        "headlines": [{"title": "CPI cools",
                       "published": "2026-11-02T18:40:00+00:00"}],
    }
    p = build_prompt(ctx)
    assert "2026-11-05" in p            # the event date is in the prompt
    assert "FOMC Statement" in p
    assert "2026-11-02" in p            # the headline date is in the prompt


def test_context_read_prompt_is_market_news_not_chart_or_gamma():
    from src.data.openrouter import SYSTEM_PROMPT

    p = build_prompt({"gex": {"flip": 678., "price": 679.},
                      "levels": {"prior_high": 680.},
                      "headlines": [{"source": "CNBC", "title": "Anthropic announcement",
                                     "published": "2026-11-10T15:00:00+00:00"}]})
    assert "GEX:" not in p and "LEVELS:" not in p
    assert "2026-11-10 10:00 ET | CNBC | Anthropic" in p
    assert "Do NOT discuss chart price action" in SYSTEM_PROMPT
    assert "do NOT browse, scrape" in SYSTEM_PROMPT


def test_build_prompt_pairs_moves_with_coincident_headlines():
    ctx = {"move_news": [{
        "symbol": "QQQ", "start": "2026-11-17T10:05:00-05:00",
        "end": "2026-11-17T10:45:00-05:00", "direction": "down",
        "points": -11.7, "atr_multiple": 3.9, "low": 646.65, "high": 660.1,
        "headlines": [{"title": "Nvidia board forms export committee",
                       "source": "Yahoo", "published_et": "2026-11-17 10:02 ET",
                       "offset_min": -3.0}],
    }]}
    p = build_prompt(ctx)
    assert "SHARP MOVES" in p
    assert "TIMING COINCIDENCES" in p
    assert "QQQ 10:05->10:45 ET down -11.70 pts (3.9x ATR)" in p
    assert "Nvidia board forms export committee" in p
    assert "-3 min vs move start" in p


def test_build_prompt_move_without_headline_and_quiet_session():
    ctx = {"move_news": [{
        "symbol": "SPY", "start": "2026-11-17T10:30:00-05:00",
        "end": "2026-11-17T10:45:00-05:00", "direction": "down",
        "points": -5.0, "atr_multiple": 2.0, "low": 729.0, "high": 735.0,
        "headlines": [],
    }]}
    assert "no headline in the +/-15 min window" in build_prompt(ctx)
    quiet = build_prompt({"prices": {"bars": {"QQQ": []}}})
    assert "none detected today" in quiet
    assert "SHARP MOVES" not in build_prompt({})


def test_build_prompt_headline_tags_and_age_are_conditional():
    ctx = {"headlines": [
        {"title": "Nvidia slides", "source": "CNBC",
         "published": "2026-11-17T15:00:00+00:00",
         "symbols": ["NVDA"], "age_minutes": 12.0},
        {"title": "Plain story", "source": "CNBC",
         "published": "2026-11-17T15:00:00+00:00"},
    ]}
    p = build_prompt(ctx)
    assert "Nvidia slides [NVDA] (12 min old)" in p
    assert "Plain story" in p and "Plain story [" not in p


def test_system_prompt_requires_coincidence_not_causation():
    from src.data.openrouter import SYSTEM_PROMPT

    assert "TIMING COINCIDENCES" in SYSTEM_PROMPT
    assert "cannot have triggered it" in SYSTEM_PROMPT
    assert "nothing material has changed" in SYSTEM_PROMPT


def test_build_prompt_includes_model_impact_and_why():
    ctx = {"headlines": [{"title": "NSA outage", "source": "NBC",
                          "published": "2026-11-17T18:50:00+00:00",
                          "impact": "high", "affects": ["SPY", "QQQ"],
                          "why": "Outage could weigh on tech sentiment."}]}
    p = build_prompt(ctx)
    assert "[impact:high affects:SPY/QQQ]" in p
    assert "model note (estimate): Outage could weigh on tech sentiment." in p


def test_system_prompt_is_plain_english_for_retail():
    from src.data.openrouter import SYSTEM_PROMPT

    assert "retail" in SYSTEM_PROMPT
    assert "plain English" in SYSTEM_PROMPT
    assert "ESTIMATES" in SYSTEM_PROMPT


def test_per_window_model_overrides_and_shared_fallback(monkeypatch):
    from src.data.openrouter import read_model, settings

    monkeypatch.setattr(settings, "openrouter_model", "shared/model")
    monkeypatch.setattr(settings, "openrouter_context_model", "")
    monkeypatch.setattr(settings, "openrouter_gex_model", "")
    assert read_model("context") == read_model("gex") == "shared/model"
    monkeypatch.setattr(settings, "openrouter_context_model", "context/model")
    assert read_model("context") == "context/model"
    assert read_model("gex") == "shared/model"


@pytest.mark.asyncio
async def test_requests_use_the_model_named_for_each_window(monkeypatch):
    import src.data.openrouter as client

    monkeypatch.setattr(client.settings, "openrouter_context_model", "cheap/context")
    monkeypatch.setattr(client.settings, "openrouter_gex_model", "cheap/gex")
    chat = AsyncMock(return_value="read")
    monkeypatch.setattr(client, "_chat", chat)
    await client.summarize({"headlines": []})
    assert chat.call_args.kwargs["model"] == "cheap/context"
    await client.summarize_gex({"price": 1.})
    assert chat.call_args.kwargs["model"] == "cheap/gex"


def test_gex_prompt_includes_clock_ladder_and_ignores_far_strikes():
    from src.data.openrouter import _gex_prompt

    gex = {"price": 691.5, "shape_regime": "negative", "regime": "negative",
           "net_gex": -0.4, "flip": 687.6, "ndf": -1.4e8,
           "ladder": [{"strike": 690.0, "total": -9.0e9},
                      {"strike": 695.0, "total": 1.2e9},
                      {"strike": 640.0, "total": 1e6}]}
    p = _gex_prompt(gex)
    assert p.startswith("NOW: ")
    assert "shape near price: negative" in p
    assert "690: -9.00" in p            # in-window strike is present
    assert "640:" not in p              # far strike is outside the +/-8 window


@pytest.mark.asyncio
async def test_summarize_gex_returns_none_without_key():
    from src.data.openrouter import summarize_gex

    assert await summarize_gex({"price": 1.0}, api_key="") is None
    assert await summarize_gex({}, api_key="") is None


@pytest.mark.asyncio
async def test_summarize_returns_none_without_key():
    assert await summarize({}, api_key="") is None


@pytest.mark.asyncio
async def test_summarize_gex_uses_the_gex_prompt_and_parses():
    from src.data.openrouter import summarize_gex

    class Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "Grinding down."}}]}

    with patch("httpx.AsyncClient") as mock_client:
        post = AsyncMock(return_value=Resp())
        mock_client.return_value.__aenter__.return_value.post = post
        out = await summarize_gex(
            {"price": 691.5, "shape_regime": "negative",
             "ladder": [{"strike": 690.0, "total": -9e9}]},
            api_key="test-key", base_url="https://x/v1")
    assert out == "Grinding down."
    body = post.call_args.kwargs["json"]
    assert "dealer-gamma" in body["messages"][0]["content"]
    assert "690: -9.00" in body["messages"][1]["content"]


@pytest.mark.asyncio
async def test_summarize_parses_openai_shape():
    class Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "  Markets are mixed.  "}}]}

    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(
            return_value=Resp())
        out = await summarize({"macro": {}}, api_key="test-key")
    assert out == "Markets are mixed."


@pytest.mark.asyncio
async def test_summarize_swallows_http_error():
    class Resp:
        status_code = 500

        def json(self):
            return {}

    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(
            return_value=Resp())
        assert await summarize({}, api_key="test-key") is None


@pytest.mark.asyncio
async def test_summarize_swallows_exception():
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(
            side_effect=RuntimeError("network down"))
        assert await summarize({}, api_key="test-key") is None


@pytest.mark.asyncio
async def test_summarize_never_logs_the_key(caplog):
    import logging

    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(
            side_effect=RuntimeError("boom"))
        with caplog.at_level(logging.DEBUG):
            await summarize({}, api_key="sk-or-secret-value")
    assert "sk-or-secret-value" not in caplog.text
