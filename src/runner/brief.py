"""Pre-market brief — market context + economic calendar + headlines.

Usage:
    python -m src.runner.main brief
    python -m src.runner.main brief --symbol QQQ

Assembles three things that set the DAY's character (not the next tick):
  1. Market context  — futures, VIX, 10Y yield, SPY gap, prior levels
  2. Economic calendar — today's market-moving US releases (needs FRED_API_KEY)
  3. Headlines — recent market news (free RSS)

Then prints a heuristic "read" (risk-on/off, trend bias, event risk).

Honest note: this is CONTEXT, not signal. It tunes your filter and sizing;
entries still come from price signals.
"""

from __future__ import annotations

import asyncio
import textwrap
from datetime import date, datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from src.ai.briefing import summarize_market
from src.config import settings
from src.data.calendar import fetch_events, has_event_today
from src.data.news import fetch_headlines

C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "red": "\033[91m", "yellow": "\033[93m",
    "cyan": "\033[96m", "grey": "\033[90m", "white": "\033[97m",
}


# ---------------------------------------------------------------------------
# Market context
# ---------------------------------------------------------------------------


def gather_market(symbol: str = "SPY") -> Dict[str, dict]:
    """Pull futures/VIX/yields + SPY prior levels and pre-market range."""
    import yfinance as yf

    out: Dict[str, dict] = {}

    def _last_prev(ticker: str):
        h = yf.Ticker(ticker).history(period="5d", interval="1d")
        if len(h) == 0:
            return None, None
        last = float(h["Close"].iloc[-1])
        prev = float(h["Close"].iloc[-2]) if len(h) >= 2 else last
        return last, prev

    for name, tk in [("ES", "ES=F"), ("NQ", "NQ=F"), ("VIX", "^VIX"), ("TNX", "^TNX")]:
        try:
            last, prev = _last_prev(tk)
            if last is not None:
                out[name] = {"last": last, "chg_pct": ((last / prev - 1) * 100) if prev else 0.0}
        except Exception:
            continue

    # SPY prior-day levels + pre-market range
    try:
        h = yf.Ticker(symbol).history(period="5d", interval="1d")
        if len(h) >= 2:
            out["prior"] = {
                "h": float(h["High"].iloc[-2]),
                "l": float(h["Low"].iloc[-2]),
                "c": float(h["Close"].iloc[-2]),
            }
    except Exception:
        pass

    try:
        pm = yf.Ticker(symbol).history(period="1d", interval="1m", prepost=True)
        if len(pm):
            today = pm.index[-1].date()
            todays = pm[pm.index.date == today]
            if len(todays):
                out["premarket"] = {
                    "last": float(todays["Close"].iloc[-1]),
                    "high": float(todays["High"].max()),
                    "low": float(todays["Low"].min()),
                }
    except Exception:
        pass

    return out


# ---------------------------------------------------------------------------
# Heuristic read
# ---------------------------------------------------------------------------


def day_read(market: Dict[str, dict], events: List[Dict[str, str]]) -> str:
    """Turn the context into a plain-English day bias."""
    es = market.get("ES", {}).get("chg_pct", 0.0)
    nq = market.get("NQ", {}).get("chg_pct", 0.0)
    vix = market.get("VIX", {})
    tnx = market.get("TNX", {})
    prior = market.get("prior", {})
    pm = market.get("premarket", {})

    if es > 0.15 and nq > 0.15:
        risk = "risk-ON"
    elif es < -0.15 and nq < -0.15:
        risk = "risk-OFF"
    else:
        risk = "mixed"

    gap = ""
    if pm and prior.get("c"):
        g = (pm["last"] / prior["c"] - 1) * 100
        gap = f" · gap {g:+.2f}%"

    vix_note = ""
    if vix:
        vix_note = " · calm" if vix.get("chg_pct", 0) <= 0 else " · rising"

    tnx_note = ""
    if tnx:
        chg = tnx.get("chg_pct", 0)
        tnx_note = " · yields up" if chg > 0.3 else (" · yields down" if chg < -0.3 else " · yields flat")

    if risk == "risk-ON":
        bias = "lean CALLS · don't fade strength"
    elif risk == "risk-OFF":
        bias = "lean PUTS · don't fade weakness"
    else:
        bias = "mixed — wait for the signal"

    ev = " · ⚠ EVENT DAY" if has_event_today(events) else " · no major events"
    return f"{risk}{gap}{vix_note}{tnx_note} → {bias}{ev}"


# ---------------------------------------------------------------------------
# Printer
# ---------------------------------------------------------------------------


def _chg(v: float) -> str:
    color = C["green"] if v >= 0 else C["red"]
    return f"{color}{v:+.2f}%{C['reset']}"


def _is_premarket_now() -> bool:
    """True before 9:30 ET (so the session line is genuinely pre-market)."""
    now = datetime.now(ZoneInfo("America/New_York"))
    return (now.hour, now.minute) < (9, 30)


def print_brief(symbol: str = "SPY", ai: bool = True) -> None:
    """Fetch and print the full pre-market brief."""
    # Silence structlog so the brief output stays clean
    import logging as _logging
    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    # Silence the verbose AFC deprecation warning from the Gemini SDK.
    import warnings as _warnings
    _warnings.filterwarnings("ignore", message=".*AFC.*")

    market = gather_market(symbol)
    events = fetch_events(settings.fred_api_key, days=1)
    headlines = fetch_headlines(limit=8)

    print(f"\n{C['bold']}{'=' * 60}{C['reset']}")
    print(f"{C['bold']}  {symbol} PRE-MARKET BRIEF — {datetime.now().strftime('%a %b %d %Y')}{C['reset']}")
    print(f"{C['bold']}{'=' * 60}{C['reset']}")

    # ---- Market ----
    print(f"\n{C['cyan']}MARKET{C['reset']}")
    for name, label in [("ES", "ES futures"), ("NQ", "NQ futures"), ("VIX", "VIX"), ("TNX", "10Y yield")]:
        if name in market:
            d = market[name]
            unit = "" if name == "TNX" else f"  ({d['last']:.2f})"
            print(f"  {label:<12} {_chg(d['chg_pct'])}{unit}")
    if "prior" in market:
        p = market["prior"]
        print(f"  {symbol} prior    H {p['h']:.2f}  L {p['l']:.2f}  C {p['c']:.2f}")
    if "premarket" in market:
        pm = market["premarket"]
        prior_c = market.get("prior", {}).get("c")
        gap = (pm["last"] / prior_c - 1) * 100 if prior_c else 0
        label = "pre-market" if _is_premarket_now() else "session   "
        print(f"  {label}    last {pm['last']:.2f}  range {pm['low']:.2f}–{pm['high']:.2f}  "
              f"gap {gap:+.2f}%")

    # ---- Calendar ----
    print(f"\n{C['cyan']}CALENDAR{C['reset']}")
    if not settings.fred_api_key:
        print(f"  {C['yellow']}(set FRED_API_KEY in .env to auto-pull events){C['reset']}")
    elif not events:
        print("  No major US releases in the next day.")
    else:
        today = date.today().isoformat()
        for e in events:
            tag = "TODAY" if e["date"] == today else e["date"]
            t = f"  {e['time']}" if e["time"] else ""
            print(f"  [{tag}] {e['name']}{t}")

    # ---- Headlines ----
    print(f"\n{C['cyan']}HEADLINES{C['reset']}")
    if not headlines:
        print("  (no headlines available)")
    else:
        for h in headlines:
            wrapped = textwrap.wrap(h["title"], width=92) or [""]
            print(f"  {C['dim']}{h['source']:<14}{C['reset']} {wrapped[0]}")
            for line in wrapped[1:]:
                print(" " * 17 + line)

    # ---- AI summary ----
    print(f"\n{C['cyan']}ECONOMY & MARKETS{C['reset']}")
    if ai:
        summary = asyncio.run(summarize_market(market, events, headlines))
    else:
        from src.ai.briefing import _heuristic
        summary = _heuristic(market, events)
    for line in textwrap.wrap(summary, width=94) or [summary]:
        print(f"  {line}")

    # ---- Read ----
    print(f"\n{C['cyan']}READ{C['reset']}")
    print(f"  {C['bold']}{day_read(market, events)}{C['reset']}")
    print(f"\n  {C['dim']}Context only — entries still come from price signals.{C['reset']}\n")
