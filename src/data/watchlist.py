"""Watchlist: selected companies' latest company-specific news + intraday move.

The headline is the TRIGGER; the move is the confirmation. This is discovery
context, not a signal — a headline explains WHY a name may be moving, never
that it will, and never which way to trade. Nothing here authorizes an entry.

Per symbol it fetches the company's own Yahoo ticker feed plus a Google News
query, keeps only items that tag the symbol, and pairs the freshest one with
the move since it published.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

from src.data.news import _UA, _parse_feed, company_name

_YAHOO = ("https://feeds.finance.yahoo.com/rss/2.0/headline"
          "?s={sym}&region=US&lang=en-US")
_GOOGLE = "https://news.google.com/rss/search?"
ET = ZoneInfo("America/New_York")

# Auto-generated SEO pages ("Stock Forecasts", "Should You Buy") are not
# company catalysts — they would otherwise sit at the top of a ticker feed.
_JUNK_TITLE = re.compile(
    r"(stock forecast|price forecast|should you (buy|sell)|stock price today|"
    r"zacks (rank|investment|consensus)|historical (price|data|return)|"
    r"is it a good (buy|investment)|better buy|stock performance|"
    r"dividend aristocrat|what (to|you) (know|need)|"
    r"here'?s (how|why) (much|you)|prediction for \d|stock outlook)",
    re.IGNORECASE,
)


def _google_feed(symbol: str) -> str:
    name = company_name(symbol)
    return _GOOGLE + urlencode({
        "q": f'"{name}" (stock OR shares OR earnings OR guidance OR CEO) when:2d',
        "hl": "en-US", "gl": "US", "ceid": "US:en",
    })


def _age_minutes(published: str | None, now: datetime) -> float | None:
    if not published:
        return None
    try:
        dt = datetime.fromisoformat(published)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (now - dt.astimezone(UTC)).total_seconds() / 60.0


def fetch_company_news(symbols: list[str], *, max_age_hours: int = 24,
                       timeout: int = 8, per_symbol: int = 4) -> dict[str, list[dict]]:
    """Latest company-specific headlines per symbol (Yahoo ticker + Google)."""
    syms = sorted({s.upper() for s in symbols})
    feeds: list[tuple[str, str, str]] = []
    for s in syms:
        feeds.append((f"{s} · Yahoo", _YAHOO.format(sym=s), s))
        feeds.append((f"{s} · Google", _google_feed(s), s))

    def fetch(feed):
        source, url, sym = feed
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": _UA})
            if resp.status_code != 200:
                return sym, []
            return sym, _parse_feed(source, resp.text, max_age_hours)
        except Exception:
            return sym, []

    buckets: dict[str, dict[str, dict]] = {s: {} for s in syms}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(feeds)))) as pool:
        for sym, items in pool.map(fetch, feeds):
            bucket = buckets.setdefault(sym, {})
            for it in items:
                title = it.get("title") or ""
                if _JUNK_TITLE.search(title):
                    continue
                tagged = sym in (it.get("symbols") or [])
                # Keep only company-specific items: the symbol must be tagged,
                # or the item came from that symbol's own Yahoo ticker feed.
                if not tagged and "Yahoo" not in str(it.get("feed", "")):
                    continue
                key = title.casefold()
                if key and key not in bucket:
                    bucket[key] = it
    out: dict[str, list[dict]] = {}
    for sym, bucket in buckets.items():
        rows = sorted(bucket.values(),
                      key=lambda i: i.get("published") or "", reverse=True)
        out[sym] = rows[:per_symbol]
    return out


def snapshot(symbol: str) -> dict:
    """Most recent RTH session's 5m quote: last, session change, ATR, bars.

    Uses the plain recent-bars call (count-based) rather than the paginated
    range call — the paginated path is rate-limit sensitive and returns an
    empty frame here, while recent bars are reliable. Falls back to the last
    session available (not strictly today) so it still reads after midnight.
    """

    from src.data.webull import get_webull

    df = get_webull().get_bars(symbol.upper(), "5m", 1200, "PRE,RTH,ATH")
    if df.empty:
        return {}
    minutes = df.index.hour * 100 + df.index.minute
    rth = df.loc[(minutes >= 930) & (minutes < 1600)]
    if rth.empty:
        return {}
    last_day = rth.index.normalize().max()
    session = rth[rth.index.normalize() == last_day]
    o = float(session.open.iloc[0])
    c = float(session.close.iloc[-1])
    trs = (session.high - session.low).tail(14)
    atr = float(trs.mean()) if len(trs) else None
    return {
        "price": c,
        "chg_pct": ((c - o) / o * 100.0) if o else 0.0,
        "day_high": float(session.high.max()),
        "day_low": float(session.low.min()),
        "atr_5m": atr,
        "session": last_day.date().isoformat(),
        "bars": [[ts.isoformat(), float(a), float(b), float(d), float(e)]
                 for ts, a, b, d, e in zip(session.index, session.open,
                                           session.high, session.low,
                                           session.close)],
    }


def move_since(bars: list[list], published: str | None) -> dict | None:
    """Price change from the first RTH bar at/after a headline's ET time."""
    if not bars or not published:
        return None
    try:
        t = datetime.fromisoformat(published)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    target = t.astimezone(ET).replace(tzinfo=None).isoformat()
    after = [b for b in bars if b[0] >= target]
    if len(after) < 2:
        return None
    start = after[0][1]
    end = after[-1][4]
    return {"points": end - start, "minutes": (len(after) - 1) * 5,
            "from": after[0][0][11:16], "to": after[-1][0][11:16]}


def build_watchlist(symbols: list[str], *, max_age_hours: int = 24) -> list[dict]:
    """Assemble the watchlist: quote + freshest company headline + move since."""
    symbols = [s.upper() for s in symbols if s.strip()]
    if not symbols:
        return []
    news = fetch_company_news(symbols, max_age_hours=max_age_hours)

    def quote(sym: str):
        try:
            return sym, snapshot(sym)
        except Exception:
            return sym, {}

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(symbols)))) as pool:
        quotes = dict(pool.map(quote, symbols))

    now = datetime.now(UTC)
    out: list[dict] = []
    for sym in symbols:
        q = quotes.get(sym) or {}
        heads = news.get(sym) or []
        rows = [{"title": h.get("title"), "source": h.get("source"),
                 "published": h.get("published"), "url": h.get("url"),
                 "impact": h.get("impact"), "affects": h.get("affects"),
                 "age_minutes": _age_minutes(h.get("published"), now)}
                for h in heads[:3]]
        entry = {"symbol": sym, "price": q.get("price"), "chg_pct": q.get("chg_pct"),
                 "day_high": q.get("day_high"), "day_low": q.get("day_low"),
                 "atr_5m": q.get("atr_5m"), "session": q.get("session"),
                 "headlines": rows}
        if rows and q.get("bars"):
            entry["move_since"] = move_since(q["bars"], rows[0].get("published"))
        out.append(entry)

    def sort_key(e: dict):
        heads = e.get("headlines") or []
        age = heads[0].get("age_minutes") if heads else None
        fresh = 1 if (age is not None and age <= 15) else 0
        return (fresh, abs(e.get("chg_pct") or 0.0))

    out.sort(key=sort_key, reverse=True)
    return out
