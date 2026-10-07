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
    prompt = briefing._build_prompt(_market(), [{"name": "CPI", "time": "08:30 ET", "date": "2026-10-05"}],
                                    [{"title": "Stocks rally", "source": "X", "published": ""}])
    assert "S&P futures" in prompt
    assert "CPI" in prompt
    assert "Stocks rally" in prompt


def test_summarize_falls_back_without_key(monkeypatch):
    monkeypatch.setattr(briefing.settings, "gemini_api_key", "", raising=False)
    out = asyncio.run(briefing.summarize_market(_market(), [], []))
    assert "BIAS:" in out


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
    monkeypatch.setattr(
        brief_mod, "fetch_headlines",
        lambda *a, **k: [{"source": "CNBC", "title": long_title, "published": ""}],
    )

    async def fake_summary(*a, **k):
        return "Summary. BIAS: test."

    monkeypatch.setattr(brief_mod, "summarize_market", fake_summary)

    brief_mod.print_brief("SPY", ai=True)
    out = capsys.readouterr().out
    assert "NEXTWEEKTAIL" in out  # tail survives wrapping (not cut at 90 chars)
    assert "ECONOMY & MARKETS" in out
