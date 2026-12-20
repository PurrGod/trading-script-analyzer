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
import math
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from zoneinfo import ZoneInfo

from src.ai.briefing import summarize_market
from src.config import settings
from src.data.brief_state import BriefState, save_brief_state
from src.data.calendar import fetch_events, fetch_events_exact, has_event_today, merge_events
from src.data.news import fetch_headlines

C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "red": "\033[91m", "yellow": "\033[93m",
    "cyan": "\033[96m", "grey": "\033[90m", "white": "\033[97m",
}

# Breadth / risk-appetite internals — a quick cross-asset sentiment read.
BREADTH_TICKERS: list[tuple[str, str, str]] = [
    ("DXY", "DX-Y.NYB", "up"),      # dollar (up = headwind for SPY)
    ("OIL", "CL=F", "up"),          # crude
    ("BONDS", "TLT", "up"),         # long bonds (up = risk-off bid)
    ("XLK", "XLK", "up"),           # tech
    ("XLF", "XLF", "up"),           # financials
    ("XLE", "XLE", "up"),           # energy
    ("XLP", "XLP", "up"),           # consumer staples (defensive)
    ("XLU", "XLU", "up"),           # utilities (defensive)
    ("IWM", "IWM", "up"),           # small caps (risk appetite)
    ("HYG", "HYG", "up"),           # high-yield credit (risk appetite)
]

# Yield-curve tickers for context; fetched alongside the other internals.
YIELD_TICKERS: list[tuple[str, str]] = [
    ("13W", "^IRX"),                # 13-week T-bill proxy (not the 2Y yield)
    ("30Y", "^TYX"),                # 30-year yield
]


# ---------------------------------------------------------------------------
# Market context
# ---------------------------------------------------------------------------


def _yf_ticker(symbol: str):
    """yfinance ticker with our index aliases applied (SPX -> ^GSPC).

    ``yf.Ticker("SPX")`` logs "possibly delisted; no price data found" on every
    refresh and returns nothing, so SPX premarket range / prior day / overnight
    context was silently always empty.
    """
    import yfinance as yf

    from src.data.bars import yahoo_symbol

    return yf.Ticker(yahoo_symbol(symbol) or symbol)


def _pct_change(ticker: str, period: str = "5d", interval: str = "1d"):
    """Return (last, prev, pct) for a ticker, or (None, None, None)."""
    try:
        h = _yf_ticker(ticker).history(period=period, interval=interval)
        if len(h) == 0:
            return None, None, None
        last = float(h["Close"].iloc[-1])
        prev = float(h["Close"].iloc[-2]) if len(h) >= 2 else last
        return last, prev, ((last / prev - 1) * 100) if prev else 0.0
    except Exception:
        return None, None, None


def gather_market(symbol: str = "SPY") -> dict[str, dict]:
    """Pull futures/VIX/yields + SPY prior levels, pre-market range, and breadth.

    Ticker fetches run concurrently so adding ~10 breadth tickers doesn't
    noticeably slow the brief.
    """
    import yfinance as yf

    out: dict[str, dict] = {}

    # ── Index-level instruments (sequential-ish but cheap) ──
    for name, tk in [("ES", "ES=F"), ("NQ", "NQ=F"), ("VIX", "^VIX"), ("TNX", "^TNX")]:
        last, prev, pct = _pct_change(tk)
        if last is not None:
            out[name] = {"last": last, "chg_pct": pct}

    # ── Yield context: 13-week bill proxy + 30-year Treasury ──
    for name, tk in YIELD_TICKERS:
        last, prev, pct = _pct_change(tk)
        if last is not None:
            out[name] = {"last": last, "chg_pct": pct}

    # ── Derived yield-curve shape ──
    t13w = out.get("13W", {}).get("last")
    t10y = out.get("TNX", {}).get("last")
    t30y = out.get("30Y", {}).get("last")
    if t13w and t10y:
        spread = t10y - t13w
        if spread < -0.10:
            out["yield_curve"] = f"10Y below 13W ({spread:+.2f}%)"
        elif spread < 0.10:
            out["yield_curve"] = f"10Y–13W near flat ({spread:+.2f}%)"
        else:
            out["yield_curve"] = f"10Y above 13W ({spread:+.2f}%)"
        if t30y and t30y < t10y:
            out["yield_curve"] += f"; 30Y below 10Y ({t30y - t10y:+.2f}%)"

    # ── VIX term structure (VIX9D vs VIX vs VIX3M) ──
    try:
        vix9d_last, _, _ = _pct_change("^VIX9D")
        vix3m_last, _, _ = _pct_change("^VIX3M")
        vix_now = out.get("VIX", {}).get("last")
        if vix_now and vix9d_last and vix3m_last:
            if vix9d_last > vix_now > vix3m_last:
                out["vix_structure"] = "backwardation (near-term stress)"
            elif vix3m_last > vix_now > vix9d_last:
                out["vix_structure"] = "contango (calm)"
            else:
                out["vix_structure"] = "mixed"
    except Exception:
        pass

    # ── SPY prior-day levels + pre-market range ──
    try:
        prior = _last_completed_session(symbol, yf)
        if prior:
            out["prior"] = prior
    except Exception:
        pass

    try:
        pm = _yf_ticker(symbol).history(period="1d", interval="1m", prepost=True)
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

    # ── Prior-session volume profile (POC / VAH / VAL) ──
    try:
        prior_day = _prior_session_profile(symbol, yf)
        if prior_day:
            out["prior_vp"] = prior_day
    except Exception:
        pass

    # ── Overnight (globex) high/low ──
    try:
        on = _overnight_range(symbol, yf)
        if on:
            out["overnight"] = on
    except Exception:
        pass

    # ── Breadth / cross-asset internals (concurrent) ──
    breadth: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {
            name: pool.submit(_pct_change, tk)
            for name, tk, _ in BREADTH_TICKERS
        }
        for name, fut in futures.items():
            try:
                last, prev, pct = fut.result(timeout=15)
                if last is not None:
                    breadth[name] = {"last": last, "chg_pct": pct}
            except Exception:
                continue
    if breadth:
        out["breadth"] = breadth

    return out


def _today_et() -> date:
    """Current calendar date in US/Eastern — the session date we anchor to."""
    return datetime.now(ZoneInfo("America/New_York")).date()


def _last_completed_session(symbol: str, yf) -> dict | None:
    """Prior *completed* session's H/L/C.

    yfinance happily returns a partial daily bar for the current (in-progress)
    session, so positional indexing like ``iloc[-2]`` silently lands on the
    day before the real prior session during pre-market runs. Anchor on the
    date instead: drop every bar whose date is today or later, then take the
    most recent remaining one.
    """
    h = _yf_ticker(symbol).history(period="10d", interval="1d")
    if not len(h):
        return None
    completed = h[h.index.normalize().date < _today_et()]
    if not len(completed):
        return None
    row = completed.iloc[-1]
    return {
        "h": float(row["High"]),
        "l": float(row["Low"]),
        "c": float(row["Close"]),
    }


def _prior_completed_day(symbol: str, yf) -> date | None:
    """Calendar date of the prior completed session (matches _last_completed_session)."""
    h = _yf_ticker(symbol).history(period="10d", interval="1d")
    if not len(h):
        return None
    completed = h[h.index.normalize().date < _today_et()]
    if not len(completed):
        return None
    return completed.index[-1].date()


# Prior-session volume profile is static for the whole session, while the
# context refresh calls gather_market as often as every 60 s per window. Cache
# by (symbol, prior day) so one window does not re-read a 47 MB CSV / refetch
# yfinance on every refresh. Negative results use a shorter TTL to retry a
# transient data-source failure.
_PRIOR_PROFILE_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}
_PROFILE_POSITIVE_TTL = 6 * 3600.0
_PROFILE_NEGATIVE_TTL = 300.0


def _prior_session_profile(symbol: str, yf) -> dict | None:
    """Prior RTH session's volume profile (POC / VAH / VAL).

    Reads the local Databento CSV when it actually covers the prior session,
    else falls back to yfinance's recent 1-min bars. Cached per session so the
    minute-by-minute refresh does not reload a multi-year CSV.
    """
    from src.engine.volume_profile import build_volume_profile

    # Profile must be the SAME session as the prior H/L/C. A local file that
    # ends weeks earlier must never stand in for it (it did: a file ending
    # 2026-10-02 supplied the "prior" POC on 2026-11-12).
    prior_day = _prior_completed_day(symbol, yf)
    if prior_day is None:
        return None

    key = (str(symbol).upper(), prior_day.isoformat())
    cached = _PRIOR_PROFILE_CACHE.get(key)
    if cached is not None:
        cached_at, cached_value = cached
        ttl = (_PROFILE_POSITIVE_TTL if cached_value is not None
               else _PROFILE_NEGATIVE_TTL)
        if time.monotonic() - cached_at < ttl:
            return cached_value

    df = None
    try:
        from src.data.databento import available, date_bounds, load_databento

        # Deep history first, then the older file; only parse a file whose
        # date bounds actually include the prior session.
        for path in ("data/equs-mini-3yr", "data/equs-mini"):
            if not available(path):
                continue
            first_day, last_day = date_bounds(path)
            if not (first_day and last_day and first_day <= prior_day <= last_day):
                continue
            full = load_databento(path, symbol=symbol)
            if not full.empty:
                completed = full[full.index.normalize().date < _today_et()]
                df = completed.loc[completed.index.normalize().date == prior_day]
                if df is not None and not df.empty:
                    break
    except Exception:
        df = None

    if df is None or df.empty:
        try:
            h = _yf_ticker(symbol).history(period="5d", interval="1m")
            if len(h):
                completed = h[h.index.normalize().date < _today_et()]
                df = completed.loc[completed.index.normalize().date == prior_day]
        except Exception:
            _PRIOR_PROFILE_CACHE[key] = (time.monotonic(), None)
            return None

    if df is None or df.empty or "volume" not in df.columns:
        _PRIOR_PROFILE_CACHE[key] = (time.monotonic(), None)
        return None
    try:
        vp = build_volume_profile(df)
        result = {"poc": float(vp.poc), "vah": float(vp.vah), "val": float(vp.val)}
    except Exception:
        _PRIOR_PROFILE_CACHE[key] = (time.monotonic(), None)
        return None
    _PRIOR_PROFILE_CACHE[key] = (time.monotonic(), result)
    return result


def _overnight_range(symbol: str, yf) -> dict | None:
    """Overnight (pre-market) high/low from 1-min data with prepost=True."""
    try:
        pm = _yf_ticker(symbol).history(period="1d", interval="1m", prepost=True)
        if not len(pm):
            return None
        today = pm.index[-1].date()
        todays = pm[pm.index.date == today]
        if not len(todays):
            return None
        return {"high": float(todays["High"].max()), "low": float(todays["Low"].min())}
    except Exception:
        return None


def classify_gap(market: dict[str, dict]) -> tuple[str, str]:
    """Classify the pre-market gap into a tradeable character.

    Returns (kind, note):
      breakout_up   — gapping above the prior high (continuation fuel)
      breakout_down — gapping below the prior low
      into_wall     — gapping into the prior POC/VAH/VAL (expect absorption)
      inside        — premarket price remains inside the prior range
    """
    pm = market.get("premarket", {})
    prior = market.get("prior", {})
    vp = market.get("prior_vp", {})
    if not pm or not prior.get("c"):
        return "", ""

    last = pm["last"]
    ph = prior.get("h", 0.0)
    pl = prior.get("l", 0.0)

    if ph and last > ph:
        return "breakout_up", f"premarket price above prior high {ph:.2f} — location only"
    if pl and last < pl:
        return "breakout_down", f"premarket price below prior low {pl:.2f} — location only"
    if vp:
        poc, vah, val = vp.get("poc", 0), vp.get("vah", 0), vp.get("val", 0)
        for label, level in (("POC", poc), ("VAH", vah), ("VAL", val)):
            if level and abs(last - level) / level * 100 < 0.15:
                return (
                    "into_wall",
                    f"premarket price within 0.15% of prior {label} {level:.2f} — watch reaction",
                )
    return "inside", "premarket price is inside the prior range — direction unresolved"


def breadth_read(market: dict[str, dict]) -> tuple[str, int]:
    """Summarize the cross-asset breadth into (label, signed_score).

    Score > 0 = risk-on appetite, < 0 = risk-off. We count how many of the
    breadth instruments agree with the risk-on direction (tech/financials/
    energy/small-caps/credit up, bonds/dollar down).
    """
    b = market.get("breadth", {})
    if not b:
        return "", 0

    # direction each instrument "should" move on a risk-on day
    risk_on_dir = {
        "XLK": +1, "XLF": +1, "XLE": +1, "IWM": +1, "HYG": +1,
        "XLP": -1, "XLU": -1,  # defensives: up = risk-off
        "BONDS": -1, "DXY": -1, "OIL": +1,
    }
    score = 0
    counted = 0
    for name, d in b.items():
        want = risk_on_dir.get(name)
        if want is None or d.get("chg_pct") is None:
            continue
        counted += 1
        if (d["chg_pct"] >= 0 and want > 0) or (d["chg_pct"] < 0 and want < 0):
            score += 1
    if not counted:
        return "", 0
    up = score
    label = (f"{up}/{counted} balanced" if up * 2 == counted
             else f"{up}/{counted} risk-on")
    # signed score centered on half
    signed = score - counted / 2
    return label, int(round(signed))


RISK_GAP_PCT = 0.25  # Nasdaq gap needed to call the tape risk-ON / risk-OFF


def market_risk(market: dict[str, dict]) -> tuple[str, str]:
    """Premarket risk backdrop; label mixed when futures contradict the gap.

    Primary read is QQQ's gap vs prior close (premarket when available).
    Falls back to NQ futures only if QQQ is missing. A strong move in both
    futures against the QQQ gap means the index move is not broad-market
    confirmation. VIX remains a separate volatility qualifier.
    """
    phase = market.get("brief_phase")
    if phase and phase != "pre-open":
        return "mixed", (
            f"{phase} report; displayed QQQ gap is frozen pre-open data, "
            "not a synchronized current-market risk read"
        )
    qqq = (market.get("index_gap") or {}).get("QQQ", {}).get("gap_pct")
    if qqq is not None:
        basis = f"QQQ gap {qqq:+.2f}%"
    else:
        qqq = market.get("NQ", {}).get("chg_pct")
        if qqq is None:
            return "mixed", "no Nasdaq data"
        basis = f"NQ futures {qqq:+.2f}%"
    es = market.get("ES", {}).get("chg_pct")
    nq = market.get("NQ", {}).get("chg_pct")
    if abs(qqq) >= RISK_GAP_PCT and es is not None and nq is not None:
        if (qqq < 0 and es >= 0 and nq >= 0) or (qqq > 0 and es <= 0 and nq <= 0):
            return "mixed", f"{basis}; ES/NQ {es:+.2f}%/{nq:+.2f}% conflict"
    if qqq >= RISK_GAP_PCT:
        return "risk-ON", basis
    if qqq <= -RISK_GAP_PCT:
        return "risk-OFF", basis
    return "mixed", basis


def rotation_read(market: dict[str, dict]) -> dict:
    """Detect sector rotation across three regimes.

    1. Defensive - tech selling, staples/utilities/bonds bid.
    2. Energy/inflation - energy and/or oil bid, regardless of tech.
    3. Risk-on - tech bid, defensives offered.

    Returns a dict describing the rotation. Never raises; empty when breadth
    data is missing.
    """
    b = market.get("breadth", {})
    if not b:
        return {}

    def pct(name):
        d = b.get(name) or {}
        return d.get("chg_pct")

    xlk = pct("XLK")
    xlp = pct("XLP")
    xlu = pct("XLU")
    xle = pct("XLE")
    oil = pct("OIL")
    tlt = pct("BONDS")
    hyg = pct("HYG")
    iwm = pct("IWM")
    vix = (market.get("VIX") or {}).get("chg_pct")

    defensives_up = [n for n, v in (("XLP", xlp), ("XLU", xlu), ("TLT", tlt))
                     if v is not None and v > 0.5]
    defensives_down = [n for n, v in (("XLP", xlp), ("XLU", xlu), ("TLT", tlt))
                       if v is not None and v < -0.5]

    state = "none"
    note = ""

    # Energy / inflation rotation - independent of tech direction.
    # Checked FIRST: oil leading is the dominant signal when it fires.
    energy_bid = (xle is not None and xle > 0.5) or (oil is not None and oil > 1.0)
    if energy_bid and (xlk is None or xlk < 1.0):
        state = "energy"
        bits = []
        if oil is not None and oil > 1.0:
            bits.append(f"OIL {oil:+.2f}%")
        if xle is not None and xle > 0.5:
            bits.append(f"XLE {xle:+.2f}%")
        note = f"Energy/inflation rotation - {' and '.join(bits)} bid"
    elif xlk is not None and xlk < -1.0 and len(defensives_up) >= 2:
        state = "defensive"
        note = (f"Tech {xlk:+.2f}% with {', '.join(defensives_up)} bid - "
                "defensive rotation in progress")
    elif xlk is not None and xlk > 1.0 and len(defensives_down) >= 2:
        state = "risk_on"
        note = (f"Tech {xlk:+.2f}% with {', '.join(defensives_down)} offered - "
                "money rotating back to growth")
    elif xlk is not None and xlk < -0.5 and len(defensives_up) >= 1:
        state = "early_defensive"
        note = (f"Tech softening {xlk:+.2f}% with {', '.join(defensives_up)} "
                "firming - watch for rotation")
    elif xlk is not None and xlk > 0.5 and len(defensives_down) >= 1:
        state = "early_risk_on"
        note = (f"Tech firming {xlk:+.2f}% with {', '.join(defensives_down)} "
                "softening - rotation may be reversing")

    if not note:
        return {}

    context = []
    for label, val in (("VIX", vix), ("OIL", oil), ("XLK", xlk),
                       ("HYG", hyg), ("IWM", iwm)):
        if val is not None:
            context.append(f"{label} {val:+.2f}%")

    return {
        "state": state,
        "note": note,
        "context": " | ".join(context),
        "xlk": xlk, "xlp": xlp, "xlu": xlu, "xle": xle, "tlt": tlt, "oil": oil,
    }


def flow_ranking(market: dict[str, dict]) -> dict:
    """Rank sectors by move so the strongest and weakest are obvious."""
    b = market.get("breadth", {})
    if not b:
        return {}
    # Require a FINITE number: a NaN chg_pct (a symbol with no prior close)
    # passed the old `is not None` test and later broke JSON serialisation of
    # the whole /api/state payload.
    rows = [(name, d.get("chg_pct")) for name, d in b.items()
            if isinstance(d, dict) and isinstance(d.get("chg_pct"), (int, float))
            and math.isfinite(d["chg_pct"])]
    if not rows:
        return {}
    rows.sort(key=lambda r: r[1], reverse=True)
    return {"in": rows[:3], "out": rows[-3:][::-1]}


def rotation_vehicles(state: str) -> list[str]:
    """Candidate vehicles for a detected rotation. Descriptive, not advice."""
    if state in ("defensive", "early_defensive"):
        return [
            "Staples ETF XLP (diversified, lower gamma)",
            "Utilities ETF XLU (rate-sensitive - watch yields)",
            "Single names inside XLP with liquid options (e.g. WMT, COST, PG)",
            "Long bonds TLT (no options theta, smaller % moves)",
        ]
    if state == "energy":
        return [
            "Energy ETF XLE (diversified, liquid options)",
            "Single names with liquid options (XOM, CVX, OXY, SLB)",
            "Crude proxy USO (no single-name risk)",
            "Note: oil (CL=F) LEADS XLE - watch it first",
        ]
    if state in ("risk_on", "early_risk_on"):
        return [
            "Tech ETFs XLK / QQQ (the rotation source unwinding)",
            "Small caps IWM (higher beta on risk-on)",
            "High-yield credit HYG (risk appetite proxy)",
        ]
    return []


def build_state(
    market: dict[str, dict],
    events: list[dict[str, str]],
    ai_summary: str = "",
    calendar_status: dict | None = None,
) -> BriefState:
    """Assemble the structured day state from gathered context."""
    es = market.get("ES", {}).get("chg_pct", 0.0)
    nq = market.get("NQ", {}).get("chg_pct", 0.0)
    vix = market.get("VIX", {})
    prior = market.get("prior", {})
    pm = market.get("premarket", {})

    risk, _ = market_risk(market)

    gap_kind, gap_note = classify_gap(market)
    gap_pct = 0.0
    if pm and prior.get("c"):
        gap_pct = (pm["last"] / prior["c"] - 1) * 100
    breadth_label, breadth_score = breadth_read(market)

    if risk == "risk-ON":
        bias = "risk-on backdrop only; this does not imply CALLS"
    elif risk == "risk-OFF":
        bias = "risk-off backdrop only; this does not imply PUTS"
    else:
        bias = "mixed inputs — no directional conclusion"

    read = day_read(market, events, calendar_status)
    day = _today_et().isoformat()

    return BriefState(
        day=day,
        risk=risk,
        bias=bias,
        gap_pct=gap_pct,
        gap_kind=gap_kind,
        gap_note=gap_note,
        es_pct=es,
        nq_pct=nq,
        vix=vix.get("last", 0.0),
        vix_pct=vix.get("chg_pct", 0.0),
        breadth=breadth_label,
        breadth_score=breadth_score,
        event_day=has_event_today(events),
        events=events,
        prior_high=prior.get("h", 0.0),
        prior_low=prior.get("l", 0.0),
        prior_close=prior.get("c", 0.0),
        read=read,
        ai_summary=ai_summary,
    )


def day_read(market: dict[str, dict], events: list[dict[str, str]],
             calendar_status: dict | None = None) -> str:
    """Turn the context into a plain-English day bias."""
    vix = market.get("VIX", {})
    tnx = market.get("TNX", {})

    risk, basis = market_risk(market)

    vix_chg = vix.get("chg_pct", 0.0) if vix else 0.0
    if not vix:
        vix_note = ""
    elif vix_chg >= 5:
        vix_note = f" · FEAR rising (VIX {vix_chg:+.1f}%)"
    elif vix_chg <= -5:
        vix_note = f" · fear easing (VIX {vix_chg:+.1f}%)"
    else:
        vix_note = f" · VIX {vix_chg:+.1f}%"
    vix_str = market.get("vix_structure", "")
    if vix_str:
        vix_note += f" ({vix_str})"

    tnx_note = ""
    if tnx:
        chg = tnx.get("chg_pct", 0)
        tnx_note = (" · yields up" if chg > 0.3 else
                    " · yields down" if chg < -0.3 else " · yields flat")

    curve = market.get("yield_curve", "")
    if curve and "INVERTED" in curve:
        tnx_note += " ⚠ inverted"

    breadth_label, _ = breadth_read(market)
    breadth_note = f" · breadth {breadth_label}" if breadth_label else ""

    gap_kind, _ = classify_gap(market)
    gap_kind_note = {
        "breakout_up": " · gap-through-high",
        "breakout_down": " · gap-through-low",
        "into_wall": " · gap into a wall",
        "inside": " · gap in-range",
    }.get(gap_kind, "")

    if risk == "risk-ON":
        bias = "risk-on backdrop; no option side implied"
    elif risk == "risk-OFF":
        bias = "risk-off backdrop; no option side implied"
    else:
        bias = "mixed — no directional conclusion"

    if has_event_today(events):
        ev = " · ⚠ EVENT DAY"
    elif not events:
        if calendar_status and calendar_status.get("available"):
            ev = " · no qualifying event in returned calendar"
        else:
            ev = " · calendar returned no events (coverage unverified)"
    else:
        ev = " · no day-defining event in returned calendar items"
    return f"{risk} ({basis}){gap_kind_note}{vix_note}{tnx_note}{breadth_note} · {bias}{ev}"


def _event_status(event: dict[str, str], now: datetime | None = None) -> str:
    """Return UPCOMING/RELEASED from the event's ET date/time, not its date alone."""
    now = now or datetime.now(ZoneInfo("America/New_York"))
    try:
        event_day = date.fromisoformat(str(event.get("date", "")))
    except ValueError:
        return "TIME UNKNOWN"
    if event_day < now.date():
        return "RELEASED"
    if event_day > now.date():
        return "UPCOMING"

    raw_time = str(event.get("time", "")).replace(" ET", "").strip()
    try:
        event_time = datetime.strptime(raw_time, "%H:%M").time()
    except ValueError:
        return "TODAY · TIME UNKNOWN"
    return "RELEASED" if event_time <= now.time() else "UPCOMING"


def _bls_official_result(
    event: dict[str, str], headlines: list[dict] | None,
) -> tuple[str, dict] | None:
    """Extract only a small set of explicit results from official BLS RSS text."""
    import re

    name = event.get("name", "").lower()
    for headline in headlines or []:
        if headline.get("source_quality") != "PRIMARY":
            continue
        publisher = (headline.get("source") or headline.get("feed") or "").lower()
        if "bls" not in publisher and "labor statistics" not in publisher:
            continue
        snippet = str(headline.get("summary", ""))
        if "producer price" in name or "ppi" in name:
            match = re.search(
                (r"FINAL DEMAND:\s*SA\s*([+-]?\d+(?:\.\d+)?%)"
                 r"(\(p\))?\s+in\s+([A-Z][a-z]+\s+\d{4})"),
                snippet, re.IGNORECASE,
            )
            if match:
                preliminary = " preliminary" if match.group(2) else ""
                return (f"{match.group(1)}{preliminary} seasonally adjusted "
                        f"({match.group(3)})"), headline
        elif "consumer price" in name or name == "cpi":
            matches = re.findall(
                r"SA\s*([+-]?\d+(?:\.\d+)?%)(?:\(p\))?\s+in\s+([A-Z][a-z]+\s+\d{4})",
                snippet, re.IGNORECASE,
            )
            if matches:
                value, period = matches[-1]
                return f"{value} seasonally adjusted ({period})", headline
        elif "employment situation" in name or "nonfarm" in name:
            match = re.search(
                r"nonfarm payroll employment\s+(increased|decreased)\s+by\s+([\d,]+)",
                snippet, re.IGNORECASE,
            )
            if match:
                sign = "+" if match.group(1).lower() == "increased" else "−"
                return f"{sign}{match.group(2)} jobs", headline
    return None


def _calendar_line(
    event: dict[str, str], now: datetime | None = None,
    headlines: list[dict] | None = None,
) -> str:
    """Render release state and result/consensus, using official BLS only as fallback."""
    status = _event_status(event, now)
    impact = str(event.get("impact", "")).upper()
    name = event.get("name", "Unknown event")
    event_time = event.get("time", "time unknown")
    pieces = [f"[{status}]", event.get("date", "date unknown"),
              f"[{impact}]" if impact else "", name, event_time]
    actual = str(event.get("actual", "")).strip()
    forecast = str(event.get("forecast", "")).strip()
    previous = str(event.get("previous", "")).strip()
    result_source = None
    if not actual or actual in ("—", "-", "N/A"):
        reported = _bls_official_result(event, headlines)
        if reported:
            actual, result_source = reported
    if actual and actual not in ("—", "-", "N/A"):
        source_note = " (official BLS RSS)" if result_source else ""
        pieces.append(f"actual {actual}{source_note}")
        if forecast and forecast not in ("—", "-"):
            pieces.append(f"vs forecast {forecast}")
        if previous and previous not in ("—", "-"):
            pieces.append(f"previous {previous}")
    elif status == "RELEASED":
        pieces.append("ACTUAL NOT PROVIDED BY CALENDAR SOURCE — see linked catalyst reports")
        if forecast and forecast not in ("—", "-"):
            pieces.append(f"forecast {forecast}")
        if previous and previous not in ("—", "-"):
            pieces.append(f"previous {previous}")
    else:
        if forecast and forecast not in ("—", "-"):
            pieces.append(f"forecast {forecast}")
        if previous and previous not in ("—", "-"):
            pieces.append(f"previous {previous}")
    return " ".join(piece for piece in pieces if piece)


def _headline_time(value: str, now: datetime | None = None) -> str:
    """Publication timestamp in ET; unknown timestamps stay explicitly unknown."""
    now = now or datetime.now(ZoneInfo("America/New_York"))
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return "publication time unknown"
        stamp = stamp.astimezone(ZoneInfo("America/New_York"))
    except (ValueError, TypeError, AttributeError):
        return "publication time unknown"
    return stamp.strftime("%H:%M ET" if stamp.date() == now.date() else "%Y-%m-%d %H:%M ET")


def _news_coverage_line(status: dict) -> str:
    """Describe the actual RSS fetch coverage; never equate no results with no news."""
    success = status.get("successful_sources") or []
    failures = status.get("failed_sources") or {}
    if not success and not failures:
        return "Coverage unknown (news fetch status unavailable)."
    fetched = len(success) + len(failures)
    text = (f"Free RSS coverage: {len(success)}/{fetched} feeds responding; "
            f"{status.get('qualified_items', 0)} source-qualified items returned "
            f"({status.get('unverified_excluded', 0)} lower-confidence items omitted). "
            "Polling may lag.")
    if failures:
        text += " Failed: " + ", ".join(sorted(failures)) + "."
    if not status.get("qualified_items"):
        text += " No source-qualified headline found is not evidence that no catalyst exists."
    return text


def _calendar_coverage_line(status: dict) -> str:
    """Disclose live, cached, or unavailable calendar coverage."""
    mode = status.get("mode", "unknown")
    selected = status.get("selected_events", 0)
    if mode == "live":
        text = f"Calendar source Forex Factory: live query; {selected} qualifying events returned."
    elif mode == "cached":
        cached_at = status.get("cache_as_of", "time unknown")
        text = (f"Calendar source Forex Factory: CACHED as of {cached_at}; "
                f"{selected} qualifying events returned, so verify freshness.")
    elif status.get("fallback"):
        text = f"Calendar source: {status['fallback']}"
    else:
        text = ("Calendar source unavailable or unknown; no returned events is not proof "
                "of an empty calendar.")
    if status.get("fallback") and mode in ("live", "cached"):
        text += f" {status['fallback']}"
    if status.get("last_error"):
        text += f" Forex Factory status: {status['last_error']}."
    return text


def _catalyst_read(
    events: list[dict], headlines: list[dict], news_status: dict,
    now: datetime, *, calendar_status: dict | None = None,
) -> list[str]:
    """Short factual catalyst summary for the top of the brief."""
    today = now.date().isoformat()
    lines: list[str] = []
    day_events = [e for e in events if e.get("date") == today]
    for event in day_events[:3]:
        lines.append("  EVENT: " + _calendar_line(event, now, headlines))
    upcoming = [e for e in events if e.get("date", "") > today][:2]
    for event in upcoming:
        lines.append("  UPCOMING: " + _calendar_line(event, now, headlines))
    if not day_events and calendar_status is not None:
        lines.append("  CALENDAR: " + _calendar_coverage_line(calendar_status))

    important = [h for h in headlines if h.get("importance") == "HIGH"][:3]
    for headline in important:
        when = _headline_time(headline.get("published", ""), now)
        source = headline.get("source") or headline.get("feed") or "Unknown source"
        claim = headline.get("claim_type") or "Reported headline"
        lines.append(
            f"  NEWS [{headline.get('source_quality', 'SOURCE QUALITY UNKNOWN')} · "
            f"{headline.get('topic', 'MARKET')}] {source} · {when}: "
            f"{claim}: {headline.get('title', '')}"
        )
        snippet = str(headline.get("summary", ""))
        if snippet:
            lines.append("    " + textwrap.shorten(snippet, width=260, placeholder="…"))

    if not lines:
        lines.append("  No event result or source-qualified high-impact story was returned.")
    if news_status.get("failed_sources"):
        failed = ", ".join(sorted(news_status["failed_sources"]))
        lines.append(f"  NEWS COVERAGE WARNING: feeds failed: {failed}; RSS may lag.")
    elif not important:
        lines.append("  No high-impact story found is not proof that no catalyst exists.")
    return lines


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


def _session_phase(now: datetime | None = None) -> str:
    """Classify ET session phase so a pre-open quote is never called current session."""
    now = now or datetime.now(ZoneInfo("America/New_York"))
    minute = now.hour * 60 + now.minute
    if minute < 9 * 60 + 30:
        return "pre-open"
    if minute < 16 * 60:
        return "regular-hours"
    return "after-close"


def print_brief(symbol: str = "SPY", ai: bool = True, save: bool = True,
                premarket: bool = True) -> BriefState | None:
    """Fetch and print the full pre-market brief.

    When `save` is True, persists the structured state to
    `data/briefs/<date>.json` (read by `watch`) and a markdown copy to
    `data/briefs/<date>.md` (your daily journal).

    `premarket` includes the extended-hours gapper scan. It is on by default
    because the brief is normally run before the open.
    """
    # Silence structlog so the brief output stays clean
    import logging as _logging

    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    # Silence the verbose AFC deprecation warning from the Gemini SDK.
    import warnings as _warnings
    _warnings.filterwarnings("ignore", message=".*AFC.*")

    market = gather_market(symbol)
    pm_data: dict = {}
    if premarket:
        try:
            from src.runner.premarket import scan as premarket_scan

            pm_data = premarket_scan(market=market)
        except Exception:
            pm_data = {}
    if pm_data.get("index"):
        market["index_gap"] = {k: {"gap_pct": v["gap_pct"]}
                               for k, v in pm_data["index"].items()}
        # Use the same ET-filtered quote and RTH close throughout the brief.
        # Separate history()/download() calls may disagree, especially if the
        # download's last prior print is after-hours rather than the RTH close.
        row = pm_data["index"].get(symbol)
        if row:
            market["premarket"] = {
                "last": row["last"], "high": row.get("high", row["last"]),
                "low": row.get("low", row["last"]), "last_bar": row.get("last_bar", ""),
            }
            if market.get("prior") and row.get("prev_close"):
                market["prior"]["c"] = row["prev_close"]
    # Exact-time events (key-free) merged with FRED (date-only) fallback.
    # Include medium+ impact so real prints (Housing Starts, PMIs, claims)
    # surface with their exact ET times; FRED fills any gaps date-only.
    calendar_status: dict = {}
    events = fetch_events_exact(
        days=1, currencies=("USD",), min_impact="medium", status=calendar_status,
    )
    fred_events = fetch_events(settings.fred_api_key, days=1)
    if events:
        events = merge_events(fred_events, events)
        if fred_events:
            calendar_status["fallback"] = (
                f"Forex Factory {calendar_status.get('mode', 'unknown')} "
                f"+ FRED date-only fallback ({len(fred_events)} events)"
            )
    elif fred_events:
        events = fred_events
        calendar_status["fallback"] = f"FRED date-only fallback returned {len(fred_events)} events"
    else:
        calendar_status["selected_events"] = 0
    news_status: dict = {}
    headlines = fetch_headlines(limit=10, max_age_hours=24, status=news_status)

    lines: list[str] = []
    def emit(s: str = "") -> None:
        print(s)
        lines.append(s)

    emit(f"\n{C['bold']}{'=' * 60}{C['reset']}")
    now_et = datetime.now(ZoneInfo("America/New_York"))
    phase = _session_phase(now_et)
    market["brief_phase"] = phase
    emit(f"{C['bold']}  {symbol} PRE-MARKET BRIEF — {now_et.strftime('%a %b %d %Y')}{C['reset']}")
    if phase == "pre-open":
        emit(f"  {C['dim']}generated {now_et:%H:%M} ET · pre-open{C['reset']}")
    elif phase == "regular-hours":
        emit(f"  {C['yellow']}generated {now_et:%H:%M} ET · AFTER THE OPEN — displayed index gaps "
             f"are frozen pre-open quotes, not current RTH prices{C['reset']}")
    else:
        emit(f"  {C['yellow']}generated {now_et:%H:%M} ET · AFTER THE CLOSE — displayed index gaps "
             f"are frozen pre-open quotes, not current or next-session prices{C['reset']}")
    emit(f"{C['bold']}{'=' * 60}{C['reset']}")

    # ---- READ first (the conclusion up top) ----
    read = day_read(market, events, calendar_status)
    emit(f"\n{C['cyan']}READ{C['reset']}")
    emit(f"  {C['bold']}{read}{C['reset']}")
    emit(f"\n{C['cyan']}EVENTS & MAJOR NEWS{C['reset']}")
    for line in _catalyst_read(events, headlines, news_status, now_et,
                               calendar_status=calendar_status):
        emit(line)

    # ---- Market ----
    emit(f"\n{C['cyan']}MARKET{C['reset']}")
    market_labels = [
        ("ES", "ES futures daily Δ"), ("NQ", "NQ futures daily Δ"),
        ("VIX", "VIX"), ("TNX", "10Y yield"),
    ]
    for name, label in market_labels:
        if name in market:
            d = market[name]
            unit = (f"  (level {d['last']:.2f}%)" if name == "TNX"
                    else f"  ({d['last']:.2f})")
            change_label = "change " if name == "TNX" else ""
            emit(f"  {label:<12} {change_label}{_chg(d['chg_pct'])}{unit}")
    if "13W" in market and "30Y" in market:
        emit(f"  {'13W/30Y':<12} 13W bill proxy {market['13W']['last']:.2f}%  "
             f"30Y {market['30Y']['last']:.2f}%")
    if "yield_curve" in market:
        emit(f"  yield curve  {market['yield_curve']}")
    if "vix_structure" in market:
        emit(f"  VIX struct   {market['vix_structure']}")
    if "prior" in market:
        p = market["prior"]
        emit(f"  {symbol} prior    H {p['h']:.2f}  L {p['l']:.2f}  C {p['c']:.2f}")
    if "prior_vp" in market:
        vp = market["prior_vp"]
        emit(f"  prior POC/VA   {vp['poc']:.2f} / {vp['vah']:.2f}–{vp['val']:.2f}")
    if "overnight" in market:
        on = market["overnight"]
        emit(f"  overnight      {on['low']:.2f}–{on['high']:.2f}")
    if "premarket" in market:
        pm = market["premarket"]
        prior_c = market.get("prior", {}).get("c")
        gap = (pm["last"] / prior_c - 1) * 100 if prior_c else 0
        label = "pre-market" if phase == "pre-open" else "pre-open   "
        emit(f"  {label}    last {pm['last']:.2f}  range {pm['low']:.2f}–{pm['high']:.2f}  "
             f"gap {gap:+.2f}%")

    # ---- Gap character ----
    gap_kind, gap_note = classify_gap(market)
    if gap_note:
        emit(f"\n{C['cyan']}GAP{C['reset']}")
        emit(f"  {gap_note}")

    # ---- Breadth ----
    breadth_label, breadth_score = breadth_read(market)
    if breadth_label:
        emit(f"\n{C['cyan']}BREADTH{C['reset']}")
        b = market.get("breadth", {})
        bits = []
        for name in ("XLK", "XLF", "XLE", "XLP", "XLU", "IWM", "HYG", "BONDS", "DXY", "OIL"):
            if name in b:
                bits.append(f"{name} {b[name]['chg_pct']:+.2f}%")
        emit(f"  {breadth_label}   {' · '.join(bits)}")

    # ---- Money flow ranking (what's leading, what's lagging) ----
    flow = flow_ranking(market)
    if flow:
        emit(f"\n{C['cyan']}LEADERS / LAGGARDS{C['reset']} "
             f"{C['dim']}(price change, not flow){C['reset']}")
        ins = "  ".join(f"{n} {v:+.2f}%" for n, v in flow["in"])
        outs = "  ".join(f"{n} {v:+.2f}%" for n, v in flow["out"])
        emit(f"  {C['green']}UP  {C['reset']} {ins}")
        emit(f"  {C['red']}DOWN{C['reset']} {outs}")

    # ---- Sector rotation ----
    rot = rotation_read(market)
    if rot:
        emit(f"\n{C['cyan']}ROTATION{C['reset']}")
        emit(f"  {rot['note']}")
        if rot.get("context"):
            emit(f"  {C['dim']}{rot['context']}{C['reset']}")
        vehicles = rotation_vehicles(rot["state"])
        if vehicles:
            emit(f"  {C['dim']}vehicles to watch (not advice):{C['reset']}")
            for v in vehicles:
                emit(f"    · {v}")

    # ---- Premarket gapper scan (extended-hours options relevance) ----
    try:
        from src.runner.premarket import premarket_section
        for line in premarket_section(C, enabled=premarket, data=pm_data):
            emit(line)
    except Exception:
        emit(f"  {C['dim']}(premarket scan unavailable){C['reset']}")

    # ---- Calendar ----
    emit(f"\n{C['cyan']}CALENDAR{C['reset']}")
    emit("  " + _calendar_coverage_line(calendar_status))
    if not events:
        if not settings.fred_api_key:
            emit(f"  {C['yellow']}(set FRED_API_KEY in .env for a backup source){C['reset']}")
        elif calendar_status.get("mode") == "live":
            emit("  No qualifying events returned in the queried window.")
    else:
        for e in events:
            emit("  " + _calendar_line(e, now_et, headlines))

    # ---- Market-moving headlines, ranked and attributed ----
    emit(f"\n{C['cyan']}TOP MARKET CATALYSTS{C['reset']} "
         f"{C['dim']}(free RSS source/topic filter; HIGH is not an impact forecast){C['reset']}")
    if not headlines:
        emit("  No qualifying headlines returned by the available feeds.")
        emit("  This is not evidence that no market-moving news exists.")
    else:
        for number, h in enumerate(headlines, 1):
            topic = h.get("topic") or "MARKET"
            importance = h.get("importance") or "RELEVANT"
            source = h.get("source") or h.get("feed") or "Unknown source"
            published = _headline_time(h.get("published", ""), now_et)
            claim_type = h.get("claim_type") or "Reported headline"
            source_quality = h.get("source_quality") or "SOURCE QUALITY UNKNOWN"
            emit(f"  {number}. [{importance} · {topic}] [{source_quality}] "
                 f"{source} · {published}")
            emit(f"     {claim_type}")
            wrapped = textwrap.wrap(h.get("title", ""), width=88) or [""]
            emit(f"     {wrapped[0]}")
            for line in wrapped[1:]:
                emit("     " + line)
            summary = h.get("summary", "")
            if summary and summary.casefold() != h.get("title", "").casefold():
                for line in textwrap.wrap(summary, width=88)[:3]:
                    emit("     " + line)
            url = h.get("url", "")
            if url:
                url_lines = textwrap.wrap(url, width=80)
                if url_lines:
                    emit("     Source: " + url_lines[0])
                    for line in url_lines[1:]:
                        emit("             " + line)
            also_reported = h.get("also_reported_by") or []
            if also_reported:
                emit("     Also reported by: " + ", ".join(also_reported[:5]))
    emit("  " + _news_coverage_line(news_status))

    # ---- AI summary ----
    emit(f"\n{C['cyan']}ECONOMY & MARKETS{C['reset']}")
    if ai:
        summary = asyncio.run(summarize_market(
            market, events, headlines, news_status=news_status,
            calendar_status=calendar_status,
        ))
    else:
        from src.ai.briefing import _heuristic
        summary = _heuristic(market, events, headlines, news_status, calendar_status)
    for line in textwrap.wrap(summary, width=94) or [summary]:
        emit(f"  {line}")

    emit(f"\n  {C['dim']}Context only — entries still come from price signals.{C['reset']}\n")

    # ---- Persist (state for watch + markdown journal) ----
    state = build_state(market, events, ai_summary=summary,
                        calendar_status=calendar_status)
    if save:
        _save_brief(symbol, state, lines)
        print(f"  {C['dim']}saved → data/briefs/{state.day}.md{C['reset']}\n")
    return state


def _save_brief(symbol: str, state: BriefState, rendered_lines: list[str]) -> None:
    """Write the structured state (.json) and a markdown journal (.md)."""
    import os

    try:
        save_brief_state(state)
    except Exception:
        pass

    try:
        import re

        # Strip ANSI codes from the rendered output for the markdown journal.
        ansi = re.compile(r"\x1b\[[0-9;]*m")
        md_path = os.path.join("data", "briefs", f"{state.day}.md")
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write(f"# {symbol} Pre-Market Brief — {state.day}\n\n")
            fh.write("```\n")
            for line in rendered_lines:
                fh.write(ansi.sub("", line) + "\n")
            fh.write("```\n")
    except Exception:
        pass
