"""Replay data source: list sessions and serve frames/bars for a date.

Local GEX archives are preferred (fast, offline). When a date wasn't collected,
the aggregate ladder is pulled once from the vendor's history endpoint and
shaped like an archive day. The per-expiry (0dte/week) matrix has no vendor
history, so those scopes are local-only.
"""

from __future__ import annotations

import glob
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.data.ladder_history import (
    MIN_USABLE_FRAMES,
    _session_view,
    build_expiry_history,
    build_ladder_history,
)

ET = ZoneInfo("America/New_York")
ARCHIVE = Path("data")


def list_dates(symbol: str) -> list[str]:
    """Dates that can be replayed: local archives plus vendor sessions."""
    sym = symbol.upper()
    dates = {Path(p).stem.rsplit("_", 1)[-1]
             for p in glob.glob(f"data/gex_archive_{sym}_*.jsonl")}
    dates |= set(_vendor_sessions(sym))
    return sorted(dates, reverse=True)


def _vendor_sessions(symbol: str) -> list[str]:
    try:
        import httpx

        from src.config import settings

        if not settings.gexfocus_api_key:
            return []
        url = f"{settings.gexfocus_base_url.rstrip('/')}/trading/history/greeks/gex/sessions"
        r = httpx.get(url, params={"ticker": symbol.lower()},
                      headers={"x-api-key": settings.gexfocus_api_key}, timeout=10)
        if r.status_code != 200:
            return []
        return [s["session_date"] for s in r.json().get("sessions", [])]
    except Exception:
        return []


def _vendor_frames(symbol: str, date: str) -> list[dict]:
    """Aggregate ladder frames for a date from the vendor history endpoint."""
    try:
        import httpx

        from scripts.gex_backfill import build_frames
        from src.config import settings

        if not settings.gexfocus_api_key:
            return []
        r = httpx.get(f"{settings.gexfocus_base_url.rstrip('/')}/trading/history/greeks/gex",
                      params={"ticker": symbol.lower(), "date": date, "every": 1,
                              "limit": 2000, "summary": "false"},
                      headers={"x-api-key": settings.gexfocus_api_key}, timeout=20)
        if r.status_code != 200:
            return []
        out = []
        for f in build_frames(r.json()):
            try:
                et = datetime.fromisoformat(str(f["ts"]))
            except ValueError:
                continue
            if et.tzinfo is None:
                et = et.replace(tzinfo=ET)
            et = et.astimezone(ET)
            minutes = et.hour * 60 + et.minute
            if not (9 * 60 + 30 <= minutes < 16 * 60):
                continue
            out.append({"t": et.strftime("%H:%M"), "spot": f.get("price"),
                        "ladder": [[b["strike"], b["total"]] for b in f["ladder"]],
                        "net": f.get("net_gex"),
                        "source_ts": et.isoformat(timespec="seconds")})
        return out
    except Exception:
        return []


def frames_for(symbol: str, date: str, scope: str = "aggregate", limit: int = 480) -> dict:
    """Frames for one session/scope, local first then vendor (aggregate only)."""
    sym = symbol.upper()
    if scope and scope != "aggregate":
        from src.config import settings

        return build_expiry_history(settings.gexfocus_weekly_cache, sym, scope=scope,
                                    date=date, limit=limit)
    local = build_ladder_history(sym, date=date, limit=limit)
    if local.get("frames"):
        return local
    frames = _vendor_frames(sym, date)
    if len(frames) < MIN_USABLE_FRAMES:
        return {"symbol": sym, "date": date, "frames": [], "max_abs": 0.0,
                "strike_min": None, "strike_max": None, "source": "vendor-history"}
    out = _session_view(sym, date, frames, limit)
    out["source"] = "vendor-history"
    return out


_STEP = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}


def _spot_candles(samples: list[tuple[str, float]], interval: str) -> list[dict]:
    """[(iso_et, spot)] -> OHLC candles bucketed by interval (no volume)."""
    from src.web.dashboard import et_naive_to_epoch

    step = _STEP.get(interval, 5)
    buckets: dict[str, list[float]] = {}
    for iso, px in samples:
        try:
            et = datetime.fromisoformat(str(iso))
        except ValueError:
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=ET)
        et = et.astimezone(ET)
        minute = (et.hour * 60 + et.minute) // step * step
        key = et.replace(hour=minute // 60, minute=minute % 60, second=0,
                         microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")
        cur = buckets.get(key)
        if cur is None:
            buckets[key] = [px, px, px, px]
        else:
            cur[1] = max(cur[1], px)
            cur[2] = min(cur[2], px)
            cur[3] = px
    out = [{"time": et_naive_to_epoch(k), "open": v[0], "high": v[1],
            "low": v[2], "close": v[3]} for k, v in buckets.items()]
    out.sort(key=lambda b: b["time"])
    return out


def _webull_bars(symbol: str, date: str, interval: str) -> list[dict]:
    """Real OHLCV minute bars for a past date (stocks/ETFs) via Webull."""
    from src.data.webull import get_webull
    from src.web.dashboard import et_naive_to_epoch

    df = get_webull().get_range(symbol, date, date, interval)
    if df.empty:
        return []
    opens = df["open"].astype(float).tolist()
    highs = df["high"].astype(float).tolist()
    lows = df["low"].astype(float).tolist()
    closes = df["close"].astype(float).tolist()
    vols = df["volume"].astype(float).tolist() if "volume" in df.columns else None
    out = []
    for i, ts in enumerate(df.index.tolist()):
        try:
            rec = {"time": et_naive_to_epoch(str(ts)), "open": opens[i],
                   "high": highs[i], "low": lows[i], "close": closes[i]}
            if vols is not None:
                rec["volume"] = int(vols[i])
            out.append(rec)
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda b: b["time"])
    return out


_BAR_CACHE: dict = {}


def _yahoo_bars(symbol: str, date: str, interval: str) -> list[dict]:
    """Real OHLCV candles for an INDEX ticker (SPX→^GSPC …) for a past date.

    Index tickers have no local OHLCV archive, and the vendor's GEX history is
    only one snapshot/minute, so 1m candles built from it collapse to flat dots
    (open=high=low=close). Yahoo serves genuine 1m/5m bars for recent sessions.
    """
    from src.data.bars import yahoo_symbol
    from src.web.dashboard import et_naive_to_epoch

    alias = yahoo_symbol(symbol)
    if not alias:
        return []
    key = (alias, date, interval)
    if key in _BAR_CACHE:
        return _BAR_CACHE[key]
    rows: list[dict] = []
    try:
        import pandas as pd
        import yfinance as yf

        end = (pd.Timestamp(date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        df = yf.download(alias, start=date, end=end, interval=interval,
                         progress=False, auto_adjust=False, threads=False)
    except Exception:
        df = None
    if df is not None and len(df):
        if getattr(df.columns, "nlevels", 1) > 1:
            df.columns = df.columns.get_level_values(0)
        for ts, r in df.iterrows():
            try:
                rows.append({"time": et_naive_to_epoch(str(ts)),
                             "open": float(r["Open"]), "high": float(r["High"]),
                             "low": float(r["Low"]), "close": float(r["Close"]),
                             "volume": int(r.get("Volume", 0) or 0)})
            except (TypeError, ValueError):
                continue
    rows.sort(key=lambda b: b["time"])
    _BAR_CACHE[key] = rows
    return rows


def bars_for(symbol: str, date: str, interval: str = "5m") -> dict:
    """Chart candles for a session, in the same shape as /api/bars.

    Same source as the live context chart: Webull OHLCV for the date (stocks and
    ETFs). Indexes (SPX/NDX) and any Webull failure fall back to candles built
    from the archive/vendor spot samples (price-only).
    """
    from src.data.bars import yahoo_symbol
    from src.data.gex_candles import candles_from_archive

    sym = symbol.upper()
    if yahoo_symbol(sym) is None:
        try:
            rows = _webull_bars(sym, date, interval)
            if rows:
                return {"symbol": sym, "session": date, "interval": interval,
                        "bars": rows, "source": "webull"}
        except Exception:
            pass
    else:
        # An index: prefer the iTick backfill store (1-minute, ≥30d deep), then
        # Yahoo's real OHLCV (the archive fallback below is only 1/min).
        from src.data.itick import index_bars

        itk = index_bars(sym, date, interval)
        if itk:
            return {"symbol": sym, "session": date, "interval": interval,
                    "bars": [{"time": b["time"], "open": b["open"], "high": b["high"],
                              "low": b["low"], "close": b["close"],
                              "volume": b.get("volume", 0)} for b in itk],
                    "source": "itick"}
        rows = _yahoo_bars(sym, date, interval)
        if rows:
            return {"symbol": sym, "session": date, "interval": interval,
                    "bars": rows, "source": "yahoo"}
    built = candles_from_archive(sym, interval, date=date)
    if built and built["bars"].get(sym):
        samples = [(ts, c) for ts, _o, _h, _l, c in built["bars"][sym]]
        return {"symbol": sym, "session": date, "interval": interval,
                "bars": _spot_candles(samples, interval),
                "note": "price samples (no volume)"}
    frames = frames_for(sym, date, "aggregate").get("frames") or []
    samples = [(f.get("source_ts"), f.get("spot")) for f in frames
               if f.get("spot") is not None and f.get("source_ts")]
    if samples:
        return {"symbol": sym, "session": date, "interval": interval,
                "bars": _spot_candles(samples, interval),
                "note": "vendor spots (no volume)"}
    return {"symbol": sym, "session": date, "interval": interval, "bars": [],
            "error": "no bars for this date"}


def dex_for(symbol: str, date: str) -> dict:
    """Delta-exposure (DEX) levels for a session, from vendor greeks history.

    Uses the last snapshot of the day and reports the largest +/- delta strikes
    and the net. Per-strike DEX is aggregate (all expiries), like the GEX map.
    """
    try:
        import httpx

        from src.config import settings

        if not settings.gexfocus_api_key:
            return {"available": False, "reason": "no api key"}
        url = f"{settings.gexfocus_base_url.rstrip('/')}/trading/history/greeks/delta"
        r = httpx.get(url, params={"ticker": symbol.lower(), "date": date,
                                   "every": 1, "limit": 2000, "summary": "false"},
                      headers={"x-api-key": settings.gexfocus_api_key}, timeout=20)
        if r.status_code != 200:
            return {"available": False, "reason": f"HTTP {r.status_code}"}
        data = r.json().get("data") or []
        if not data:
            return {"available": False, "reason": "no delta history"}
        last = data[-1]
        pairs = [(float(b["strike"]), float(b["total"]))
                 for b in (last.get("bars") or [])
                 if isinstance(b.get("strike"), int | float)
                 and isinstance(b.get("total"), int | float)]
        pos = sorted([p for p in pairs if p[1] > 0], key=lambda x: -x[1])[:5]
        neg = sorted([p for p in pairs if p[1] < 0], key=lambda x: x[1])[:5]
        return {"available": True, "as_of": last.get("ts_iso"),
                "spot": last.get("spot"),
                "unit": "vendor delta units (raw; shown /1e6)",
                "top_positive": [{"strike": s, "value": v} for s, v in pos],
                "top_negative": [{"strike": s, "value": v} for s, v in neg],
                "net": sum(v for _, v in pairs)}
    except Exception as exc:
        return {"available": False, "reason": str(exc)[:120]}


# ── per-strike greek exposure ladders for the replay switcher ──────────────
_GREEK_CACHE: dict[tuple[str, str, str], dict] = {}
_GREEK_UNITS = {
    "delta": "delta exposure (vendor raw)",
    "vanna": "vanna exposure (vendor raw)",
    "charm": "charm exposure (vendor raw)",
}


def greeks_for(symbol: str, date: str, greek: str) -> dict:
    """Per-minute per-strike exposure ladder for one greek (delta/vanna/charm).

    The live window's GEX|DEX|VANNA|CHARM switcher reads /greeks/last; replay
    has no live feed, so the same ladder comes from the vendor's
    /trading/history/greeks/{greek} (one snapshot per minute, all expiries).
    Each frame carries the NET exposure per strike ([[strike, total], ...]) —
    the same `total` the live switcher plots. Cached per (symbol, date, greek).
    """
    sym = symbol.upper()
    g = greek.lower()
    if g == "dex":
        g = "delta"             # UI label DEX -> vendor greek name delta
    if g not in ("delta", "vanna", "charm"):
        return {"available": False, "symbol": sym, "date": date, "greek": g,
                "reason": "unknown greek"}
    key = (sym, date, g)
    if key in _GREEK_CACHE:
        return _GREEK_CACHE[key]
    out = {"available": False, "symbol": sym, "date": date, "greek": g,
           "frames": []}
    try:
        import httpx

        from src.config import settings

        if not settings.gexfocus_api_key:
            return {**out, "reason": "no api key"}
        url = f"{settings.gexfocus_base_url.rstrip('/')}/trading/history/greeks/{g}"
        r = httpx.get(url, params={"ticker": sym.lower(), "date": date,
                                   "every": 1, "limit": 2000, "summary": "false"},
                      headers={"x-api-key": settings.gexfocus_api_key}, timeout=30)
        if r.status_code != 200:
            return {**out, "reason": f"HTTP {r.status_code}"}
        frames: list[dict] = []
        for snap in (r.json().get("data") or []):
            ts_raw = snap.get("ts_iso") or snap.get("ts")
            if not ts_raw:
                continue
            try:
                et = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if et.tzinfo is None:
                et = et.replace(tzinfo=ET)
            et = et.astimezone(ET)
            minutes = et.hour * 60 + et.minute
            if not (9 * 60 + 30 <= minutes < 16 * 60):
                continue
            bars = []
            for b in snap.get("bars") or []:
                s, t = b.get("strike"), b.get("total")
                if isinstance(s, int | float) and isinstance(t, int | float) and t != 0:
                    bars.append([float(s), float(t)])
            if not bars:
                continue
            frames.append({"t": et.strftime("%H:%M"), "time": int(et.timestamp()),
                           "spot": snap.get("spot"), "net": snap.get("net_exposure"),
                           "max_strike": snap.get("max_strike"), "bars": bars})
        if not frames:
            return {**out, "reason": "no history rows"}
        out = {**out, "available": True, "unit": _GREEK_UNITS[g],
               "as_of": frames[-1]["t"], "frames": frames}
    except Exception as exc:  # noqa: BLE001
        return {**out, "reason": str(exc)[:120]}
    if len(_GREEK_CACHE) > 24:
        _GREEK_CACHE.clear()
    _GREEK_CACHE[key] = out
    return out
