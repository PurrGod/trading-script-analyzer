"""Tests for the AI macro summary + brief printing."""

import asyncio

from src.ai import briefing


def _market():
    return {
        "ES": {"last": 7830.0, "chg_pct": 0.71},
        "NQ": {"last": 31300.0, "chg_pct": 0.81},
        "VIX": {"last": 15.6, "chg_pct": 1.9},
        "TNX": {"last": 5.35, "chg_pct": 0.97},
        "prior": {"h": 772.65, "l": 767.15, "c": 769.64},
        "premarket": {"last": 775.1, "high": 775.35, "low": 767.96},
    }


def test_heuristic_has_bias_and_risk():
    text = briefing._heuristic(_market(), [])
    assert "BIAS:" in text
    assert "risk-on" in text.lower()


def test_build_prompt_includes_context():
    prompt = briefing._build_prompt(
        _market(), [{"name": "CPI", "time": "08:30 ET", "date": "2026-10-05"}],
        [{"title": "Stocks rally", "source": "X", "published": ""}],
    )
    assert "S&P futures" in prompt
    assert "CPI" in prompt
    assert "Stocks rally" in prompt


def test_build_prompt_carries_source_time_snippet_and_release_result():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    event = {"name": "Producer Price Index", "date": "2026-11-13",
             "time": "08:30 ET", "impact": "high", "forecast": "0.4%", "actual": ""}
    headline = {
        "title": "Bank of America expects three Fed rate hikes",
        "source": "Example Financial News", "published": now.isoformat(),
        "topic": "RATES / CENTRAL BANK", "importance": "HIGH",
        "claim_type": "Bank forecast/commentary — not a Fed decision",
        "summary": "A bank forecast, not an announced policy decision.",
        "url": "https://example.test/rates",
    }
    status = {"successful_sources": ["Google News"], "failed_sources": {},
              "relevant_items": 1}
    prompt = briefing._build_prompt(_market(), [event], [headline], status)
    assert "ACTUAL NOT PROVIDED BY CALENDAR SOURCE" in prompt
    assert "forecast 0.4%" in prompt
    assert "Bank forecast/commentary" in prompt
    assert "publication time ET" in prompt
    assert "A bank forecast, not an announced policy decision." in prompt
    assert "https://example.test/rates" in prompt
    assert "1/1 feeds responding" in prompt


def test_deterministic_fallback_includes_top_headline_and_avoids_trade_command():
    headline = {
        "title": "Bank of America expects three Fed rate hikes",
        "source": "Example Financial News", "published": "2026-11-13T13:00:00+00:00",
        "importance": "HIGH", "topic": "RATES / CENTRAL BANK",
        "claim_type": "Bank forecast/commentary — not a Fed decision",
        "summary": "A bank forecast, not a policy decision.",
    }
    text = briefing._heuristic(_market(), [], [headline], {
        "successful_sources": ["Google News"], "failed_sources": {}, "relevant_items": 1,
    })
    assert "CATALYSTS:" in text
    assert headline["title"] in text
    assert "Bank forecast/commentary" in text
    assert "wait for price confirmation" in text
    assert "lean short" not in text


def test_summarize_falls_back_without_key(monkeypatch):
    monkeypatch.setattr(briefing.settings, "gemini_api_key", "", raising=False)
    out = asyncio.run(briefing.summarize_market(_market(), [], []))
    assert "BIAS:" in out
    assert "CATALYSTS:" in out


def test_summarize_falls_back_on_api_error(monkeypatch):
    monkeypatch.setattr(briefing.settings, "gemini_api_key", "fake", raising=False)

    class BoomClient:
        def __init__(self, *a, **k):
            raise RuntimeError("api down")

    monkeypatch.setattr(briefing.genai, "Client", BoomClient)
    out = asyncio.run(briefing.summarize_market(_market(), [], []))
    assert "BIAS:" in out


def test_print_brief_does_not_truncate_headlines(monkeypatch, capsys):
    from src.runner import brief as brief_mod

    long_title = ("Markets rally as investors weigh the latest inflation data and "
                  "position ahead of the Federal Reserve meeting NEXTWEEKTAIL")
    assert len(long_title) > 90

    monkeypatch.setattr(brief_mod, "gather_market", lambda symbol="SPY": _market())
    monkeypatch.setattr(brief_mod, "fetch_events", lambda *a, **k: [])
    monkeypatch.setattr(brief_mod, "fetch_events_exact", lambda *a, **k: [])
    monkeypatch.setattr(
        brief_mod, "fetch_headlines",
        lambda *a, **k: [{"source": "CNBC", "title": long_title, "published": ""}],
    )

    async def fake_summary(*a, **k):
        return "Summary. BIAS: test."

    monkeypatch.setattr(brief_mod, "summarize_market", fake_summary)

    brief_mod.print_brief("SPY", ai=True, save=False, premarket=False)
    out = capsys.readouterr().out
    assert "NEXTWEEKTAIL" in out  # tail survives wrapping (not cut at 90 chars)
    assert "ECONOMY & MARKETS" in out
