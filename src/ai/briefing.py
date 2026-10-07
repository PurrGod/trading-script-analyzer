"""AI-generated macro summary for the pre-market brief.

Turns the market context + calendar + headlines into a short, plain-English
"state of the economy and markets" blurb focused on what matters for SPY
today. Uses Gemini (same client as the signal evaluator).

Falls back to a deterministic heuristic when there's no API key or the call
fails — the brief must never break because the LLM is unavailable.
"""

from __future__ import annotations

import asyncio
import os
import warnings
from typing import Dict, List

# Suppress the verbose AFC deprecation warning from the Gemini SDK.
# It's harmless, but it bleeds into the brief and ruins the output.
warnings.filterwarnings("ignore", message=".*AFC.*")
os.environ.setdefault("GRPC_VERBOSITY", "ERROR")

from google import genai
from google.genai import types

from src.config import settings
from src.data.calendar import has_event_today
from src.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_MODEL = "gemini-flash-latest"
"""Preferred Gemini model (tracks the latest stable flash)."""

MODEL_CANDIDATES = [
    "gemini-flash-latest",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
]
"""Tried in order; first one that responds wins."""

RETRYABLE = ("503", "429", "unavailable", "high demand", "overloaded")

TEMPERATURE = 0.4
MAX_OUTPUT_TOKENS = 2048
"""Generous budget — newer Gemini models spend tokens "thinking" first."""

SYSTEM_INSTRUCTION = (
    "You are a concise macro strategist writing a 3-4 sentence pre-market "
    "brief for an intraday SPY options scalper. Explain the state of the US "
    "economy and markets in plain English — what is driving risk sentiment "
    "and what it means for SPY today. Be direct and specific. Do not give "
    "financial advice or price predictions. End with a final line exactly in "
    "the form: 'BIAS: <one short phrase>'."
)


def _build_prompt(market: Dict[str, dict], events: List[dict], headlines: List[dict]) -> str:
    lines = ["Here is today's market context:", "", "MARKET DATA:"]
    labels = {"ES": "S&P futures (ES)", "NQ": "Nasdaq futures (NQ)", "VIX": "VIX", "TNX": "10Y yield"}
    for key, label in labels.items():
        if key in market:
            lines.append(f"  {label}: {market[key]['chg_pct']:+.2f}% (level {market[key]['last']:.2f})")
    if "prior" in market:
        p = market["prior"]
        lines.append(f"  SPY prior day: H {p['h']:.2f} L {p['l']:.2f} C {p['c']:.2f}")
    if "premarket" in market:
        pm = market["premarket"]
        lines.append(f"  SPY session range: {pm['low']:.2f}-{pm['high']:.2f}, last {pm['last']:.2f}")

    lines.append("")
    lines.append("ECONOMIC CALENDAR (today):")
    today_events = [e for e in events if True]  # already scoped by caller
    if not today_events:
        lines.append("  (none reported)")
    for e in today_events[:10]:
        t = f" at {e['time']}" if e.get("time") else ""
        lines.append(f"  {e['name']}{t}")

    lines.append("")
    lines.append("HEADLINES:")
    for h in headlines[:10]:
        lines.append(f"  - {h['title']}")

    return "\n".join(lines)


def _heuristic(market: Dict[str, dict], events: List[dict]) -> str:
    es = market.get("ES", {}).get("chg_pct", 0.0)
    nq = market.get("NQ", {}).get("chg_pct", 0.0)
    vix = market.get("VIX", {})
    tnx = market.get("TNX", {})

    risk = "risk-on" if es > 0.15 and nq > 0.15 else ("risk-off" if es < -0.15 and nq < -0.15 else "mixed")
    vix_note = "volatility easing" if vix.get("chg_pct", 0) <= 0 else "volatility picking up"
    tnx_note = "yields rising" if tnx.get("chg_pct", 0) > 0.3 else (
        "yields falling" if tnx.get("chg_pct", 0) < -0.3 else "yields steady"
    )
    ev = "Major economic releases are scheduled today." if has_event_today(events) else "No major releases today."

    return (
        f"Futures are {risk} (ES {es:+.2f}%, NQ {nq:+.2f}%), with {vix_note} and {tnx_note}. "
        f"{ev} "
        f"BIAS: {'lean long / buy strength' if risk == 'risk-on' else ('lean short / sell weakness' if risk == 'risk-off' else 'mixed — wait for confirmation')}."
    )


async def _generate(client, model: str, prompt: str, attempts: int = 2) -> str | None:
    """Call one model, retrying transient (429/503) errors briefly."""
    for a in range(attempts):
        try:
            resp = await client.aio.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    temperature=TEMPERATURE,
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                ),
            )
            text = (resp.text or "").strip()
            if text:
                return text
        except Exception as e:
            msg = str(e).lower()
            if any(k in msg for k in RETRYABLE) and a < attempts - 1:
                await asyncio.sleep(1.0)
                continue
            logger.debug("brief_summary_model_failed", model=model, error=str(e))
            return None
    return None


async def summarize_market(
    market: Dict[str, dict],
    events: List[dict],
    headlines: List[dict],
    model: str | None = None,
) -> str:
    """Return a short macro summary blurb (Gemini, with heuristic fallback)."""
    if not settings.gemini_api_key:
        return _heuristic(market, events)

    prompt = _build_prompt(market, events, headlines)
    candidates = [model] if model else MODEL_CANDIDATES

    # ── hard cap on the whole thing: never hang the brief ──
    try:
        client = genai.Client(api_key=settings.gemini_api_key)
        for m in candidates[:3]:  # stop after first 3 models
            text = await asyncio.wait_for(_generate(client, m, prompt), timeout=15)
            if text:
                return text
    except (asyncio.TimeoutError, Exception) as e:
        logger.debug("brief_summary_failed", error=str(e))

    return _heuristic(market, events)
