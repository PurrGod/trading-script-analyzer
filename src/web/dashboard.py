"""FastAPI data server for the native web context window.

Serves the page (vendored lightweight-charts, no CDN) and two JSON endpoints:

    /api/state   live context: gex file + ContextRefresh data + READ history
    /api/bars    today's RTH 5m candles as UNIX seconds (lightweight-charts)

All vendor access stays in the existing Python data layer (ContextRefresh
jobs, watch's gex_live file). Requests never block on a vendor call: they
serve the controller's last harvested values and report staleness.

Run under the venv:
    CONTEXT_WEB_SYMBOL=QQQ uvicorn src.web.dashboard:app --port 8799

The GTK launcher (scripts/context_web_window.py) runs under the SYSTEM python
and only loads the page; it never imports this module.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[2]
STATIC = Path(__file__).resolve().parent / "static"

# Only what the UI needs. No API keys, raw vendor payloads or multi-Greek maps.
GEX_FIELDS = (
    "price", "flip", "fep", "net_gex", "net_gex_velocity",
    "max_gamma_strike", "call_wall_gamma", "put_wall_gamma", "ndf",
    "regime", "shape_regime",
    "gex_calls", "gex_puts",
    "delta_exposure", "vanna_exposure", "charm_exposure",
    "buy_premium", "sell_premium",
    "net_call_premium", "net_put_premium", "net_premium_0dte",
    "threshold_long", "threshold_short",
    "ladder_stale", "stale", "flow_stale", "status", "provider",
    "ladder_poll_seconds",
    "data_as_of", "flow_as_of", "ladder_as_of", "written_at",
)


def et_naive_to_epoch(ts: str) -> int:
    """ET-naive bar timestamp -> UNIX seconds.

    Webull bars are normalized ET-naive; interpret them in America/New_York
    explicitly (DST-aware), never as UTC or local machine time.
    """
    dt = datetime.fromisoformat(str(ts))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return int(dt.timestamp())


def read_gex(path: Path) -> dict:
    """Read watch's live file, filtered to UI fields. Missing -> unavailable."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {"available": False}
    if not isinstance(data, dict) or data.get("available") is False:
        return {"available": False}
    out = {k: data.get(k) for k in GEX_FIELDS}
    out["available"] = True
    out["ladder"] = [
        {"strike": b["strike"], "total": b["total"],
         # Per-strike call/put split: the vendor already sends it; keep it so
         # the ladder can toggle net vs call/put. Null stays null (not zero).
         "calls": b.get("calls") if isinstance(b.get("calls"), int | float) else None,
         "puts": b.get("puts") if isinstance(b.get("puts"), int | float) else None,
         "gross": b.get("gross") if isinstance(b.get("gross"), int | float) else None}
        for b in (data.get("ladder") or [])
        if isinstance(b, dict)
        and isinstance(b.get("strike"), int | float)
        and isinstance(b.get("total"), int | float)
    ]
    return out


def _build_controller(app: FastAPI):
    """Wire the SAME gatherers/judge/summarize the Tk window uses."""
    from dotenv import load_dotenv

    load_dotenv()
    import asyncio as _asyncio

    from scripts.live_context import (
        gather,
        gather_calendar,
        gather_news_context,
        gather_prices,
    )
    from src.data.context_log import append_state, load_ai_reads
    from src.data.context_refresh import ContextRefresh
    from src.data.news_judge import judge_headlines
    from src.data.openrouter import read_model, summarize

    symbol = app.state.symbol
    cfg = app.state.config
    model = read_model("context")
    app.state.model = model
    controller = ContextRefresh(
        market=lambda: gather(symbol),
        headlines=lambda: gather_news_context(symbol),
        calendar=gather_calendar,
        prices=lambda: gather_prices(symbol),
        judge=lambda items: _asyncio.run(judge_headlines(items, model=model)),
        state_sink=lambda payload: append_state(
            {**payload, "symbol": symbol, "model": model}),
        summarize=(lambda ctx: _asyncio.run(summarize(ctx, model=model)))
        if cfg["use_ai"] else None,
        interval=cfg["interval"], ai_interval=cfg["ai_interval"],
        read_start=cfg.get("read_start"), read_end=cfg.get("read_end"),
        read_weekdays_only=cfg.get("read_weekdays_only", True))
    try:
        restored = load_ai_reads(symbol)
        if restored:
            controller.ai_history = restored
    except Exception:
        pass
    return controller


def _finite(obj):
    """Replace NaN/Inf with None so one bad vendor number cannot 500 /api/state.

    A single non-finite float anywhere in the payload made the WHOLE response
    fail to serialise (HTTP 500), which blanks every panel at once. This is a
    monitoring window: a missing number must degrade to None, never take the
    window down.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    return obj


async def _tick_loop(app: FastAPI) -> None:
    """Harvest workers on the event-loop thread (the Tk timer's replacement)."""
    controller = app.state.controller
    while not controller.closed:
        try:
            controller.tick()
        except Exception:
            pass  # a bad tick must not kill the refresh loop
        await asyncio.sleep(0.5)


def _bars_entry(prev: dict | None, data: dict, symbol: str, now: float) -> dict:
    """New chart-bars entry, refusing to replace good rows with an empty series.

    Outside RTH the vendor archive can be empty (or Yahoo can miss), and an
    empty payload published with a fresh clock made the chart blank AND stopped
    the loop retrying. Keep the rows already on screen and just advance `at`.
    """
    rows = (data.get("bars") or {}).get(symbol.upper()) or []
    prev = prev or {}
    prev_rows = ((prev.get("data") or {}).get("bars") or {}).get(symbol.upper()) or []
    if not rows and prev_rows:
        return {**prev, "at": now, "error": None}
    return {"data": data, "at": now, "error": None}


async def _bars_loop(app: FastAPI) -> None:
    """Keep the chart interval fresh (server-side, never blocks a request)."""
    import asyncio as _asyncio

    from scripts.live_context import gather_chart_bars

    while True:
        interval = app.state.bars_interval
        entry = app.state.bars.get(interval)
        phase = _session_phase()
        ttl = app.state.bars_ttl if phase == "rth" else _BARS_TTL_SECONDS[phase]
        stale = entry is None or (time.monotonic() - entry.get("at", 0)) > ttl
        if stale and not app.state.bars.get(f"{interval}:inflight"):
            app.state.bars[f"{interval}:inflight"] = True
            try:
                data = await _asyncio.to_thread(
                    gather_chart_bars, app.state.symbol, interval)
                app.state.bars[interval] = _bars_entry(
                    entry, data, app.state.symbol, time.monotonic())
            except Exception as exc:
                prev = app.state.bars.get(interval) or {}
                prev.update({"error": str(exc)})
                app.state.bars[interval] = prev
            finally:
                app.state.bars.pop(f"{interval}:inflight", None)
        await asyncio.sleep(3)


async def _index_feed_loop(app: FastAPI) -> None:
    """Feed an index chart (SPX) from iTick's real-time socket when configured.

    Writes both intervals every 2s so `/api/bars` stays fresh (and `_bars_loop`
    sees them as non-stale, skipping the Yahoo fallback).
    """

    from src.config import settings
    from src.data.itick import ItickIndexFeed, is_index

    if not settings.itick_api_key or not is_index(app.state.symbol):
        return
    feed = ItickIndexFeed(app.state.symbol, settings.itick_api_key,
                          base=settings.itick_base_url or "api-free.itick.org")
    app.state.index_feed = feed
    await feed.start()
    try:
        while True:
            for iv in ("1m", "5m"):
                data = feed.chart_bars(iv, app.state.symbol)
                rows = (data.get("bars") or {}).get(app.state.symbol) or []
                if not rows:
                    # Socket silent (closed / before the first tick). Do NOT
                    # publish an empty series with a fresh clock: that made
                    # _bars_loop treat the chart as up to date and skip the
                    # archive/Yahoo fallback, leaving a blank chart.
                    continue
                app.state.bars[iv] = {"data": data, "at": time.monotonic(),
                                      "error": None}
            await asyncio.sleep(2)
    finally:
        await feed.stop()


def fetch_greeks_maps(symbol: str) -> dict:
    """`/trading/greeks/last/{symbol}` -> {"maps": {...}, "error": None|str}.

    Shared by the background loop (the window's own symbol) and `/api/greeks`
    (a sections iframe asking for another symbol).
    """
    from src.config import settings

    if not settings.gexfocus_api_key:
        return {"maps": {}, "error": "no GEXfocus API key configured"}
    import httpx

    base = settings.gexfocus_base_url.rstrip("/")
    url = f"{base}/trading/greeks/last/{symbol.lower()}"
    try:
        payload = httpx.get(url, headers={"x-api-key": settings.gexfocus_api_key},
                            timeout=20).json()
        return {"maps": _shape_greeks(payload), "error": None}
    except Exception as exc:  # noqa: BLE001
        return {"maps": {}, "error": str(exc)[:120]}


def _shape_greeks(payload: dict) -> dict:
    """`/greeks/last/{t}` payload -> {greek: {spot, net, max_strike, bars:[(s,t)]}}."""
    out: dict = {}
    for greek in ("gex", "delta", "vanna", "charm"):
        item = payload.get(greek) or {}
        bars = []
        for row in item.get("bars") or []:
            s, t = row.get("strike"), row.get("total")
            if isinstance(s, int | float) and isinstance(t, int | float):
                bars.append([s, t])
        if bars:
            out[greek] = {"spot": item.get("spot"), "net": item.get("net_exposure"),
                          "max_strike": item.get("max_strike"), "bars": bars,
                          "ts": item.get("ts_iso") or item.get("ts")}
    return out


async def _scanner_loop(app: FastAPI) -> None:
    """Mirror the level scanner (`scanner`, :8765) into app.state every 5s.

    Optional: when the scanner is not running the panel says so and nothing else
    is affected. SCANNER_URL overrides the address.
    """
    from src.web.scanner_feed import DEFAULT_URL, fetch_scanner_state

    url = os.environ.get("SCANNER_URL", DEFAULT_URL)
    while True:
        app.state.scanner = await fetch_scanner_state(url, symbol=app.state.symbol)
        await asyncio.sleep(5)


async def _greeks_loop(app: FastAPI) -> None:
    """Poll `/greeks/last/{ticker}` every 30s for the ladder's greek switcher.

    gex_live only carries the GEX ladder, so DEX/VANNA/CHARM per-strike bars are
    fetched here (the window reads them; the publisher does not need to change).
    """
    import asyncio as _asyncio

    from src.config import settings

    if not settings.gexfocus_api_key:
        return
    while True:
        try:
            got = await _asyncio.to_thread(fetch_greeks_maps, app.state.symbol)
            app.state.greeks = {"maps": got["maps"], "at": time.monotonic(),
                                "error": got["error"]}
        except Exception as exc:  # noqa: BLE001
            prev = app.state.greeks or {}
            app.state.greeks = {**prev, "error": str(exc)[:120]}
        await asyncio.sleep(_GREEKS_SECONDS[_session_phase()])


async def _calendar_loop(app: FastAPI) -> None:
    """Refresh the weekly calendar (with per-event mechanism notes) slowly."""
    import asyncio as _asyncio

    from scripts.live_context import gather_calendar_week

    while True:
        try:
            events = await _asyncio.to_thread(gather_calendar_week)
            app.state.calendar_week = {"events": events, "at": time.monotonic(),
                                       "error": None}
        except Exception as exc:
            prev = app.state.calendar_week or {}
            prev["error"] = str(exc)
            app.state.calendar_week = prev
        await asyncio.sleep(_CALENDAR_SECONDS[_session_phase()])


async def _watchlist_loop(app: FastAPI) -> None:
    """Refresh the watchlist quotes + company headlines (Webull + RSS)."""
    import asyncio as _asyncio

    from src.config import settings
    from src.data.watchlist import build_watchlist

    while True:
        symbols = app.state.watchlist_symbols or list(settings.watchlist)
        try:
            rows = await _asyncio.to_thread(build_watchlist, symbols)
            app.state.watchlist = {"rows": rows, "at": time.monotonic(),
                                   "error": None}
        except Exception as exc:
            prev = app.state.watchlist or {}
            prev["error"] = str(exc)
            app.state.watchlist = prev
        base = max(30, app.state.watchlist_ttl)
        cap = _WATCHLIST_SECONDS[_session_phase()]
        await asyncio.sleep(base if cap is None else max(base, cap))


async def _ladder_history_loop(app: FastAPI) -> None:
    """Build the session ladder history (local archive read) on a slow loop."""
    import asyncio as _asyncio

    from src.data.ladder_history import build_ladder_history

    while True:
        try:
            if not getattr(app.state, "ladder_history_injected", False):
                app.state.ladder_history = await _asyncio.to_thread(
                    build_ladder_history, app.state.symbol)
        except Exception as exc:
            app.state.ladder_history = {"date": None, "frames": [], "error": str(exc)}
        # This series feeds the FLOW panel and the ladder scrubber, so a 10 min
        # rebuild left their right edge ~10 min behind during the session. It is
        # a local archive read (no vendor call): 60 s in RTH, slower after hours.
        await asyncio.sleep(_HISTORY_SECONDS[_session_phase()])


_STRUCTURE_RTH_SECONDS = 60.0
_STRUCTURE_PREMARKET_SECONDS = 1800.0   # the plan refreshes every 30 min premarket
_STRUCTURE_OFFHOURS_SECONDS = 1800.0


# ---------------------------------------------------------------------------
# Session phases
#
# The windows are meant to stay open overnight, so every polling cadence is
# phase-aware. The old 24/7 fast cadences cost ~1.9k /greeks/last calls and
# ~1.9k bar fetches PER WINDOW PER NIGHT for values that only move in session.
#   premarket 04:00-09:30 ET : alive but slow (charts seed, plan every 30 min)
#   rth       09:30-16:00 ET : the established fast cadence
#   closed    otherwise      : minimal, and must never blank a chart
# ---------------------------------------------------------------------------
PREMARKET_START = (4, 0)
RTH_START = (9, 30)
RTH_END = (16, 0)

_GREEKS_SECONDS = {"rth": 30.0, "premarket": 180.0, "closed": 600.0}
_BARS_TTL_SECONDS = {"rth": 60.0, "premarket": 120.0, "closed": 600.0}
_WATCHLIST_SECONDS = {"rth": None, "premarket": 180.0, "closed": 600.0}
_CALENDAR_SECONDS = {"rth": 600.0, "premarket": 600.0, "closed": 1800.0}
_HISTORY_SECONDS = {"rth": 60.0, "premarket": 300.0, "closed": 600.0}
_GREEKS_ONDEMAND_TTL = 30.0   # a sections iframe asking for another symbol


def _session_phase(now: datetime | None = None) -> str:
    """'premarket' | 'rth' | 'closed' for the ET clock (weekends are closed)."""
    t = (now or datetime.now(ET)).astimezone(ET)
    if t.weekday() >= 5:
        return "closed"
    hm = (t.hour, t.minute)
    if RTH_START <= hm < RTH_END:
        return "rth"
    if PREMARKET_START <= hm < RTH_START:
        return "premarket"
    return "closed"


def _structure_interval(now: datetime | None = None) -> float:
    """Poll MCP intraday_structure every 60s in RTH, every 30m otherwise.

    Polling every 45s 24/7 without reusing sessions drove ~33k HTTP requests;
    outside 09:25-16:05 ET the structure barely changes, and the ladder only
    publishes at ~1/min during the session anyway. Premarket is 30m by request:
    early enough to have the plan before the open, sparse enough to be free.
    """
    t = (now or datetime.now(ET)).astimezone(ET)
    hm = (t.hour, t.minute)
    if t.weekday() < 5 and (9, 25) <= hm <= (16, 5):
        return _STRUCTURE_RTH_SECONDS
    if t.weekday() < 5 and PREMARKET_START <= hm < (9, 25):
        return _STRUCTURE_PREMARKET_SECONDS
    return _STRUCTURE_OFFHOURS_SECONDS


def _merge_structure(prev: dict | None, st: dict) -> dict:
    """Keep the last good levels when a poll fails or returns a partial payload.

    The loop REPLACED the stored structure every minute. One failed/partial MCP
    response therefore blanked the plan ("BULL: — / BEAR: —") or removed it
    entirely for up to a minute, which read as the plan appearing and then
    disappearing. Non-null levels are now retained; `stale` says whether the
    current values came from this poll or the previous one.
    """
    prev = prev or {}
    fresh = bool(st.get("available"))
    out = dict(st)
    for key, value in prev.items():
        if key in ("at", "stale", "error"):
            continue
        if out.get(key) is None and value is not None:
            out[key] = value
    out["available"] = fresh or any(
        out.get(k) is not None
        for k in ("flip", "call_wall_gamma", "put_wall_gamma", "max_gamma_strike",
                  "call_wall", "put_wall", "max_pain", "sma20"))
    out["stale"] = not fresh
    return out


async def _scanner_levels_for(app: FastAPI, symbol: str) -> list:
    """The scanner's level grid for ONE symbol (used by the SYMBOL LEVELS panel).

    The window fetches `/levels/<server symbol>` for every poll; a section for a
    different ticker needs ITS OWN grid, otherwise the panel printed the server
    symbol's levels under the section's header (SPX section showing QQQ levels).
    Failures return [] — an outage must not kill the rest of the section.
    """
    import httpx

    try:
        async with httpx.AsyncClient(timeout=3.0) as http:
            r = await http.get(f"http://127.0.0.1:8765/levels/{symbol.upper()}")
            data = r.json()
            return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


async def _structure_loop(app: FastAPI) -> None:
    """Keep MCP intraday_structure fresh (walls, flip, range, PCR, plan)."""
    import asyncio as _asyncio

    from src.config import settings

    if not settings.gexfocus_mcp_api_key:
        return
    from src.data.gexfocus_macro import fetch_structure

    while True:
        try:
            st = await _asyncio.to_thread(
                fetch_structure, settings.gexfocus_mcp_api_key,
                app.state.symbol, settings.gexfocus_mcp_url)
        except Exception as exc:  # noqa: BLE001
            st = {"available": False, "error": str(exc)[:120]}
        st = _merge_structure(getattr(app.state, "structure", None), st)
        st["at"] = time.monotonic()
        app.state.structure = st
        await _asyncio.sleep(_structure_interval())


async def _gexfocus_macro_loop(app: FastAPI) -> None:
    """Call the GEXfocus MCP macro/calendar tool at the configured ET times.

    Deliberately NOT a poll: it fires once per listed HH:MM (ET, weekdays) and
    stores the result, so released actuals get captured around release windows
    without hammering the endpoint. Disabled unless an MCP key is configured.
    """
    import asyncio as _asyncio

    from src.config import settings

    if not settings.gexfocus_mcp_api_key or not settings.gexfocus_mcp_calendar_enabled:
        return

    def base_times() -> set[str]:
        return {t.strip() for t in settings.gexfocus_mcp_calendar_times.split(",")
                if t.strip()}

    def release_times() -> set[str]:
        """Today's USD medium/high release times, +2 min for vendor ingestion."""
        try:
            from src.data.calendar import fetch_events_exact

            evs = fetch_events_exact(days=1, currencies=("USD",), min_impact="medium")
        except Exception:
            return set()
        out = set()
        today = datetime.now(ET).date().isoformat()
        for e in evs or []:
            if e.get("date") != today:
                continue
            raw = str(e.get("time", "")).replace(" ET", "").strip()[:5]
            if ":" not in raw:
                continue
            try:
                h, m = (int(x) for x in raw.split(":"))
            except ValueError:
                continue
            total = h * 60 + m + 2
            if 8 * 60 + 30 <= total <= 16 * 60:
                out.add(f"{total // 60:02d}:{total % 60:02d}")
        return out

    times = base_times() | release_times()
    sched_day = datetime.now(ET).date().isoformat()
    sched_at = time.monotonic()
    done: set[str] = set()
    while True:
        try:
            now = datetime.now(ET)
            # Rebuild on a new day, or every ~30 min (Forex Factory may publish
            # today's release times after the window first starts).
            if (now.date().isoformat() != sched_day
                    or time.monotonic() - sched_at > 1800):
                if now.date().isoformat() != sched_day:
                    done = set()
                sched_day = now.date().isoformat()
                times = base_times() | release_times()
                sched_at = time.monotonic()
            if now.weekday() < 5:
                stamp = now.strftime("%H:%M")
                key = f"{sched_day} {stamp}"
                if stamp in times and key not in done:
                    done.add(key)
                    from src.data.gexfocus_macro import fetch_calendar, save_events
                    events = await _asyncio.to_thread(
                        fetch_calendar, settings.gexfocus_mcp_api_key,
                        settings.gexfocus_mcp_url)
                    count = await _asyncio.to_thread(
                        save_events, events, settings.gexfocus_mcp_calendar_db)
                    app.state.mcp_calendar = {"at": time.monotonic(),
                                              "count": count, "when": stamp}
                    # A captured release should reach the READ now, not on the
                    # next steady cycle.
                    ctrl = app.state.controller
                    if ctrl is not None and count:
                        try:
                            ctrl.request_read()
                        except Exception:
                            pass
        except Exception as exc:
            app.state.mcp_calendar = {"error": str(exc)[:200]}
        await _asyncio.sleep(20)


def _quiet_logs() -> None:
    """Silence structlog's default DEBUG console renderer.

    The Tk launcher did this (src/runner/tools.launch); the web server runs
    under uvicorn directly, so without it every ``logger.debug`` from the data
    layer prints out (e.g. databento_no_rows on each market poll). WARNING and
    above are kept.
    """
    import logging

    try:
        import structlog

        structlog.configure(
            wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    except Exception:  # pragma: no cover - logging is best-effort
        pass


@asynccontextmanager
async def _lifespan(app: FastAPI):
    if app.state.controller is None:
        # Module-level `app` (uvicorn): configure from the launcher's env.
        _quiet_logs()
        app.state.symbol = os.environ.get("CONTEXT_WEB_SYMBOL", "QQQ").upper()
        app.state.gex_path = ROOT / "data" / f"gex_live_{app.state.symbol}.json"
        app.state.config = {
            "interval": int(os.environ.get("CONTEXT_WEB_INTERVAL", "20")),
            "ai_interval": int(os.environ.get("CONTEXT_WEB_AI_INTERVAL", "180")),
            "use_ai": os.environ.get("CONTEXT_WEB_AI", "1") != "0",
            # The window runs overnight; the READ is gated to ~premarket-open
            # through the close in ET so it does not call the AI all night.
            "read_start": os.environ.get("CONTEXT_WEB_READ_START", "08:30"),
            "read_end": os.environ.get("CONTEXT_WEB_READ_END", "16:00"),
            "read_weekdays_only": os.environ.get(
                "CONTEXT_WEB_READ_WEEKDAYS_ONLY", "1") != "0",
        }
        app.state.controller = _build_controller(app)
    tick = asyncio.create_task(_tick_loop(app))
    bars = asyncio.create_task(_bars_loop(app))
    cal = asyncio.create_task(_calendar_loop(app))
    watch = asyncio.create_task(_watchlist_loop(app))
    hist = asyncio.create_task(_ladder_history_loop(app))
    macro = asyncio.create_task(_gexfocus_macro_loop(app))
    struct = asyncio.create_task(_structure_loop(app))
    index = asyncio.create_task(_index_feed_loop(app))
    greeks = asyncio.create_task(_greeks_loop(app))
    scan = asyncio.create_task(_scanner_loop(app))
    try:
        yield
    finally:
        for task in (tick, bars, cal, watch, hist, macro, struct, index, greeks, scan):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        app.state.controller.close()


STREAM_MAXG_MAX_AGE = 1800.0     # 30 min: older than that is not a level anymore
STREAM_MAXG_WRITE_EVERY = 30.0   # disk-memo throttle


def _stream_maxg_value(app, raw_value, *, now: float | None = None,
                       path: Path | None = None, symbol: str | None = None,
                       et_date=None):
    """Sticky NDF max gamma -> (strike | None, stale, age_s).

    The vendor puts `max_gamma_strike` in only ~60% of stream frames, and the
    stream itself can die for hours (2026-12-17: dead from 11:37). The gold dot
    must therefore hold the last observed strike instead of blinking out — and it
    must survive a page reload or a server restart, so the memo is also written
    to disk. Two guards keep it honest:

    - **same ET session only.** A strike from yesterday (SPX 6975 while spot is
      7160) is not on today's ladder; drawing it would invent a level.
    - **at most 30 minutes old.** Beyond that the level has been repriced away.
    """
    now = time.time() if now is None else now
    sym = (symbol or app.state.symbol).upper()
    memo_path = path or getattr(app.state, "stream_maxg_path", None) or (
        ROOT / "data" / f"stream_maxg_{sym}.json")
    et_date = et_date or datetime.now(ET).date()

    memo = getattr(app.state, "stream_maxg", None)
    if memo is None and not getattr(app.state, "stream_maxg_loaded", False):
        app.state.stream_maxg_loaded = True
        try:
            import json as _json

            disk = _json.loads(memo_path.read_text(encoding="utf-8"))
            if (isinstance(disk.get("k"), int | float)
                    and isinstance(disk.get("ts"), int | float)):
                memo = {"k": float(disk["k"]), "ts": float(disk["ts"])}
        except Exception:  # noqa: BLE001
            memo = None

    if raw_value is not None:
        memo = {"k": float(raw_value), "ts": now}
        if now - float(getattr(app.state, "stream_maxg_written", 0.0)) > STREAM_MAXG_WRITE_EVERY:
            try:
                import json as _json

                memo_path.parent.mkdir(parents=True, exist_ok=True)
                memo_path.write_text(_json.dumps(memo), encoding="utf-8")
                os.chmod(memo_path, 0o600)
                app.state.stream_maxg_written = now
            except Exception:  # noqa: BLE001
                pass
        app.state.stream_maxg = memo
        return memo["k"], False, 0.0

    app.state.stream_maxg = memo
    if not memo:
        return None, False, None
    age = max(0.0, now - memo["ts"])
    same_session = datetime.fromtimestamp(memo["ts"], ET).date() == et_date
    if not same_session or age > STREAM_MAXG_MAX_AGE:
        return None, False, None
    return memo["k"], True, age


def _gex_view(app: FastAPI) -> tuple[dict, dict, list[str]]:
    """Filtered gex state + per-strike Δ since the last distinct map + GEX READ.

    Δ is computed against the previously served ladder, matching the GEX
    dashboard's "Δ update" column. Never blocks on a vendor call.
    """
    gex = read_gex(app.state.gex_path)
    # The WS/NDF max gamma is a STREAM field. Capture it before the MCP overlay
    # moves it aside, so the gold dot exists even when no MCP structure arrived.
    raw_stream_maxg = gex.get("max_gamma_strike")
    st = getattr(app.state, "structure", None) or {}
    _overlay_structure(gex, st)
    # Sticky, server-side: the dot used to live only in a JS variable, so any
    # page reload during a gap (the vendor's NDF stream died at 11:37 on 12-17)
    # opened with no dot at all. Remember the last real value here and hand it
    # back with its age so the marker persists but never claims to be live.
    # Only for a ladder we can actually draw: an unavailable payload must stay
    # exactly {"available": False}.
    if gex.get("available"):
        stream_val = gex.get("max_gamma_strike_stream")
        if stream_val is None:
            stream_val = raw_stream_maxg
        k_val, k_stale, k_age = _stream_maxg_value(app, stream_val)
        if k_val is not None:
            gex["max_gamma_strike_stream"] = k_val
            gex["stream_maxg_age_s"] = round(k_age, 1)
            if k_stale:
                gex["stream_maxg_stale"] = True
    changes: dict[float, float] = {}
    if gex.get("available"):
        key = tuple((b["strike"], b["total"]) for b in gex["ladder"])
        prev = app.state.gex_prev
        if app.state.gex_key is not None and key != app.state.gex_key:
            changes = {b["strike"]: b["total"] - prev[b["strike"]]
                       for b in gex["ladder"] if b["strike"] in prev}
        app.state.gex_prev = {b["strike"]: b["total"] for b in gex["ladder"]}
        app.state.gex_key = key
    read_lines: list[str] = []
    if gex.get("available"):
        try:
            from src.engine.gex_panel import read_lines as gex_read_lines

            read_lines = gex_read_lines(gex, changes=changes, compact=True)
        except Exception:
            read_lines = []
    return gex, changes, read_lines


def read_zero_dte(path: Path, symbol: str) -> dict:
    """True per-strike GEX for the FRONT (today's) expiry, from the weekly cache.

    The weekly cache stores a per-expiry matrix (unit dollar_gex_1pct); column 0
    is the nearest expiry, which is 0DTE during the session. This is a DIFFERENT
    scope and unit from the live intraday aggregate — never blend or rank them.
    """
    import sqlite3

    try:
        conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT source_ts, normalized FROM expiry_maps WHERE symbol=? "
            "ORDER BY observed_at DESC LIMIT 1", (symbol.upper(),)).fetchone()
        conn.close()
    except Exception:
        return {"available": False}
    if row is None:
        return {"available": False}
    try:
        n = json.loads(row["normalized"])
    except (TypeError, ValueError):
        return {"available": False}
    exps = n.get("expirations") or []
    strikes = n.get("strikes") or []
    matrix = n.get("matrix") or []
    if not exps or not strikes or not matrix:
        return {"available": False}
    today = datetime.now(ET).date().isoformat()
    # Strict: column 0 is only 0DTE when today's expiry is actually listed.
    # A silent front-column fallback would label another expiry "0DTE".
    if today not in exps:
        return {"available": False, "reason": "no 0DTE expiry today",
                "front": exps[0]}
    idx = exps.index(today)
    ladder = []
    # "this week" = columns expiring on or before this week's Friday (ET).
    day = datetime.now(ET).date()
    # Upcoming Friday on/after today (weekend rolls to next week's Friday).
    friday = (day + timedelta(days=(4 - day.weekday()) % 7)).isoformat()
    week_cols = [i for i, e in enumerate(exps) if e <= friday]
    week_ladder = []
    for i, strike in enumerate(strikes):
        if i >= len(matrix):
            break
        r = matrix[i]
        if idx < len(r) and isinstance(r[idx], int | float):
            ladder.append({"strike": float(strike), "total": r[idx]})
        vals = [r[c] for c in week_cols
                if c < len(r) and isinstance(r[c], int | float)]
        if vals:
            week_ladder.append({"strike": float(strike), "total": sum(vals)})
    # Source-clock age, never the relay write time. The vendor recomputes the
    # matrix ~once a minute; >180s means the map stopped updating (post-close
    # or an outage), so the panel must say stale, not "live levels".
    age_s = None
    try:
        src = datetime.fromisoformat(str(row["source_ts"]))
        if src.tzinfo is not None:
            age_s = max(0, round((datetime.now(ET) - src).total_seconds()))
    except (TypeError, ValueError):
        pass
    return {"available": bool(ladder), "expiry": exps[idx],
            "is_today": True, "spot": n.get("spot"),
            "unit": n.get("unit"), "source_ts": row["source_ts"],
            "age_s": age_s, "stale": age_s is None or age_s > 180,
            "week_through": friday, "week_ladder": week_ladder,
            "available_expiries": exps,
            "ladder": ladder}


def read_expiry_ladder(path: Path, symbol: str, scope: str) -> dict:
    """Live per-strike net GEX for ANY expiry scope from the latest matrix.

    The matrix is a strike × expiry grid (unit dollar_gex_1pct). A scope may be
    ``0dte``, ``1dte``, ``dte:0,1``, ``week`` or ``exp:YYYY-MM-DD,...`` (see
    ``parse_expiry_scope``); the selected expiry columns are summed per strike.
    This is a different scope/unit from the intraday aggregate — never mix them.
    """
    import sqlite3

    from src.data.ladder_history import parse_expiry_scope

    base = {"symbol": symbol.upper(), "scope": scope, "available": False,
            "expiries": [], "available_expiries": []}
    try:
        conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT source_ts, normalized FROM expiry_maps WHERE symbol=? "
            "ORDER BY observed_at DESC LIMIT 1", (symbol.upper(),)).fetchone()
        conn.close()
    except Exception:
        return {**base, "reason": "weekly cache unavailable"}
    if row is None:
        return {**base, "reason": "no expiry matrix stored"}
    try:
        n = json.loads(row["normalized"])
    except (TypeError, ValueError):
        return {**base, "reason": "unreadable expiry matrix"}
    exps = n.get("expirations") or []
    strikes = n.get("strikes") or []
    matrix = n.get("matrix") or []
    base["unit"] = n.get("unit")
    base["spot"] = n.get("spot")
    base["source_ts"] = row["source_ts"]
    base["available_expiries"] = list(exps)
    age_s = None
    try:
        src = datetime.fromisoformat(str(row["source_ts"]))
        if src.tzinfo is not None:
            age_s = max(0, round((datetime.now(ET) - src).total_seconds()))
    except (TypeError, ValueError):
        pass
    base.update({"age_s": age_s, "stale": age_s is None or age_s > 180})
    cols = parse_expiry_scope(scope, datetime.now(ET).date(), exps)
    if not cols:
        return {**base, "reason": f"no expiry listed for scope '{scope}'"}
    base["expiries"] = [exps[c] for c in cols]
    ladder = []
    for i, strike in enumerate(strikes):
        if i >= len(matrix):
            break
        r = matrix[i]
        vals = [r[c] for c in cols
                if c < len(r) and isinstance(r[c], int | float)]
        if vals and isinstance(strike, int | float):
            ladder.append({"strike": float(strike), "total": sum(vals)})
    return {**base, "available": bool(ladder), "ladder": ladder}


def _zero_dte_view(app: FastAPI) -> dict:
    if not app.state.weekly_db:
        return {"available": False}
    now = time.monotonic()
    cache = app.state.zero_dte_cache
    if cache.get("data") is not None and now - cache.get("at", 0) < 30:
        return cache["data"]
    data = read_zero_dte(app.state.weekly_db, app.state.symbol)
    app.state.zero_dte_cache = {"at": now, "data": data}
    return data


_FLOW_SERIES_KEYS = (
    "time", "price", "ndf", "fep", "threshold_long", "threshold_short",
    "net_call_premium", "net_put_premium", "net_premium_0dte",
    "net_call_premium_0dte", "net_put_premium_0dte",
    "call_wall_gamma", "put_wall_gamma", "max_gamma_strike",
)
_SECTION_TTL = 15.0   # a non-default symbol's section stays cached this long


def _flow_of(frames) -> dict:
    """The /api/flow_series shape for a ladder-history dict."""
    fr = (frames or {}).get("frames") or []
    return {"date": (frames or {}).get("date"),
            "series": [{k: f.get(k) for k in _FLOW_SERIES_KEYS} for f in fr]}


async def _structure_for(app: FastAPI, sym: str):
    """Lazily fetch + cache the vendor intraday structure for one symbol."""
    from src.config import settings

    key = getattr(settings, "gexfocus_mcp_api_key", "")
    if not key:
        return None
    now = time.monotonic()
    ttl = _structure_interval()
    cached = (getattr(app.state, "section_structure", None) or {}).get(sym)
    if cached and now - cached["at"] < ttl:
        return cached["data"]
    from src.data.gexfocus_macro import fetch_structure

    try:
        st = await asyncio.to_thread(fetch_structure, key, sym,
                                     settings.gexfocus_mcp_url)
    except Exception:
        st = None
    store = dict(getattr(app.state, "section_structure", None) or {})
    store[sym] = {"at": now, "data": st}
    app.state.section_structure = store
    return st


def _overlay_structure(gex: dict, st) -> None:
    """Fill walls/flip + MCP intraday plan context into `gex` (in place)."""
    if not (gex.get("available") and st):
        return
    # A retained structure (this poll failed, the previous one had levels) is
    # still worth using, but it must be labelled as retained, not live.
    has_levels = st.get("available") or any(
        st.get(k) is not None
        for k in ("flip", "call_wall_gamma", "put_wall_gamma", "max_gamma_strike",
                  "max_pain", "call_wall", "put_wall"))
    if not has_levels:
        return
    from src.data.gexfocus_macro import build_intraday_plan

    # Keep the granular WebSocket max_gamma_strike before the structure value
    # overwrites it (ladder = smoothed, WS = granular).
    gex["max_gamma_strike_stream"] = gex.get("max_gamma_strike")
    filled = False
    for key in ("call_wall_gamma", "put_wall_gamma", "flip", "max_gamma_strike"):
        if st.get(key) is not None:
            gex[key] = st[key]
            filled = True
    for key in ("ndf", "fep", "net_call_premium", "net_put_premium",
                "net_premium_0dte"):
        if gex.get(key) is None and st.get(key) is not None:
            gex[key] = st[key]
            filled = True
    if filled:
        gex["structure_scope"] = f"intraday {st.get('expiration') or ''}".strip()
        gex["structure_as_of"] = st.get("as_of")
    plan = build_intraday_plan(st, gex.get("price"))
    if plan:
        if st.get("stale"):
            plan["retained"] = True
        gex["intraday_plan"] = plan
    if st.get("stale"):
        gex["structure_stale"] = True


def _register_routes(app: FastAPI) -> None:
    @app.get("/api/health")
    async def health():
        return {"status": "ok", "symbol": app.state.symbol}

    @app.post("/api/chat")
    async def chat(payload: dict):
        """MCP chat: server-side tool loop. Keys never reach the browser."""
        from src.config import settings
        from src.data import chat_store
        from src.data.mcp_chat import answer as chat_answer

        question = str((payload or {}).get("message") or "").strip()
        if not question:
            return {"answer": "empty message", "error": True}
        history = (payload or {}).get("history") or []
        from src.data.chat_tools import build_digest

        try:
            digest = await asyncio.to_thread(build_digest, app.state.symbol)
        except Exception:
            digest = None
        result = await chat_answer(
            question, history, model=settings.openrouter_chat_model or None,
            symbol=app.state.symbol, digest=digest)
        # Persist the turn so the day can be reopened later.
        try:
            await asyncio.to_thread(chat_store.append, "user", question,
                                    db=settings.mcp_chat_db)
            await asyncio.to_thread(
                chat_store.append, "assistant", result.get("answer", ""),
                result.get("tools") or [], db=settings.mcp_chat_db)
        except Exception:
            pass
        return result

    @app.get("/api/chat/history")
    async def chat_history(day: str | None = None):
        from src.config import settings
        from src.data import chat_store

        today = datetime.now(ET).date().isoformat()
        target = day or today
        messages = await asyncio.to_thread(
            chat_store.day_messages, target, db=settings.mcp_chat_db)
        all_days = await asyncio.to_thread(chat_store.days, db=settings.mcp_chat_db)
        if not any(d["day"] == today for d in all_days):
            all_days.append({"day": today, "count": 0})
        return {"day": target, "today": today, "is_today": target == today,
                "days": sorted(all_days, key=lambda d: d["day"]),
                "messages": messages}

    @app.delete("/api/chat/history")
    async def chat_clear(day: str | None = None):
        from src.config import settings
        from src.data import chat_store

        target = day or datetime.now(ET).date().isoformat()
        n = await asyncio.to_thread(chat_store.clear_day, target,
                                    db=settings.mcp_chat_db)
        return {"day": target, "deleted": n}

    @app.get("/api/ladder_history")
    async def ladder_history(scope: str = "aggregate", symbol: str = ""):
        # 0dte/week history comes from the locally stored expiry maps (the vendor
        # has no matrix history endpoint); aggregate stays the archive. The
        # publisher collects the matrix for EVERY streamed symbol, so `symbol`
        # lets a section show another symbol's expiry scope instead of silently
        # getting the server symbol's.
        sym = (symbol or app.state.symbol).upper()
        if scope and scope != "aggregate":
            from src.data.ladder_history import build_expiry_history

            if sym == app.state.symbol:
                cache = app.state.expiry_hist_cache.get(scope) or {}
                if cache.get("data") is None or time.monotonic() - cache["at"] > 60:
                    data = await asyncio.to_thread(
                        build_expiry_history, app.state.weekly_db, sym, scope=scope)
                    app.state.expiry_hist_cache[scope] = {
                        "at": time.monotonic(), "data": data}
                    return data
                return cache["data"]
            key = f"{sym}:{scope}"
            per = dict(getattr(app.state, "expiry_hist_sym", None) or {})
            cache = per.get(key) or {}
            if cache.get("data") is None or time.monotonic() - cache["at"] > 60:
                data = await asyncio.to_thread(
                    build_expiry_history, app.state.weekly_db, sym, scope=scope)
                per[key] = {"at": time.monotonic(), "data": data}
                app.state.expiry_hist_sym = per
                return data
            return cache["data"]
        if sym != app.state.symbol:
            payload = await section(symbol=sym, scope="aggregate")
            return payload.get("ladder_history") or {}
        return app.state.ladder_history or {}

    @app.get("/api/expiry_ladder")
    async def expiry_ladder(scope: str = "0dte", symbol: str = ""):
        """Live per-strike net GEX for an EXPIRY scope (from the latest matrix).

        scope: 0dte | 1dte | dte:0,1 | week | exp:YYYY-MM-DD,... (see
        parse_expiry_scope). Separate from the intraday aggregate ladder.
        """
        sym = (symbol or app.state.symbol).upper()
        now = time.monotonic()
        per = dict(getattr(app.state, "expiry_live_sym", None) or {})
        key = f"{sym}:{scope}"
        hit = per.get(key)
        if hit and now - hit["at"] < 10:
            return hit["data"]
        data = await asyncio.to_thread(
            read_expiry_ladder, app.state.weekly_db, sym, scope)
        per[key] = {"at": now, "data": data}
        app.state.expiry_live_sym = per
        return data

    @app.get("/api/section")
    async def section(symbol: str = "", scope: str = ""):
        """ONE window section: the data a ladder + GEX panel needs for ONE symbol.

        The window's own symbol is already warm (background loops). Any OTHER
        symbol is built on demand from the same per-symbol FILES
        (gex_live_<SYM>.json, gex_archive_<SYM>_*.jsonl) and cached for
        _SECTION_TTL seconds, so several sections can show several tickers
        against ONE server instead of one server per ticker. `scope` is
        honoured for the window's own symbol; a non-default symbol always reads
        the aggregate archive (the expiry-matrix scopes stay default-only).
        """
        sym = (symbol or app.state.symbol).upper()
        if sym == app.state.symbol:
            gex, changes, read = _gex_view(app)
            frames = (app.state.ladder_history or {})
            flow = _flow_of(frames)
            # `frames` are 87% of this payload (~728 KB of 841 KB) and the 2 s
            # poll never reads them: only the ladder panel's aggregate request
            # (scope=aggregate) needs them. Send the series (what the FLOW panel
            # draws) always; send the frames only when asked. `flow` wrapped the
            # same series a second time, so it is gone (the client reads `series`).
            out = {"symbol": sym, "default": True, "gex": gex,
                   "gex_changes": changes, "gex_read": read,
                   "series": flow["series"], "date": flow["date"],
                   "levels": await _scanner_levels_for(app, sym),
                   "zero_dte": _zero_dte_view(app)}
            if scope == "aggregate":
                out["ladder_history"] = frames
            return out
        now = time.monotonic()
        # Two variants per symbol: the 2 s poll (no frames) and the ladder
        # panel's aggregate request (with frames). A single key served the poll's
        # frames-less payload to the ladder request for the whole TTL.
        ckey = f"{sym}:{'frames' if scope == 'aggregate' else 'light'}"
        cached = (getattr(app.state, "section_cache", None) or {}).get(ckey)
        if cached and now - cached["at"] < _SECTION_TTL:
            return cached["data"]
        from src.data.ladder_history import build_ladder_history

        try:
            frames = await asyncio.to_thread(build_ladder_history, sym)
        except Exception:
            frames = {}
        flow = _flow_of(frames)
        gex = read_gex(ROOT / "data" / f"gex_live_{sym}.json")
        _overlay_structure(gex, await _structure_for(app, sym))
        payload = {
            "symbol": sym, "default": False,
            "gex": gex, "gex_changes": {}, "gex_read": [],
            "series": flow["series"], "date": flow["date"],
            "levels": await _scanner_levels_for(app, sym),
            "zero_dte": await asyncio.to_thread(read_zero_dte,
                                                app.state.weekly_db, sym),
        }
        # See the default path: the frames are the bulk of the payload and only
        # the ladder panel's aggregate request needs them.
        if scope == "aggregate":
            payload["ladder_history"] = frames
        sc = dict(getattr(app.state, "section_cache", None) or {})
        sc[ckey] = {"at": now, "data": payload}
        app.state.section_cache = sc
        return payload

    @app.get("/api/read_history")
    async def read_history():
        """Full READ history; fetched only on load / new READ, not every 2 s.

        It was the bulk of /api/state (~317 KB of ~378 KB), making every window
        parse and discard it on each poll. Kept as its own endpoint so the READ
        panel's history navigation is unchanged.
        """
        c = app.state.controller
        return _finite({"symbol": app.state.symbol, "history": c.ai_history})

    @app.get("/api/state")
    async def state():
        c = app.state.controller
        data = c.data
        history = c.ai_history
        latest = history[-1] if history else None
        read = {"text": latest["text"] if latest else c.ai_text,
                "captured_at": latest.get("captured_at") if latest else c.ai_captured_at,
                "model": app.state.model}
        gex, changes, gex_read = _gex_view(app)
        week = app.state.calendar_week or {}
        watch = app.state.watchlist or {}
        from src.config import settings as _s

        chat_model = _s.openrouter_chat_model or _s.openrouter_model
        payload = {
            "symbol": app.state.symbol,
            "server_time_et": datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET"),
            "gex": gex,
            "gex_changes": changes,
            "scanner": getattr(app.state, "scanner", None)
            or {"ok": False, "hint": "scanner not polled yet"},
            "gex_read": gex_read,
            "zero_dte": _zero_dte_view(app),
            "index_spot": (app.state.index_feed.spot if app.state.index_feed else None),
            "index_candle": (app.state.index_feed.forming() if app.state.index_feed
                             else None),
            "index_source": ("itick" if app.state.index_feed else None),
            "mcp_calendar": app.state.mcp_calendar or {},
            "chat_model": chat_model,
            "read": read,
            "ai_error": c.ai_error,
            "ai_pending": bool(c.summarize and c.key() != c.ai_key),
            "headlines": data.get("headlines") or [],
            "macro": {k: v.get("chg_pct") for k, v in
                      (data.get("macro") or {}).items() if isinstance(v, dict)},
            "flow": data.get("flow") or {},
            "rotation": data.get("rotation") or {},
            "calendar": data.get("events") or [],
            "calendar_week": week.get("events") or [],
            "calendar_week_age_s": (round(time.monotonic() - week["at"], 0)
                                    if week.get("at") else None),
            "watchlist": watch.get("rows") or [],
            "watchlist_age_s": (round(time.monotonic() - watch["at"], 0)
                                if watch.get("at") else None),
            "moves": data.get("move_news") or [],
            "prices_ready": bool(data.get("prices")),
            "news_status": data.get("news_status") or {},
            "source_fetched_at": data.get("source_fetched_at") or {},
            "source_errors": data.get("source_errors") or {},
        }
        return _finite(payload)

    @app.get("/api/bars")
    async def bars(request: Request, symbol: str | None = None,
                   interval: str = "5m"):
        sym = (symbol or app.state.symbol).upper()
        if interval not in ("1m", "5m"):
            interval = "5m"
        if sym == app.state.symbol.upper():
            # Only the window's OWN symbol steers the background loop; a section
            # asking for 1m must not switch the main window's 5m cache.
            app.state.bars_interval = interval
        entry = app.state.bars.get(interval) or {}
        data = entry.get("data") or {}
        rows = (data.get("bars") or {}).get(sym)
        session = data.get("session")
        if not rows and sym != app.state.symbol:
            # A section for a symbol the background loop does not keep (the
            # sections window): fetch ITS bars on demand, with a short TTL. Without
            # this the chart kept the server symbol's candles AND its y-scale.
            key = f"{sym}:{interval}"
            cache = (getattr(app.state, "bars_ondemand", None) or {}).get(key)
            if cache and time.monotonic() - cache["at"] < 20:
                rows, session = cache["rows"], cache.get("session")
            else:
                from scripts.live_context import gather_chart_bars
                try:
                    d2 = await asyncio.to_thread(gather_chart_bars, sym, interval)
                    rows = (d2.get("bars") or {}).get(sym) or []
                    session = d2.get("session") or session
                except Exception:
                    rows = []
                store = dict(getattr(app.state, "bars_ondemand", None) or {})
                store[key] = {"at": time.monotonic(), "rows": rows, "session": session}
                app.state.bars_ondemand = store
        rows = rows or []
        out = []
        for ts, o, h, lo, c in rows:
            try:
                out.append({"time": et_naive_to_epoch(ts), "open": float(o),
                            "high": float(h), "low": float(lo), "close": float(c)})
            except (TypeError, ValueError):
                continue  # a malformed bar is skipped, never handed to the chart
        out.sort(key=lambda b: b["time"])
        age = (round(time.monotonic() - entry["at"], 1)
               if entry.get("at") else None)
        return {"symbol": sym, "session": session,
                "interval": interval, "bars": out,
                "error": entry.get("error"), "fetched_age_s": age}

    @app.get("/api/greeks")
    async def greeks(symbol: str | None = None):
        """Per-strike gex/delta/vanna/charm (polled /greeks/last) for the ladder.

        `symbol=` matters in the sections window: the background loop only keeps
        the server's own symbol, and without this a SPX section drew the server's
        (QQQ) DEX/VANNA/CHARM bars over SPX strikes.
        """
        sym = (symbol or app.state.symbol).upper()
        if sym == app.state.symbol.upper():
            g = app.state.greeks or {}
            return {"symbol": sym, "maps": g.get("maps") or {},
                    "error": g.get("error"), "available": bool(g.get("maps"))}
        cache = dict(getattr(app.state, "greeks_ondemand", None) or {})
        hit = cache.get(sym)
        if not hit or time.monotonic() - hit["at"] > _GREEKS_ONDEMAND_TTL:
            got = await asyncio.to_thread(fetch_greeks_maps, sym)
            hit = {**got, "at": time.monotonic()}
            cache[sym] = hit
            app.state.greeks_ondemand = cache
        return {"symbol": sym, "maps": hit["maps"], "error": hit["error"],
                "available": bool(hit["maps"])}

    @app.get("/api/flow_series")
    async def flow_series():
        """Session series for the FEP overlay + 0DTE premium / NDF flow panel."""
        frames = (app.state.ladder_history or {}).get("frames") or []
        keys = ("time", "price", "ndf", "fep", "threshold_long", "threshold_short",
                "net_call_premium", "net_put_premium", "net_premium_0dte",
                "net_call_premium_0dte", "net_put_premium_0dte",
                "call_wall_gamma", "put_wall_gamma", "max_gamma_strike")
        return {"symbol": app.state.symbol, "date": (app.state.ladder_history or {}).get("date"),
                "series": [{k: f.get(k) for k in keys} for f in frames]}

    @app.get("/api/option_contract")
    async def option_contract(symbol: str, strike: float, dir: str = "call",
                              interval: str = "1m", exp: str = ""):
        """Webull OPRA live quote + 1m bars for one option contract.

        Resolution uses `list_option_contracts` (root_symbol), bars use
        `get_option_history_bars`, quote uses `get_option_snapshot` — all need the
        OPRA non-display subscription.
        """
        import asyncio as _asyncio

        def _fnum(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        def _go():
            from src.data.wb_chain import candidate_roots
            from src.data.webull import get_webull

            w = get_webull()
            today = datetime.now(ET).date()
            right = "CALL" if str(dir).lower().startswith("c") else "PUT"
            # 0DTE ONLY by default. The user trades the 0DTE, which is always the
            # WEEKLY root (SPXW for SPX) expiring TODAY — no monthly / further
            # weekly expiries are queried. `exp=` still allows one specific date.
            day = exp or today.isoformat()
            # Ask the 0DTE root first, then the base root as a fallback (a plain
            # equity has no `…W`; an index 0DTE is always the `…W`). First root
            # that answers wins, so SPX costs a single query.
            prefer = f"{symbol.upper()}W"
            roots = sorted(candidate_roots(symbol), key=lambda r: 0 if r == prefer else 1)
            rows, seen = [], set()
            for root in roots:
                for r in w.option_contracts(root, option_type=right,
                                            strike=float(strike),
                                            start=day, end=day) or []:
                    sym_r = r.get("symbol")
                    if sym_r and sym_r not in seen:
                        seen.add(sym_r)
                        rows.append(r)
                if rows:
                    break
            if not rows:
                return {"error": f"no {right.lower()} {strike} for {day} "
                                 f"(no 0DTE listed)", "bars": []}
            rows.sort(key=lambda r: (str(r.get("expiration_date") or ""),
                                     str(r.get("symbol") or "")))
            c = rows[0]
            raw = c.get("symbol")
            resp = w.option_bars([raw], timespan="M5" if interval == "5m" else "M1",
                                 count=390)
            raw_bars = (resp[0] if isinstance(resp, list) and resp else {}) or {}
            bars = []
            for b in raw_bars.get("result") or []:
                try:
                    ts = datetime.fromisoformat(str(b["time"]).replace("+0000", "+00:00"))
                    bars.append({"time": int(ts.timestamp()), "open": float(b["open"]),
                                 "high": float(b["high"]), "low": float(b["low"]),
                                 "close": float(b["close"])})
                except (KeyError, TypeError, ValueError):
                    continue
            bars.sort(key=lambda x: x["time"])
            snap = {}
            try:
                snaps = w.option_snapshot([raw])
                snap = (snaps[0] if isinstance(snaps, list) and snaps else {}) or {}
            except Exception:  # noqa: BLE001
                snap = {}
            return {"raw": raw, "strike": float(strike),
                    "right": "C" if right == "CALL" else "P",
                    "exp": c.get("expiration_date"),
                    "last": _fnum(snap.get("close") or snap.get("price")),
                    "bid": _fnum(snap.get("bid")), "ask": _fnum(snap.get("ask")),
                    "volume": snap.get("volume"), "oi": snap.get("open_interest"),
                    "iv": _fnum(snap.get("imp_vol")), "bars": bars}
        try:
            return await _asyncio.to_thread(_go)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)[:160], "bars": []}


def create_app(symbol: str = "QQQ", *, controller=None, gex_path=None,
               interval: int = 20, ai_interval: int = 180, use_ai: bool = True,
               model: str | None = None, bars: dict | None = None,
               watchlist: dict | None = None, watch_symbols: list | None = None,
               ladder_history: dict | None = None, weekly_db=None,
               read_start=None, read_end=None, read_weekdays_only=True) -> FastAPI:
    """App factory. `controller`/`bars`/`watchlist` injection keeps tests offline."""
    app = FastAPI(title="ScalpMasterV3 Live Context", lifespan=_lifespan)
    app.state.symbol = symbol.upper()
    app.state.controller = controller
    app.state.gex_path = (Path(gex_path) if gex_path is not None
                          else ROOT / "data" / f"gex_live_{symbol.upper()}.json")
    app.state.gex_prev = {}
    app.state.gex_key = None
    app.state.structure = {}   # MCP 0DTE walls/flip when the stream is silent
    app.state.index_feed = None  # iTick real-time index feed (SPX), if configured
    app.state.greeks = None      # /greeks/last poll for the ladder greek switcher
    app.state.model = model
    app.state.bars = dict(bars or {})   # {interval: {"data": {...}, "at": t, "error": e}}
    app.state.bars_interval = "5m"
    app.state.bars_ttl = 60
    app.state.backfill = None    # in-flight history backfill job (GEX panel button)
    # Sticky NDF max-gamma memo (disk copy survives reloads/restarts).
    app.state.stream_maxg = None
    app.state.stream_maxg_loaded = False
    app.state.stream_maxg_path = ROOT / "data" / f"stream_maxg_{symbol.upper()}.json"
    app.state.calendar_week = {}
    app.state.watchlist = dict(watchlist or {})   # {"rows": [...], "at": t}
    app.state.watchlist_symbols = list(watch_symbols or [])
    app.state.watchlist_ttl = 90
    app.state.ladder_history = dict(ladder_history or {})
    # A caller (tests / replay) may inject a fixed history; the slow loop must
    # not clobber it by re-reading the newest archive on disk.
    app.state.ladder_history_injected = bool(ladder_history)
    app.state.weekly_db = (Path(weekly_db) if weekly_db is not None
                           else ROOT / "data" / "gex_weekly.sqlite")
    app.state.zero_dte_cache = {"at": 0, "data": None}
    app.state.expiry_hist_cache = {}
    app.state.mcp_calendar = {}
    app.state.config = {"interval": interval, "ai_interval": ai_interval,
                        "use_ai": use_ai, "read_start": read_start,
                        "read_end": read_end,
                        "read_weekdays_only": read_weekdays_only}
    _register_routes(app)
    @app.post("/api/entry_card")
    async def entry_card(request: Request):
        """Store a pre-trade card, and forward it to the vendor journal if set.

        The card is written BEFORE the entry and carries the exit plan (stop,
        targets, exit rule) so it is defined when the position is opened, not
        after three red candles. Local JSONL is authoritative; the vendor push is
        best-effort and never blocks the save.
        """
        import asyncio as _asyncio
        import json
        import os

        from src.config import settings as _s

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body or {}

        def _num(key):
            v = body.get(key)
            if v in (None, ""):
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        side = str(body.get("side") or "").upper()
        if side not in ("CALL", "PUT"):
            return {"ok": False, "error": "side must be CALL or PUT"}
        trigger, inval = _num("trigger"), _num("invalidation")
        if not trigger or not inval:
            return {"ok": False, "error": "trigger and invalidation are required"}
        if trigger == inval:
            return {"ok": False, "error": "invalidation must differ from the trigger"}
        risk_pts = abs(trigger - inval)
        t1, t2 = _num("target1"), _num("target2")
        card = {
            "ts_et": datetime.now(ET).isoformat(timespec="seconds"),
            "date": datetime.now(ET).date().isoformat(),
            "symbol": str(body.get("symbol") or app.state.symbol).upper(),
            "side": side,
            "setup": str(body.get("setup") or "")[:120],
            "trigger": trigger,
            "invalidation": inval,
            "risk_pts": round(risk_pts, 4),
            "target1": t1,
            "target2": t2,
            "r_target1": (round(abs(t1 - trigger) / risk_pts, 2)
                          if t1 is not None and risk_pts else None),
            "contract": str(body.get("contract") or "")[:40],
            "size": _num("size"),
            "risk_usd": _num("risk_usd"),
            "exit_rule": str(body.get("exit_rule") or "")[:240],
            "max_hold_min": _num("max_hold_min"),
            "note": str(body.get("note") or "")[:400],
            "spot": _num("spot"),
            "source": "live_context",
        }
        folder = Path(_s.entry_cards_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"entry_cards_{card['date']}.jsonl"
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(card) + "\n")
            os.chmod(path, 0o600)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"could not write card: {exc}"[:200]}

        remote = {"skipped": "GEXFOCUS_JOURNAL_URL not configured"}
        url = (_s.gexfocus_journal_url or "").strip()
        if url and not body.get("no_remote"):
            def _push():
                import httpx

                headers = {"content-type": "application/json"}
                token = _s.gexfocus_journal_token or _s.gexfocus_api_key
                if token:
                    headers["x-api-key"] = token
                # The payload carries both our names and the flat ones a typical
                # journal accepts, so one POST works either way.
                payload = dict(card)
                payload.update({"ticker": card["symbol"], "direction": side.lower(),
                                "entry": trigger, "stop": inval,
                                "target": t1, "r": card["r_target1"]})
                try:
                    r = httpx.post(url, json=payload, headers=headers, timeout=10)
                    return {"status": r.status_code,
                            "body": (r.text or "")[:200]}
                except Exception as exc:  # noqa: BLE001
                    return {"error": str(exc)[:160]}

            remote = await _asyncio.to_thread(_push)
        return {"ok": True, "card": card, "path": str(path), "remote": remote}

    @app.get("/api/entry_cards")
    async def entry_cards(date: str = ""):
        """Cards saved for a date (default today) — the pre-trade record."""
        import json

        from src.config import settings as _s

        day = date or datetime.now(ET).date().isoformat()
        path = Path(_s.entry_cards_dir) / f"entry_cards_{day}.jsonl"
        out = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return {"date": day, "cards": out[-50:]}

    @app.get("/api/prefs")
    async def get_prefs(symbol: str = ""):
        """Per-ticker UI prefs (layout, panes, panel set) stored SERVER-side.

        localStorage is keyed by origin, and the origin includes the port. The
        launcher derives a deterministic port per window but steps to the next
        free one when it is busy, so a reopen could land on a new origin and
        silently show an empty store (the user's layout "not saving"). Keeping a
        copy on disk by symbol makes the layout independent of the port.
        """
        import json

        from src.config import settings as _s

        sym = (symbol or app.state.symbol).upper()
        path = Path(_s.web_prefs_dir) / f"{sym}.json"
        if not path.exists():
            return {"symbol": sym, "prefs": {}}
        try:
            return {"symbol": sym, "prefs": json.loads(path.read_text(encoding="utf-8"))}
        except Exception:  # noqa: BLE001
            return {"symbol": sym, "prefs": {}, "error": "unreadable prefs file"}

    @app.post("/api/backfill")
    async def backfill(request: Request):
        """Backfill the missed AGGREGATE ladder + NDF/premiums (GEX panel button).

        Runs `scripts/gex_backfill.py --merge`, which drops stale frames, keeps
        the live 5 s rows and adds the vendor's per-minute ladder + NDF where a
        minute is missing. The 0DTE/week EXPIRY MATRIX cannot be repaired this
        way: the vendor has no history endpoint for it (the MCP heatmap tools
        accept only a ticker), so those frames are collector-only from now on.
        """
        import asyncio as _asyncio
        import subprocess
        import sys

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body or {}
        try:
            days = max(1, min(int(body.get("days") or 3), 10))
        except (TypeError, ValueError):
            days = 3
        cur = getattr(app.state, "backfill", None) or {}
        if cur.get("running"):
            return {"ok": False, "error": "a backfill is already running", "job": cur}

        sym = app.state.symbol.upper()
        app.state.backfill = {
            "running": True, "symbol": sym, "days": days,
            "started": datetime.now(ET).isoformat(timespec="seconds"),
        }

        def _run() -> dict:
            try:
                proc = subprocess.run(
                    [sys.executable, "scripts/gex_backfill.py", "--symbols", sym,
                     "--days", str(days), "--merge"],
                    capture_output=True, text=True, timeout=600, cwd=str(ROOT))
            except Exception as exc:  # noqa: BLE001
                return {"running": False, "symbol": sym, "days": days,
                        "ok": False, "output": str(exc)[:300]}
            out = ((proc.stdout or "") + (proc.stderr or "")).strip()
            return {"running": False, "symbol": sym, "days": days,
                    "ok": proc.returncode == 0, "output": out[-900:],
                    "finished": datetime.now(ET).isoformat(timespec="seconds")}

        async def _job() -> None:
            result = await _asyncio.to_thread(_run)
            app.state.backfill = result

        _asyncio.create_task(_job())
        return {"ok": True, "started": True, "symbol": sym, "days": days}

    @app.get("/api/backfill")
    async def backfill_status():
        """Status of the last/current history backfill (polled by the panel)."""
        return getattr(app.state, "backfill", None) or {"running": False}

    @app.post("/api/prefs")
    async def put_prefs(request: Request):
        """Merge the client's preference map for one symbol (whole-map replace)."""
        import json
        import os

        from src.config import settings as _s

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body or {}
        sym = str(body.get("symbol") or app.state.symbol).upper()
        prefs = body.get("prefs")
        if not isinstance(prefs, dict):
            return {"ok": False, "error": "prefs must be an object"}
        folder = Path(_s.web_prefs_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{sym}.json"
            # MERGE by default: the client always posts its whole map, so a merge
            # is equivalent for it, while a partial post (a test, a future caller)
            # can no longer wipe the user's layout. `replace: true` opts out.
            current: dict = {}
            if path.exists() and not body.get("replace"):
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    current = {}
            current.update(prefs)
            path.write_text(json.dumps(current, indent=0), encoding="utf-8")
            os.chmod(path, 0o600)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:160]}
        return {"ok": True, "symbol": sym, "keys": len(current)}

    @app.post("/api/detach")
    async def detach(request: Request):
        """Open a separate window with only the named panels (a grouped view).

        The new window points at THIS server with `?only=<ids>` (see `initDetached`
        in app.js), so it live-updates from the same feed with its own layout.
        """
        import subprocess

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        panels = [str(p) for p in ((body or {}).get("panels") or []) if p]
        if not panels:
            return {"error": "no panels selected"}
        try:
            from src.runner.main import _system_python

            py = _system_python()
        except Exception:  # noqa: BLE001
            py = None
        if not py:
            return {"error": "no GTK3+WebKit2 python found"}
        root = Path(__file__).resolve().parents[2]
        sym = ((body or {}).get("symbol") or app.state.symbol).upper()
        url = (f"{str(request.base_url).rstrip('/')}"
               f"/?symbol={sym}&only={','.join(panels)}")
        try:
            subprocess.Popen(
                [py, str(root / "scripts" / "context_web_window.py"),
                 "--url", url,
                 "--title", str((body or {}).get("title") or f"Live Context · {sym} · detached")])
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc)[:160]}
        return {"ok": True, "panels": panels}

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app


# uvicorn entry point; the launcher passes symbol/cadence via env (see above).
app = create_app()
