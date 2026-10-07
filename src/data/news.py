"""Free RSS news headlines for the pre-market brief.

No API key required. Pulls a few reliable market-news RSS feeds, parses the
titles, filters to recent items, and returns them newest-first.

Honest note: headlines are CONTEXT, not signal. They help you understand the
day's character and event risk — they should never drive an entry.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List
from xml.etree import ElementTree as ET

import requests

# Reliable, key-free market-news RSS feeds.
FEEDS: List[tuple[str, str]] = [
    ("Yahoo Finance", "https://finance.yahoo.com/news/rssindex"),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]

_UA = "Mozilla/5.0 (compatible; ScalpMasterV3/1.0)"

# Keywords that mark a headline as market-relevant (used to rank, not hard-drop).
MARKET_KEYWORDS = [
    "stock", "market", "s&p", "s&p 500", "nasdaq", "dow", "fed", "federal reserve",
    "inflation", "rate", "yield", "treasury", "bond", "earnings", "tariff", "oil",
    "crude", "dollar", "economy", "gdp", "jobs", "payroll", "recession", "cpi",
    "pce", "fomc", "chip", "semiconductor", "nvidia", "tech", "futures", "rally",
    "selloff", "sell-off", "trade deal", "ai ", "rate cut", "rate hike",
]


def _relevance(title: str) -> int:
    low = title.lower()
    return sum(1 for k in MARKET_KEYWORDS if k in low)


def _parse_pubdate(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _parse_feed(source: str, xml_text: str, max_age_hours: int) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items

    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        pub = _parse_pubdate(item.findtext("pubDate"))
        if pub is not None and pub < cutoff:
            continue
        items.append(
            {
                "source": source,
                "title": title,
                "published": pub.isoformat() if pub else "",
            }
        )
    return items


def fetch_headlines(
    limit: int = 8,
    max_age_hours: int = 18,
    timeout: int = 10,
) -> List[Dict[str, str]]:
    """Fetch recent market-news headlines from the free RSS feeds.

    Args:
        limit: Maximum number of headlines to return.
        max_age_hours: Drop items older than this.
        timeout: Per-request timeout in seconds.

    Returns:
        List of {source, title, published} dicts, newest first.
        Empty list on total failure (never raises).
    """
    collected: List[Dict[str, str]] = []
    for source, url in FEEDS:
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": _UA})
            if resp.status_code != 200:
                continue
            collected.extend(_parse_feed(source, resp.text, max_age_hours))
        except Exception:
            continue

    # De-duplicate by title, then sort newest-first.
    seen: set[str] = set()
    unique: List[Dict[str, str]] = []
    for h in collected:
        key = h["title"].lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(h)

    unique.sort(key=lambda h: h.get("published", ""), reverse=True)

    # Prefer market-relevant headlines; fall back to all if too few.
    relevant = [h for h in unique if _relevance(h["title"]) > 0]
    pool = relevant if len(relevant) >= limit else unique
    pool.sort(key=lambda h: (_relevance(h["title"]), h.get("published", "")), reverse=True)
    return pool[:limit]
