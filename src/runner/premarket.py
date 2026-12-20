"""Premarket gapper scan for extended-hours options trading.

- GEX observations from this provider start at 09:29 ET. Before then there is
  no current-session GEX/NDF/ladder observation here; any displayed GEX is a
  prior-session reference and must not be treated as a directional signal.
- Direction at 07:30 is not predictable. What is observable is the gap size,
  whether the whole market is moving with it (ES/NQ), and the premarket range.
- Liquidity and spreads are far worse than regular hours, so gap size alone is
  not an edge.

The scan answers three questions per name:
  1. How far has it gapped from the prior close?
  2. Is it moving WITH the index or against it (idiosyncratic)?
  3. Is the premarket range tight (coiling) or already extended (spent)?
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

# Underlyings whose options trade in extended hours on the user's broker.
PREMARKET_STOCKS = [
    "AAPL", "AMD", "AMZN", "AVGO", "BABA", "BAC", "F", "GOOG", "GOOGL",
    "HOOD", "INTC", "META", "MRVL", "MSFT", "MU", "NFLX", "NOK", "NVDA",
    "ORCL", "PFE", "PLTR", "SNDK", "TSLA", "TSM",
]
PREMARKET_ETFS = ["GLD", "IWM", "QQQ", "SPY", "XLF", "XLK"]

# Names measured against the Nasdaq (QQQ) gap; everything else against SPY.
NASDAQ_LINKED = {
    "AAPL", "AMD", "AMZN", "AVGO", "GOOG", "GOOGL", "HOOD", "INTC", "META",
    "MRVL", "MSFT", "MU", "NFLX", "NVDA", "ORCL", "PLTR", "SNDK", "TSLA",
    "TSM", "QQQ", "XLK",
}

# Minimum |gap| before a row is shown. Stocks need a real move; ETFs are
# index-level, so smaller gaps still matter.
GAP_MIN = {"etf": 0.40, "stock": 1.00}

ET = ZoneInfo("America/New_York")


def _now_et() -> datetime:
    return datetime.now(ET)


def _gap_table(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch premarket range and gap vs prior close for each symbol.

    Batched through yfinance so a 28-name scan costs one HTTP round trip.
    Returns {} on failure rather than raising — the brief must still print.
    """
    if not symbols:
        return {}
    try:
        import yfinance as yf
    except ImportError:  # pragma: no cover
        return {}

    out: dict[str, dict[str, Any]] = {}
    try:
        data = yf.download(
            tickers=" ".join(symbols), period="5d", interval="1m",
            prepost=True, progress=False, group_by="ticker",
            threads=True, auto_adjust=False,
        )
    except Exception:
        return {}
    if data is None or data.empty:
        return {}

    now = _now_et()
    today = now.strftime("%Y-%m-%d")
    # Only completed minute bars, capped at the pre-open boundary. A 09:25
    # capture must not consume a later 09:29 bar returned by a cache/provider.
    cutoff = min(now.replace(second=0, microsecond=0),
                 now.replace(hour=9, minute=30, second=0, microsecond=0))

    for sym in symbols:
        try:
            df = data[sym] if len(symbols) > 1 else data
        except (KeyError, TypeError):
            continue
        if df is None or df.empty:
            continue
        # Convert the actual frame index, not only a temporary variable;
        # between_time() otherwise still filters the original UTC clock hours.
        df = df.copy()
        idx = df.index
        if getattr(idx, "tz", None) is None:
            idx = idx.tz_localize(ET)
        else:
            idx = idx.tz_convert(ET)
        df.index = idx
        days = df.index.strftime("%Y-%m-%d")

        prev_rows = df.loc[days < today]
        # The last extended-hours print is not the prior RTH close.
        prior_rth = prev_rows.between_time("09:30", "16:00", inclusive="left")
        if prior_rth.empty:
            continue
        prev_close = float(prior_rth["Close"].dropna().iloc[-1])

        pm = df.loc[days == today]
        if pm.empty:
            continue
        pm = pm.between_time("04:00", "09:30", inclusive="left")
        pm = pm.loc[pm.index < cutoff]
        if pm.empty:
            continue

        last = float(pm["Close"].dropna().iloc[-1])
        hi = float(pm["High"].max())
        lo = float(pm["Low"].min())
        if not prev_close or lo <= 0:
            continue
        gap_pct = (last / prev_close - 1) * 100
        # Range as a share of price: small = coiled, large = already spent.
        spread_pct = (hi - lo) / prev_close * 100
        out[sym] = {
            "prev_close": prev_close,
            "last": last,
            "high": hi,
            "low": lo,
            "gap_pct": gap_pct,
            "range_pct": spread_pct,
            "last_bar": pm.index[-1].strftime("%H:%M"),
        }
    return out


def _classify(row: dict, index_gap: float, min_gap: float = 0.50) -> tuple[str, str]:
    """Return (label, note) describing the gap's character."""
    gap = row["gap_pct"]
    rng = row["range_pct"]
    rel = gap - index_gap

    if abs(gap) < min_gap:
        return "flat", "no gap"
    if abs(rel) >= 1.5 * max(0.3, abs(index_gap)) and abs(rel) > 1.0:
        side = "up" if rel > 0 else "down"
        return "idiosyncratic", f"moving {side} vs market (single-name)"
    if rng > 0 and abs(gap) > 0 and rng > abs(gap) * 1.6:
        return "extended", "range already wider than the gap (spent)"
    if rng > 0 and rng < abs(gap) * 0.75:
        return "coiling", "tight range vs gap (holding)"
    return "with-market", "tracks the index"


def scan(symbols: list[str] | None = None,
         max_names: int = 20,
         market: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the structured premarket scan.

    Returns:
        {
          "as_of": ISO string,
          "market": {"ES": pct, "NQ": pct},
          "gappers": [{symbol, gap_pct, range_pct, last, prev_close,
                       label, note, rel_pct}],
          "gap_ups": [...],      # the same rows with gap_pct > 0
          "gap_downs": [...],    # the same rows with gap_pct < 0
          "note": short summary,
        }

    `max_names` is a display cap, but it is not allowed to hide the names you
    actually trade: any watchlist symbol that gapped is always kept, so a
    packed session can no longer silently push TSLA off the bottom of the
    list. (Ranking purely by absolute gap used to drop it on exactly the
    busy days when a gap-up is most likely.)
    """
    if market is None:
        from src.runner.brief import gather_market

        market = gather_market("SPY")
    market_gap = {
        "ES": market.get("ES", {}).get("chg_pct", 0.0),
        "NQ": market.get("NQ", {}).get("chg_pct", 0.0),
    }

    universe = symbols or (PREMARKET_ETFS + PREMARKET_STOCKS)
    table = _gap_table(universe)

    qqq_row = table.get("QQQ")
    spy_row = table.get("SPY")
    qqq_gap = qqq_row["gap_pct"] if qqq_row else market_gap["NQ"]
    spy_gap = spy_row["gap_pct"] if spy_row else market_gap["ES"]
    index = {
        sym: {"gap_pct": row["gap_pct"], "last": row["last"],
              "prev_close": row["prev_close"], "last_bar": row["last_bar"]}
        for sym, row in (("QQQ", qqq_row), ("SPY", spy_row)) if row
    }

    rows = []
    for sym, row in table.items():
        is_etf = sym in PREMARKET_ETFS
        ref = "QQQ" if sym in NASDAQ_LINKED else "SPY"
        index_gap = qqq_gap if ref == "QQQ" else spy_gap
        label, note = _classify(row, index_gap, GAP_MIN["etf" if is_etf else "stock"])
        rows.append({
            "symbol": sym,
            "kind": "etf" if is_etf else "stock",
            "ref": ref,
            **row,
            "rel_pct": row["gap_pct"] - index_gap,
            "label": label,
            "note": note,
        })

    # Rank by absolute gap: the point is to find movement worth watching.
    rows.sort(key=lambda r: abs(r["gap_pct"]), reverse=True)
    ranked = [r for r in rows if r["label"] != "flat"]

    # A watchlist name that gapped is never truncated. Without this, a busy
    # session fills the top of the list and the one name you were waiting for
    # can fall off the bottom entirely.
    watch = set(PREMARKET_STOCKS)
    kept = ranked[:max_names]
    seen = {r["symbol"] for r in kept}
    for r in ranked:
        if r["symbol"] in watch and r["symbol"] not in seen:
            kept.append(r)
            seen.add(r["symbol"])
    kept.sort(key=lambda r: abs(r["gap_pct"]), reverse=True)
    gappers = kept

    note = ""
    if not gappers:
        note = "No meaningful gaps — most names tracking the index."
    elif all(r["label"] in ("with-market",) for r in gappers):
        note = ("Gaps are broad and index-driven — this is a market move, "
                "not single-name news. Index proxies are the cleaner vehicle.")
    else:
        idio = [r["symbol"] for r in gappers if r["label"] == "idiosyncratic"]
        if idio:
            note = ("Single-name moves: " + ", ".join(idio[:5]) +
                    ". Check for news before assuming the index explains it.")

    return {
        "as_of": _now_et().isoformat(),
        "market": market_gap,
        "index": index,
        "gappers": gappers,
        "etfs": [r for r in gappers if r["kind"] == "etf"],
        "gap_ups": [r for r in gappers if r["kind"] == "stock" and r["gap_pct"] > 0],
        "gap_downs": [r for r in gappers if r["kind"] == "stock" and r["gap_pct"] < 0],
        "flat": len(rows) - len(gappers),
        "note": note,
    }


def gex_reference(symbols: tuple[str, ...] = ("QQQ", "SPY")) -> dict[str, dict]:
    """Previous session's GEX levels, explicitly marked stale.

    Premarket gamma does not exist: GEXfocus sessions start at 09:29. These
    levels describe a market that may have already gapped away, so they are
    shown as reference only, never as a premarket signal.
    """
    from src.config import settings

    key = (settings.gexfocus_api_key or "").strip()
    base = (settings.gexfocus_base_url or "").rstrip("/")
    if not key:
        return {}

    import httpx

    out: dict[str, dict] = {}
    for sym in symbols:
        try:
            r = httpx.get(f"{base}/trading/greeks/last/{sym.lower()}",
                          headers={"x-api-key": key}, timeout=15)
            if r.status_code != 200:
                continue
            gex = r.json().get("gex") or {}
            bars = [b for b in (gex.get("bars") or [])
            if isinstance(b.get("total"), int | float)]
            if not bars:
                continue
            pos = [b for b in bars if b["total"] > 0]
            neg = [b for b in bars if b["total"] < 0]
            magnet = max(pos, key=lambda b: b["total"]) if pos else None
            pit = min(neg, key=lambda b: b["total"]) if neg else None
            stamp = str(gex.get("ts_iso") or "")
            out[sym] = {
                "as_of": stamp,
                "spot": gex.get("spot"),
                "magnet": magnet["strike"] if magnet else None,
                "magnet_gamma": magnet["total"] / 1e6 if magnet else None,
                "pit": pit["strike"] if pit else None,
                "pit_gamma": pit["total"] / 1e6 if pit else None,
            }
        except Exception:
            continue
    return out


def render(scan_data: dict, gex_ref: dict, colour: dict) -> list[str]:
    """Format the premarket section for the brief."""
    c = colour
    reset = c["reset"]
    lines: list[str] = []
    lines.append(f"\n{c['cyan']}PREMARKET{reset}")

    if not scan_data:
        lines.append(f"  {c['dim']}(premarket scan unavailable){reset}")
        return lines

    es = scan_data["market"].get("ES", 0.0)
    nq = scan_data["market"].get("NQ", 0.0)
    index = scan_data.get("index") or {}
    qqq = index.get("QQQ")
    spy = index.get("SPY")
    if qqq:
        col = c["green"] if qqq["gap_pct"] >= 0 else c["red"]
        lines.append(f"  NASDAQ QQQ  {col}{qqq['gap_pct']:+.2f}%{reset}"
                     f"  (last {qqq['last']:.2f}, prior close {qqq['prev_close']:.2f})")
    if spy:
        col = c["green"] if spy["gap_pct"] >= 0 else c["red"]
        lines.append(f"  S&P SPY     {col}{spy['gap_pct']:+.2f}%{reset}"
                     f"  (last {spy['last']:.2f}, prior close {spy['prev_close']:.2f})")
    quote_times = []
    if qqq:
        quote_times.append(f"QQQ bars through {qqq.get('last_bar', '--')} ET")
    if spy:
        quote_times.append(f"SPY bars through {spy.get('last_bar', '--')} ET")
    lines.append(f"  {c['dim']}ES/NQ daily-history changes {es:+.2f}%/{nq:+.2f}% "
                 f"(not time-synchronized with ETF bars) · "
                 f"{' | '.join(quote_times) or 'ETF quote time unknown'}{reset}")

    header = (f"  {c['dim']}{'sym':<7}{'gap':>8}{'vs ref':>12}"
              f"{'range':>8}   character{reset}")

    def _row(r: dict) -> str:
        col = c["green"] if r["gap_pct"] > 0 else c["red"]
        return (
            f"  {c['bold']}{r['symbol']:<7}{reset}"
            f"{col}{r['gap_pct']:>+7.2f}%{reset}"
            f"{r['rel_pct']:>+8.2f}% {r.get('ref', ''):<3}"
            f"{r['range_pct']:>+7.2f}%   "
            f"{c['dim']}{r['label']} — {r['note']}{reset}"
        )

    gappers = scan_data.get("gappers") or []
    etfs = [r for r in gappers if r["symbol"] in PREMARKET_ETFS]
    stocks = [r for r in gappers if r["symbol"] not in PREMARKET_ETFS]
    ups = [r for r in stocks if r["gap_pct"] > 0]
    downs = [r for r in stocks if r["gap_pct"] < 0]

    if etfs:
        lines.append(f"  {c['cyan']}ETFs{reset}")
        lines.append(header)
        lines.extend(_row(r) for r in etfs)
    if ups:
        if etfs:
            lines.append("")
        lines.append(f"  {c['green']}GAPPED UP{reset}")
        lines.append(header)
        lines.extend(_row(r) for r in ups)
    if downs:
        if etfs or ups:
            lines.append("")
        lines.append(f"  {c['red']}GAPPED DOWN{reset}")
        lines.append(header)
        lines.extend(_row(r) for r in downs)
    if not gappers:
        lines.append(f"  {c['dim']}no names past the gap threshold "
                     f"(ETF {GAP_MIN['etf']:.2f}% / stock {GAP_MIN['stock']:.2f}%){reset}")

    if scan_data.get("note"):
        lines.append(f"  {c['dim']}{scan_data['note']}{reset}")

    now = _now_et()
    if gex_ref:
        today = now.strftime("%Y-%m-%d")
        for sym, g in gex_ref.items():
            bits = []
            if g.get("magnet"):
                bits.append(f"max +GEX {g['magnet']:.0f} "
                            f"({g['magnet_gamma']:+,.0f}M)")
            if g.get("pit"):
                bits.append(f"max -GEX {g['pit']:.0f} ({g['pit_gamma']:+,.0f}M)")
            stamp = g.get("as_of", "")
            when = stamp[:16].replace("T", " ") or "unknown time"
            try:
                parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=ET)
                age_seconds = (now - parsed.astimezone(ET)).total_seconds()
            except (TypeError, ValueError):
                age_seconds = None
            same_day = stamp[:10] == today
            fresh = age_seconds is not None and 0 <= age_seconds <= 90
            if fresh and same_day:
                status = "fresh current-session observation; not directional"
            else:
                if age_seconds is None:
                    age = "age unknown"
                elif age_seconds < 0:
                    age = "source timestamp is in the future"
                else:
                    age = f"age {int(age_seconds // 3600)}h {int((age_seconds % 3600) // 60)}m"
                origin = "same-day" if same_day else "prior-session"
                status = f"STALE — {origin} reference, {age}; not directional"
            spot_label = "snapshot spot" if fresh else "stale snapshot spot"
            lines.append(f"  {c['yellow']}GEX {sym}{reset}  {spot_label} {g.get('spot')}  "
                         f"{'  '.join(bits)}   {c['dim']}{when} · {status}{reset}")

    if now.hour * 60 + now.minute < 9 * 60 + 30:
        lines.append(f"  {c['dim']}Premarket spreads can be wide; the scan has no "
                     f"options-spread data.{reset}")
    else:
        lines.append(f"  {c['dim']}This is a frozen pre-open scan; no current-session quote or "
                     f"options-spread data is shown.{reset}")
    return lines


def premarket_section(colour: dict, enabled: bool = True,
                      data: dict[str, Any] | None = None) -> list[str]:
    """Convenience wrapper used by print_brief()."""
    if not enabled:
        return []
    if data is None:
        try:
            data = scan()
        except Exception:
            data = {}
    ref = {}
    if data:
        try:
            ref = gex_reference()
        except Exception:
            ref = {}
    return render(data, ref, colour)


def log_scan(path: str | None = None) -> None:
    """Append the scan to a JSONL journal for later review.

    Useful for checking whether gap size or gap character predicted the open.
    """
    import json
    from pathlib import Path

    target = Path(path or os.path.join("data", "premarket_scan.jsonl"))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = scan()
    except Exception:
        return
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(data, default=str) + "\n")
