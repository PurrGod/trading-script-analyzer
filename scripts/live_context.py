"""Live market context panel — a continuously refreshing brief.

Reuses the existing brief data gatherers (macro, rotation, calendar,
headlines) and optionally an OpenRouter model for a plain-English summary.

Usage:
    poetry run python scripts/live_context.py
    poetry run python scripts/live_context.py --symbol SPY --interval 300
    poetry run python scripts/live_context.py --ai                 # add LLM blurb
    poetry run python scripts/live_context.py --panel              # boxed sections
    poetry run python scripts/live_context.py --window             # own terminal

Controls (terminal):  q or Ctrl+C to exit.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

# ── palette ───────────────────────────────────────────────────────────────
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
GREY = "\033[90m"
WHITE = "\033[97m"
CLEAR = "\033[2J\033[H"
HIDE = "\033[?25l"
SHOW = "\033[?25h"

# Fixed height for the AI block, in wrapped lines. Keeping it constant stops
# the panel resizing between refreshes (see render()).
READ_LINES = 8


# ── headline tone (crude highlighter, NOT analysis) ────────────────────────
# Says which direction a headline LEANS for equities, so the eye knows where to
# look. It is a keyword heuristic and wrong on nuance — a rate HIKE is bearish,
# a dividend CUT is bearish, an analyst RAISING a target is bullish. Order
# matters: check the bearish phrases first.
_BAD_WORDS = (
    "cuts guidance", "cuts outlook", "cut guidance", "miss", "plunge", "plummet",
    "sink", "slide", "slides", "slump", "sell-off", "selloff", "tumble",
    "crash", "fall", "falls",
    "drop", "drops", "decline", "recession", "layoff", "tariff", "war",
    "conflict", "hike", "hawkish", "downgrade", "default", "bankrupt",
    "warning", "weak", "lawsuit", "probe", "fraud", "delay", "halt", "fear",
    "loss", "losses", "bearish", "sell", "risk",
)
_GOOD_WORDS = (
    "beat", "surge", "soar", "rally", "rallies", "jump", "jumps", "gain",
    "gains", "record", "optimism", "stimulus", "ceasefire", "deal", "agreement",
    "upgrade", "buyback", "dividend", "strong", "growth", "rebound", "boost",
    "dovish", "approval", "bullish", "raises target", "raises outlook", "win",
    "wins", "beat estimates",
)


def headline_tone(title: str) -> str:
    """'good' | 'bad' | 'neutral' for equities. A highlighter, not a signal."""
    t = (title or "").lower()
    for w in _BAD_WORDS:
        if w in t:
            return "bad"
    for w in _GOOD_WORDS:
        if w in t:
            return "good"
    return "neutral"


# ── ET clock helpers ──────────────────────────────────────────────────────
# Every time shown MUST carry its date when it is not today. A bare "14:00"
# once put an FOMC release on the wrong day; a UTC HH:MM showed headline times
# three hours off. These helpers make both mistakes impossible.
from zoneinfo import ZoneInfo  # noqa: E402

ET = ZoneInfo("America/New_York")


def _et_now() -> datetime:
    return datetime.now(ET)


def headline_when(published: str, now: datetime | None = None) -> str:
    """ET 'HH:MM' for a headline, or 'MM-DD HH:MM' when it is not from today."""
    if not published:
        return "  :  "
    try:
        dt = datetime.fromisoformat(str(published))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(ET)
    except Exception:
        return "  :  "
    now = now or _et_now()
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def event_when(date_iso: str, time_str: str, now: datetime | None = None) -> str:
    """'TODAY 14:00' / 'TUE 11-03 08:30' — the DATE is never dropped.

    An economic-calendar line without a date is how a release reads as today
    when it is not. The weekday+date is shown for any day other than today.
    """
    now = now or _et_now()
    day = None
    try:
        if date_iso:
            day = datetime.fromisoformat(str(date_iso)).date()
    except Exception:
        day = None
    label = ""
    if day is not None:
        label = "TODAY" if day == now.date() else day.strftime("%a %m-%d").upper()
    return f"{label} {time_str}".strip()


def gather(symbol: str) -> dict:
    """Collect macro, flow, rotation, calendar and headlines. Best-effort."""
    from src.runner.brief import (
        flow_ranking,
        gather_market,
        rotation_read,
    )

    out: dict = {}
    out["fetched_at"] = datetime.now(ET)
    try:
        market = gather_market(symbol)
    except Exception:
        market = {}
    out["market"] = market
    out["macro"] = {
        k: v for k, v in market.items()
        if k in ("ES", "NQ", "VIX", "TNX", "2Y", "30Y") and isinstance(v, dict)
    }
    try:
        out["flow"] = flow_ranking(market)
    except Exception:
        out["flow"] = {}
    try:
        out["rotation"] = rotation_read(market)
    except Exception:
        out["rotation"] = {}

    # Real price levels — without these the model invents numbers.
    levels: dict[str, float] = {}
    try:
        prior = market.get("prior") or {}
        if prior.get("c"):
            levels["prior_close"] = float(prior["c"])
        if prior.get("h"):
            levels["prior_high"] = float(prior["h"])
        if prior.get("l"):
            levels["prior_low"] = float(prior["l"])
        pm = market.get("premarket") or {}
        if pm.get("last"):
            levels["last"] = float(pm["last"])
        vp = market.get("prior_vp") or {}
        if vp.get("poc"):
            levels["prior_POC"] = float(vp["poc"])
    except Exception:
        pass
    out["levels"] = levels

    # Live gamma state from the shared file `watch` publishes. Without this the
    # READ section cannot mention the gamma regime or a GEX level, which is the
    # whole point of the panel for an options trader.
    out["gex"] = gather_gex(symbol)
    return out


def gather_gex(symbol: str) -> dict:
    """Read the live GEX state `watch` writes, with the key levels derived.

    Best-effort; {} if the file is missing. The derived levels (magnet, wall,
    pit, boundary) are what the READ section should name — not the generic
    prior-close/POC. `stale` and `written_at` are kept so the panel can say how
    old the gamma data is.
    """
    import json
    from pathlib import Path

    try:
        path = Path("data") / f"gex_live_{symbol.upper()}.json"
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or data.get("available") is False:
            return {}
    except Exception:
        return {}

    try:
        spot = data.get("price")
        ladder = [b for b in (data.get("ladder") or [])
                  if isinstance(b.get("strike"), (int, float))
                  and isinstance(b.get("total"), (int, float))]
        if isinstance(spot, (int, float)) and ladder:
            from src.engine.gex_structure import _boundary, _levels

            roles = _levels(ladder, spot)
            if roles:
                data["_levels"] = {
                    "magnet": (roles["magnet"] or {}).get("strike"),
                    "slope": (roles["slope"] or {}).get("strike"),
                    "wall": (roles["wall"] or {}).get("strike"),
                    "pit": (roles["pit"] or {}).get("strike"),
                }
                b = _boundary(roles["rows"], spot)
                if b:
                    data["_boundary"] = {"price": b[0], "side": b[1],
                                         "distance": round(b[2], 2)}
    except Exception:
        pass
    return data


def gather_levels(symbol: str) -> dict:
    """S/R levels + session candles for the context window (worker thread).

    Webull 5m bars (PRE,RTH,ATH), the candle source of record. Gamma context
    comes from watch's live file and is labelled with its snapshot clock; a
    stale pre-open map is shown as stale, never as current levels. Advisory.
    """
    import json as _json
    from pathlib import Path

    import pandas as pd

    from scripts.sr_levels import fetch_bars, fetch_expected_move
    from src.engine.sr_levels import build_levels

    try:
        bars = fetch_bars(symbol, 10)
    except SystemExit as exc:
        # Worker threads must surface a normal exception, not SystemExit.
        raise ValueError(str(exc)) from None
    gex = None
    path = Path("data") / f"gex_live_{symbol.upper()}.json"
    if path.exists():
        try:
            gex = _json.loads(path.read_text())
        except ValueError:
            gex = None
    now = pd.Timestamp.now(tz="America/New_York").tz_localize(None)
    em = fetch_expected_move(symbol, float(bars.close.iloc[-1]))
    result = build_levels(bars, as_of=now, gex=gex, expected_move=em)
    result["symbol"] = symbol.upper()
    minutes = bars.index.hour * 100 + bars.index.minute
    rth = bars.loc[(minutes >= 930) & (minutes < 1600)]
    day = now.normalize()
    session = rth.loc[rth.index.normalize() == day]
    if session.empty and not rth.empty:
        session = rth.loc[rth.index.normalize() == rth.index[-1].normalize()]
        result["chart_session"] = session.index[0].date().isoformat()
    else:
        result["chart_session"] = day.date().isoformat()
    result["chart_bars"] = [[ts.strftime("%H:%M"), float(o), float(h), float(lo), float(c)]
                            for ts, o, h, lo, c in zip(session.index, session.open,
                                                       session.high, session.low, session.close)]
    return result


def _merge_mcp_calendar(ff_events: list[dict], days: int) -> list[dict]:
    """Fill released numbers from the stored GEXfocus MCP calendar.

    The MCP source is a **Spanish** calendar (names and keys) and its times are
    in UTC, so its rows are NOT added as events — doing that filled the window
    with Spanish names and off-by-5h times. Forex Factory stays the schedule
    (English names, USD only, exact ET times); the MCP only backfills
    actual/forecast/previous on a Forex Factory event with the same
    (date, name). Never raises: a missing store returns the FF list untouched.
    """
    try:
        from datetime import timedelta

        from src.config import settings
        from src.data.gexfocus_macro import load_events

        start = datetime.now(ET).date().isoformat()
        end = (datetime.now(ET).date() + timedelta(days=days)).isoformat()
        mcp = load_events(settings.gexfocus_mcp_calendar_db, start=start, end=end)
    except Exception:
        return ff_events
    if not mcp:
        return ff_events

    def key(e):
        return (e.get("date"), str(e.get("name", "")).strip().casefold())

    out = [dict(e) for e in ff_events]
    index = {key(e): e for e in out}
    for m in mcp:
        e = index.get(key(m))
        if e is None:
            continue                       # English-only: skip unmatched MCP rows
        for f in ("actual", "forecast", "previous"):
            if m.get(f) and not e.get(f):
                e[f] = m[f]
    return out


def gather_calendar() -> list[dict]:
    try:
        from src.data.calendar import fetch_events_exact

        evs = fetch_events_exact(days=1, currencies=("USD",), min_impact="medium")
    except Exception:
        evs = []
    evs = _merge_mcp_calendar(evs or [], days=1)
    return [e for e in evs if str(e.get("impact", "")).strip().lower() in ("medium", "high")]


def gather_calendar_week() -> list[dict]:
    """A week of USD releases, each with a mechanism note (web window).

    Forex Factory (key-free) supplies the schedule and forecasts; the stored
    GEXfocus MCP calendar overlays released actuals and beyond-the-week days
    when it has been fetched. Annotated with src/data/calendar_notes — a
    transmission channel, not a direction. Slow cadence; never blocks a request.
    """
    from src.data.calendar import fetch_events_exact
    from src.data.calendar_notes import note_for

    try:
        evs = fetch_events_exact(days=6, currencies=("USD",), min_impact="medium")
    except Exception:
        evs = []
    evs = _merge_mcp_calendar(evs or [], days=21)
    evs = [e for e in evs if str(e.get("impact", "")).strip().lower() in ("medium", "high")]
    for e in evs:
        e["note"] = note_for(e.get("name", ""))
    return evs


def gather_headlines(limit: int = 8, symbol: str | None = None,
                     include_all: bool = False) -> list[dict]:
    try:
        from src.data.news import fetch_headlines

        return fetch_headlines(limit=limit, symbol=symbol, include_all=include_all)
    except Exception:
        return []


def gather_news_context(symbol: str | None = None) -> dict:
    """Concurrent RSS fetch with explicit coverage; no LLM scraping involved.

    include_all bypasses the keyword gate so the model judge sees semantic
    candidates (an NSA outage scored 0 under keywords). The controller ranks
    by judged impact and caps the display; the full list feeds the pool.
    """
    from src.data.news import fetch_headlines

    status = {}
    rows = fetch_headlines(limit=60, timeout=6, status=status, symbol=symbol,
                           include_all=True)
    return {"headlines": rows, "headline_pool": rows, "news_status": status}


def gather_prices(symbol: str, interval: str = "5m", pair: bool = True) -> dict:
    """Today's RTH bars (Webull) for move detection and the chart — worker thread.

    ``interval`` is ``"1m"`` or ``"5m"``. ``pair`` also fetches the other index
    ETF (QQQ<->SPY) so a single-name catalyst shows up against both; the chart
    passes ``pair=False`` (it only needs the window symbol). Lighter than
    gather_levels: one day of bars, no options chain. Raises when no symbol
    returns bars so the caller records a source error and retains prior data.
    """
    import pandas as pd

    from src.data.webull import get_webull

    symbol = symbol.upper()
    symbols = [symbol]
    if pair:
        other = {"QQQ": "SPY", "SPY": "QQQ"}.get(symbol)
        if other:
            symbols.append(other)
    today = pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")
    day = pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize()
    bars: dict[str, list] = {}
    errors: dict[str, str] = {}
    for sym in symbols:
        try:
            # Count-based recent bars, then filter to today's RTH. The paginated
            # range call is rate-limit sensitive and can return an empty frame
            # (see IDEAS item 21), while this call stays reliable.
            df = get_webull().get_bars(sym, interval, 1200, "PRE,RTH,ATH")
        except Exception as exc:
            errors[sym] = str(exc)
            continue
        if df.empty:
            errors[sym] = "no bars returned"
            continue
        df = df[df.index.normalize() == day]
        minutes = df.index.hour * 100 + df.index.minute
        rth = df.loc[(minutes >= 930) & (minutes < 1600)]
        if rth.empty:
            errors[sym] = "no RTH bars yet today"
            continue
        bars[sym] = [[ts.isoformat(), float(o), float(h), float(lo), float(c)]
                     for ts, o, h, lo, c in zip(rth.index, rth.open, rth.high,
                                                rth.low, rth.close)]
    if not bars:
        raise ValueError("no Webull bars today: "
                         + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    return {"bars": bars, "session": today, "partial_errors": errors}


_STEP_MIN = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}


def _last_rth_session(bars: list) -> list:
    """Keep only 09:30-16:00 bars of the NEWEST session present.

    Archive frames run 04:00-20:00 and carry a stale vendor print overnight, so
    bucketing everything produced an off-hours "session" of flat carryover bars
    labelled with today's date. The chart wants the last real RTH session.
    """
    def minute_of(bar) -> str | None:
        try:
            return str(bar[0])[11:16]        # "YYYY-MM-DD[ T]HH:MM:SS"
        except (IndexError, TypeError):
            return None

    kept = [b for b in bars if (m := minute_of(b)) and "09:30" <= m < "16:00"]
    if not kept:
        return []
    last_day = max(str(b[0])[:10] for b in kept)
    return [b for b in kept if str(b[0])[:10] == last_day]


def gather_chart_bars(symbol: str, interval: str = "5m") -> dict:
    """Most recent RTH session's bars for the chart (survives after-hours).

    The chart should not go blank after the close or past midnight, so this
    uses the last session present when today's RTH has not started. Move
    detection keeps its own strictly-today ``gather_prices``.
    """
    from src.data.bars import yahoo_symbol

    symbol = symbol.upper()
    alias = yahoo_symbol(symbol)
    if alias:
        # Webull has no index bars. Prefer candles built from the GEXfocus
        # price samples the watch archives (same source as the ladder), then
        # fall back to Yahoo's caret ticker when the archive has no RTH bars.
        from src.data.gex_candles import candles_from_archive

        built = candles_from_archive(symbol, interval)
        rows = _last_rth_session((built or {}).get("bars", {}).get(symbol) or [])
        if rows:
            return {"bars": {symbol: rows}, "session": str(rows[-1][0])[:10],
                    "partial_errors": (built or {}).get("partial_errors") or {}}
        import yfinance as yf

        from src.data.history import _standardize_df

        df = _standardize_df(yf.download(alias, period="5d", interval="1m",
                                         auto_adjust=True, progress=False))
        # Yahoo is always fetched at 1m; the chart asked for `interval`.
        step = _STEP_MIN.get(interval, 5)
        if step > 1 and not df.empty:
            df = df.resample(f"{step}min").agg(
                {"open": "first", "high": "max", "low": "min",
                 "close": "last"}).dropna()
    else:
        from src.data.webull import get_webull

        df = get_webull().get_bars(symbol, interval, 1200, "PRE,RTH,ATH")
    if df.empty:
        raise ValueError("no bars returned")
    minutes = df.index.hour * 100 + df.index.minute
    rth = df.loc[(minutes >= 930) & (minutes < 1600)]
    if rth.empty:
        raise ValueError("no RTH bars available")
    last_day = rth.index.normalize().max()
    session = rth[rth.index.normalize() == last_day]
    return {
        "bars": {symbol: [[ts.isoformat(), float(o), float(h), float(lo), float(c)]
                          for ts, o, h, lo, c in zip(session.index, session.open,
                                                     session.high, session.low,
                                                     session.close)]},
        "session": last_day.date().isoformat(),
        "partial_errors": {},
    }


def _wrap(text: str, width: int) -> list[str]:
    return textwrap.wrap(text, width=max(20, width)) or [""]


def _market_state() -> str:
    """Human label for whether US equities are currently trading."""
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return "market CLOSED (weekend)"
    hm = now.hour * 60 + now.minute
    if 570 <= hm < 960:          # 09:30 - 16:00
        return "market OPEN"
    if 240 <= hm < 570:          # 04:00 - 09:30
        return "pre-market"
    if 960 <= hm < 1200:         # 16:00 - 20:00
        return "after-hours"
    return "market CLOSED"


def render(context: dict, ai_text: str | None, width: int, panel: bool,
           *, next_in: int = 0, ai_ok: bool | None = None) -> str:
    """Build the full panel frame."""
    now = datetime.now(ET).strftime("%H:%M:%S")
    out: list[str] = []

    def rule(label: str = "") -> str:
        if not label:
            return f"{CYAN}{'─' * width}{RESET}"
        pad = max(0, width - len(label) - 4)
        return f"{CYAN}{label}{RESET}{GREY} {'─' * pad}{RESET}"

    status = f"next refresh in {next_in}s"
    if ai_ok is True:
        status += f"  {GREEN}AI ok{RESET}{GREY}"
    elif ai_ok is False:
        status += f"  {YELLOW}AI unavailable{RESET}{GREY}"

    # Data age + market session state, so stale numbers are never mistaken
    # for live ones.
    fetched = context.get("fetched_at")
    if fetched is not None:
        now_et = datetime.now(ET)
        if getattr(fetched, "tzinfo", None) is None:
            fetched = fetched.replace(tzinfo=ET)      # legacy naive value = ET
        age = (now_et - fetched).total_seconds()
        age_txt = f"{age:.0f}s" if age < 90 else f"{age / 60:.0f}m"
        status += f"  data {age_txt} old"
    market_state = _market_state()
    if market_state:
        status += f"  {market_state}"

    header = (f"{BOLD}{WHITE} LIVE CONTEXT{RESET}"
              f"{GREY}   {now}   {status}{RESET}")
    out.append(header)

    # ── MACRO ──
    macro = context.get("macro") or {}
    if macro:
        out.append(rule("MACRO"))
        bits = []
        for key, label in (("ES", "ES"), ("NQ", "NQ"), ("VIX", "VIX"),
                           ("TNX", "10Y"), ("2Y", "2Y"), ("30Y", "30Y")):
            if key in macro:
                chg = macro[key].get("chg_pct", 0)
                color = GREEN if chg >= 0 else RED
                bits.append(f"{GREY}{label}{RESET} {color}{chg:+.2f}%{RESET}")
        out.append("  " + "   ".join(bits))

    # ── GEX (gamma state + the levels that actually matter) ──
    gex = context.get("gex") or {}
    if gex:
        out.append(rule("GEX"))
        price = gex.get("price")
        shape = gex.get("shape_regime")
        flip = gex.get("flip")
        net = gex.get("net_gex")
        ndf = gex.get("ndf")
        stale = gex.get("stale")
        g = []
        if price is not None:
            g.append(f"{GREY}price{RESET} {WHITE}{price:.2f}{RESET}")
        if shape:
            col = GREEN if shape == "positive" else (RED if shape == "negative" else GREY)
            g.append(f"{GREY}shape{RESET} {col}{shape}{RESET}")
        if net is not None:
            g.append(f"{GREY}net{RESET} {WHITE}{net:+.2f}bn{RESET}")
        if flip is not None:
            g.append(f"{GREY}flip{RESET} {WHITE}{flip:.2f}{RESET}")
        if ndf is not None:
            col = GREEN if ndf > 0 else RED
            g.append(f"{GREY}ndf{RESET} {col}{ndf/1e6:+.0f}M{RESET}")
        if stale:
            g.append(f"{YELLOW}STALE{RESET}")
        if g:
            out.append("  " + "  ".join(g))
        lv = gex.get("_levels") or {}
        if lv:
            bits = []
            if lv.get("magnet"):
                bits.append(f"{GREEN}magnet {lv['magnet']:.0f}{RESET}")
            if lv.get("wall"):
                bits.append(f"{GREEN}wall {lv['wall']:.0f}{RESET}")
            if lv.get("slope"):
                bits.append(f"{RED}slope {lv['slope']:.0f}{RESET}")
            if lv.get("pit"):
                bits.append(f"{RED}pit {lv['pit']:.0f}{RESET}")
            if bits:
                out.append("  " + "  ".join(bits))
        b = gex.get("_boundary") or {}
        if b.get("price") is not None:
            out.append(f"  {GREY}boundary {b['price']:.2f} "
                       f"(price {b['side']}, {b['distance']} away){RESET}")

    # ── FLOW ──
    flow = context.get("flow") or {}
    if flow:
        out.append(rule("FLOW"))
        ins = "  ".join(f"{n} {v:+.2f}%" for n, v in flow.get("in", []))
        outs = "  ".join(f"{n} {v:+.2f}%" for n, v in flow.get("out", []))
        # Always emit both rows (blank when empty) so the panel height does
        # not change between refreshes — a changing line count makes the
        # in-place redraw look like new frames being appended.
        out.append(f"  {GREEN}IN {RESET} {WHITE}{ins}{RESET}"
                   if ins else "")
        out.append(f"  {RED}OUT{RESET} {WHITE}{outs}{RESET}"
                   if outs else "")

    # ── ROTATION ──
    rot = context.get("rotation") or {}
    if rot.get("note"):
        out.append(rule("ROTATION"))
        for line in _wrap(rot["note"], width - 4):
            out.append(f"  {WHITE}{line}{RESET}")
        if rot.get("context"):
            out.append(f"  {GREY}{rot['context']}{RESET}")

    # ── CALENDAR ──
    events = context.get("events") or []
    if events:
        out.append(rule("CALENDAR"))
        for e in events[:6]:
            # The date is NEVER dropped: an undated release reads as today and
            # that is exactly how FOMC landed on the wrong day once.
            when = event_when(e.get("date") or "", e.get("time") or "")
            imp = (e.get("impact") or "").upper()
            tag = f"{YELLOW}[{imp}]{RESET} " if imp else ""
            out.append(f"  {GREY}{when:>15}{RESET}  {tag}{WHITE}{e.get('name','')}{RESET}")

    # ── MOVES ↔ NEWS (timing coincidence, never causation) ──
    moves = context.get("move_news") or []
    if moves or context.get("prices"):
        out.append(rule("MOVES ↔ NEWS · timing coincidence, not causation"))
        if not moves:
            out.append(f"  {GREY}no sharp move today (≥0.5× 5m ATR over 15 min, RTH){RESET}")
        for m in moves[:4]:
            col = RED if m.get("direction") == "down" else GREEN
            start = headline_when(m.get("start", ""))
            end = headline_when(m.get("end", ""))
            out.append(f"  {col}{m.get('symbol','')} {start}→{end} ET "
                       f"{m.get('points',0):+.2f} pts "
                       f"({m.get('atr_multiple',0):.1f}×ATR) "
                       f"low {m.get('low',0):.2f} high {m.get('high',0):.2f}{RESET}")
            near = m.get("headlines") or []
            if not near:
                out.append(f"    {GREY}no headline in ±15 min — may be flow, not news{RESET}")
            for h in near:
                when = headline_when(h.get("published", ""))
                off = h.get("offset_min", 0)
                chunks = _wrap(h.get("title", ""), width - 34)
                out.append(f"    {GREY}{when} ({off:+.0f}m vs start) "
                           f"{(h.get('source') or '')[:12]}{RESET} {WHITE}{chunks[0]}{RESET}")
                for extra in chunks[1:]:
                    out.append(f"      {WHITE}{extra}{RESET}")

    # ── HEADLINES ──
    headlines = context.get("headlines") or []
    if headlines:
        out.append(rule(f"HEADLINES · {GREEN}▲ good{RESET}{GREY} / {RED}▼ bad"
                        f"{RESET}{GREY} for price"))
        for h in headlines[:7]:
            src = (h.get("source") or "")[:10]
            title = h.get("title") or ""
            # ET time, with the date kept when the headline is not from today.
            when = headline_when(str(h.get("published") or ""))
            mark = {"good": f"{GREEN}▲", "bad": f"{RED}▼",
                    "neutral": f"{GREY}·"}.get(headline_tone(title), f"{GREY}·")
            tags = ",".join(h.get("symbols") or [])
            tag_txt = f" {GREY}[{tags}]{RESET}" if tags else ""
            impact = (h.get("impact") or "").upper()
            if impact:
                icol = YELLOW if impact == "HIGH" else GREY
                affects = "/".join(h.get("affects") or [])
                tag_txt += f" {icol}{impact}→{affects}{RESET}"
            chunks = _wrap(title, width - 28)
            if chunks:
                out.append(f"  {GREY}{when:>11}{RESET} {mark}{RESET} "
                           f"{GREY}{src:<10}{RESET} {WHITE}{chunks[0]}{RESET}{tag_txt}")
                for extra in chunks[1:]:
                    out.append(f"  {' ' * 23} {WHITE}{extra}{RESET}")
            if h.get("why"):
                for line in _wrap("↳ " + h["why"], width - 26):
                    out.append(f"  {' ' * 23} {GREY}{line}{RESET}")

    # ── AI SUMMARY ──
    # Reserve a FIXED block whether or not a blurb arrived. A changing line
    # count makes the in-place redraw look like frames being appended, and a
    # failed AI call would otherwise collapse the panel mid-session.
    read_lines: list[str] = []
    if ai_text:
        read_lines = [f"  {WHITE}{line}{RESET}"
                      for line in _wrap(ai_text, width - 4)]
    read_lines = read_lines[:READ_LINES]
    while len(read_lines) < READ_LINES:
        read_lines.append("")
    out.append(rule("READ"))
    out.extend(read_lines or [f"  {GREY}(no AI summary yet){RESET}"])

    # No trailing newline: a frame that ends with a newline advances one row
    # past the last line, so a terminal whose height equals the frame height
    # scrolls by a line every refresh — which looks like frames appending
    # instead of redrawing in place.
    #
    # Joined with CR+LF (not a bare LF): "\n" only moves down a row unless the
    # terminal has LNM enabled, so each successive line would inherit the
    # previous line's column and the panel would drift diagonally.
    return CLEAR + "\r\n".join(out)


def _spawn_window(symbol: str, interval: int, panel: bool, ai: bool) -> bool:
    """Try to open a new terminal running this script. Returns True on success."""
    import subprocess

    cmd = [sys.executable, "scripts/live_context.py",
           "--symbol", symbol, "--interval", str(interval)]
    if panel:
        cmd.append("--panel")
    if ai:
        cmd.append("--ai")
    cmd_str = " ".join(f"'{c}'" if " " in c else c for c in cmd)
    shell_line = f"{cmd_str}; echo 'Press Enter to close…'; read"
    for term in [
        ["gnome-terminal", "--", "bash", "-c", shell_line],
        ["xterm", "-e", "bash", "-c", shell_line],
        ["alacritty", "-e", "bash", "-c", shell_line],
        ["kitty", "bash", "-c", shell_line],
        ["konsole", "-e", "bash", "-c", shell_line],
    ]:
        try:
            subprocess.Popen(term, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True, cwd=os.getcwd())
            print(f"Spawned: {' '.join(term[:2])}")
            return True
        except FileNotFoundError:
            continue
    return False


async def run(symbol: str, interval: int, panel: bool, ai: bool) -> None:
    load_dotenv()

    # Silence structlog so the panel output stays clean.
    import logging as _logging

    import structlog as _structlog

    _structlog.configure(
        wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    try:
        width = os.get_terminal_size().columns
    except OSError:
        width = 84
    width = max(70, min(width, 110))

    sys.stdout.write(HIDE)
    sys.stdout.flush()

    ai_text: str | None = None
    cycle = 0
    next_refresh = 0.0
    prices: dict | None = None
    prices_at = 0.0
    headline_pool: dict = {}
    judgments: dict = {}
    try:
        while True:
            t0 = time.time()
            context = gather(symbol)
            context["events"] = gather_calendar()
            # Wide fetch, keyword gate bypassed: the model judges semantic
            # impact; render shows the top few, the AI prompt the top 12.
            rows = gather_headlines(limit=60, symbol=symbol, include_all=True)
            from src.data.news_judge import judge_headlines, title_key

            unjudged = [h for h in rows if title_key(h.get("title", "")) not in judgments]
            if unjudged:
                try:
                    judgments.update(await judge_headlines(unjudged[:30]))
                except Exception:
                    pass
            weights = {"high": 3, "medium": 2, "low": 1, "none": 0}
            for h in rows:
                j = judgments.get(title_key(h.get("title", "")))
                if j:
                    h.update(j)
            rows.sort(key=lambda h: (weights.get(h.get("impact"), 1),
                                     h.get("rank_score", 0)), reverse=True)
            context["headlines"] = [h for h in rows if h.get("impact") != "none"][:12]

            # Move detection needs today's bars, refreshed at most once a
            # minute regardless of the panel cadence (Webull rate budget).
            if time.time() - prices_at >= 60:
                try:
                    prices = gather_prices(symbol)
                    prices_at = time.time()
                except Exception:
                    pass
            if prices:
                from src.data.price_news import merge_headline_pool, move_news

                headline_pool = merge_headline_pool(headline_pool, rows)
                context["prices"] = prices
                try:
                    context["move_news"] = move_news(prices, list(headline_pool.values()))
                except Exception:
                    context["move_news"] = []

            # Refresh the AI read every cycle. A flash-lite call costs
            # ~$0.0001 and ~1-2s; at the default 60s cadence the read stays
            # current instead of lagging three cycles (was: every 3rd).
            if ai:
                try:
                    from src.data.openrouter import summarize

                    ai_text = await summarize(context)
                except Exception:
                    ai_text = None

            elapsed = time.time() - t0
            _ = elapsed  # kept for future timing display
            next_refresh = interval

            frame = render(context, ai_text, width, panel,
                           next_in=int(next_refresh),
                           ai_ok=bool(ai_text) if ai else None)
            # Truncate to the visible rows so the panel never scrolls the
            # terminal. Without this, a frame taller than the window pushes
            # the top off-screen and each refresh looks like a new append.
            # Split off the clear prefix first: "\033[2J\033[H" contains no
            # newline, so a naive split counts it as part of line one.
            try:
                rows = os.get_terminal_size().lines
            except OSError:
                rows = 0
            if rows and rows > 2:
                body = frame[len(CLEAR):]
                body = "\r\n".join(body.split("\r\n")[:rows - 1])
                frame = CLEAR + body

            sys.stdout.write(frame)
            sys.stdout.flush()
            cycle += 1
            await asyncio.sleep(interval)
    finally:
        sys.stdout.write(SHOW + "\n")
        sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--interval", type=int, default=20,
                         help="Refresh seconds (default 20; AI re-reads each "
                             "refresh; floor 20)")
    parser.add_argument("--panel", action="store_true",
                        help="Boxed sections (default is the same layout; kept "
                             "for symmetry with the other tools)")
    parser.add_argument("--ai", action="store_true",
                        help="Add an OpenRouter summary (needs OPENROUTER_API_KEY)")
    parser.add_argument("--window", action="store_true",
                        help="Spawn a dedicated terminal window")
    args = parser.parse_args()

    if args.window:
        if not _spawn_window(args.symbol, args.interval, args.panel, args.ai):
            print("Could not spawn a window. Run without --window.")
        return

    try:
        asyncio.run(run(args.symbol, max(20, args.interval), args.panel, args.ai))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
