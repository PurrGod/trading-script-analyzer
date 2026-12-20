"""Free RSS news headlines for the pre-market brief.

No API key required. Pulls a few reliable market-news RSS feeds, parses the
titles, filters to recent items, and ranks them by recency-weighted relevance
(scheduled releases expire shortly after publication; see fetch_headlines).

Honest note: headlines are CONTEXT, not signal. They help you understand the
day's character and event risk — they should never drive an entry.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlencode
from xml.etree import ElementTree

import requests

# Free, keyless RSS discovery. The Google News queries broaden discovery for
# policy/macro catalysts that may not appear in index-ticker feeds. Fed RSS is
# primary-source context; Google News is an aggregator, not a news wire.
_GOOGLE_RSS = "https://news.google.com/rss/search?"


def _google_feed(query: str) -> str:
    return _GOOGLE_RSS + urlencode({
        "q": query,
        "hl": "en-US",
        "gl": "US",
        "ceid": "US:en",
    })


FEEDS: list[tuple[str, str]] = [
    ("Yahoo QQQ", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=QQQ&region=US&lang=en-US"),
    ("Yahoo SPY", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=SPY&region=US&lang=en-US"),
    # Index-ticker feeds miss single-name catalysts that move the whole index
    # (a NVDA CEO story may never tag QQQ). Cover the largest holding directly
    # plus a megacap discovery query.
    ("Yahoo NVDA", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA&region=US&lang=en-US"),
    ("Google News megacap tech", _google_feed(
        '(Nvidia OR Apple OR Microsoft OR Amazon OR Meta OR Alphabet OR Tesla '
        'OR Broadcom OR AMD) (stock OR shares OR earnings OR CEO OR chips OR AI) when:1d')),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC Tech", "https://www.cnbc.com/id/19854910/device/rss/rss.html"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("Federal Reserve press", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("Federal Reserve speeches", "https://www.federalreserve.gov/feeds/speeches.xml"),
    ("BLS PPI (official)", "https://www.bls.gov/feed/ppi_latest.rss"),
    ("BLS CPI (official)", "https://www.bls.gov/feed/cpi_latest.rss"),
    ("BLS employment (official)", "https://www.bls.gov/feed/empsit.rss"),
    ("BLS indicators (official)", "https://www.bls.gov/feed/bls_latest.rss"),
    ("Google News Fed/rates", _google_feed(
        '("Federal Reserve" OR Fed OR FOMC OR "Fed official") '
        '(rates OR inflation OR hike OR hikes OR cut OR policy) when:1d')),
    ("Google News releases", _google_feed(
        '(PPI OR CPI OR inflation OR payroll OR unemployment OR GDP OR "retail sales") when:1d')),
    ("Google News bank forecasts", _google_feed(
        '("Bank of America" OR BofA OR Goldman OR JPMorgan OR "Morgan Stanley") '
        '(Fed OR Federal Reserve OR inflation OR rates OR Treasury) when:1d')),
    # Cyber/infrastructure catalysts often carry no index ticker tag (the NSA
    # network-outage story tagged none), so ticker feeds never see them.
    ("Google News cyber/infra", _google_feed(
        '(NSA OR cyberattack OR ransomware OR "data breach" OR "ground stop" '
        'OR outage) when:1d')),
]

_UA = "Mozilla/5.0 (compatible; ScalpMasterV3/1.0)"

# Explicit topic tiers keep generic company/market mentions from displacing
# policy decisions, inflation prints, or other broad catalysts. Scores rank
# discovery results; they are not a measure of expected market impact.
_HIGH_TOPICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("RATES / CENTRAL BANK", (
        "federal reserve", "fed official", "fed chair", "fed governor", "fomc",
        "rate hike", "rate hikes", "hikes rates", "hike rates", "rate cut",
        "cuts rates", "interest rate decision", "monetary policy", "fed funds",
        "basis point", "bps hike", "rate increase", "raises rates",
        "fed holds", "fed leaves rates", "fed keeps rates",
    )),
    ("INFLATION / RELEASE", (
        "ppi", "producer price", "wholesale price", "cpi", "consumer price",
        "pce price", "inflation report", "inflation data", "inflation rate",
    )),
    ("JOBS / GROWTH RELEASE", (
        "payroll employment", "nonfarm payroll", "non-farm payroll", "jobs report",
        "employment report", "employment situation",
        "unemployment rate", "jobless claims", "weekly claims",
        "gross domestic product", "gdp report",
    )),
    ("SYSTEMIC / POLICY", (
        "tariff", "trade war", "government shutdown", "debt ceiling", "sovereign",
        "banking crisis", "credit downgrade", "sanctions", "military strike",
    )),
)

# Cyber/infrastructure events move tech and the broad market (NSA outage,
# ransomware, the FAA router ground stops). Short tokens like "nsa" MUST be
# word-boundary matched — substring matching hits "transactions".
_CYBER_TOPICS: tuple[str, ...] = (
    "nsa", "cyberattack", "cyber attack", "ransomware", "data breach",
    "hacked", "espionage", "classified network", "outage", "outages",
    "ground stop",
)

_MEDIUM_TOPICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("RATES / BONDS", ("treasury yield", "bond yield", "bond market", "treasury")),
    ("ENERGY / GEOPOLITICS", ("crude oil", "oil prices", "opec", "iran", "ukraine")),
    ("BROAD MARKET", ("s&p 500", "nasdaq", "dow jones", "stock futures", "market selloff",
                      "market sell-off", "wall street")),
    ("MEGACAP / SEMICONDUCTORS", (
        "nvidia", "semiconductor", "chip stocks", "artificial intelligence",
        "ai infrastructure", "ai spending",
    )),
    ("CORPORATE RESULTS", (
        "earnings", "guidance", "revenue miss", "revenue beats", "profit warning",
    )),
)

_COMMENTARY_WORDS = (
    "expects", "expect", "forecast", "forecasts", "projects", "projected",
    "predicts", "predict", "outlook", "sees ", "could ", "may ", "might ",
)

_PRIMARY_SOURCES = (
    "federal reserve", "u.s. bureau of labor statistics", "bureau of labor statistics",
    "bls", "u.s. treasury", "bureau of economic analysis",
)
_ESTABLISHED_SOURCES = (
    "cnbc", "marketwatch", "reuters", "associated press", "ap news", "yahoo finance",
    "yahoo qqq", "yahoo spy", "mt newswires",
    "wall street journal", "wsj", "bloomberg", "financial times", "fortune",
    "cnn", "bbc", "npr", "abc news", "cbs news", "nbc news", "axios",
    "cna", "barron's", "barrons", "the economist",
)
_SECONDARY_FINANCIAL_SOURCES = ("seeking alpha", "investing.com")

# Approximate large holdings of the two index ETFs this app trades. Static
# map, NOT live fund weights — used only to tag/boost headlines, never to
# size anything. Aliases are matched on word boundaries, case-insensitive.
_HOLDINGS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("NVDA", ("nvidia",), ("QQQ", "SPY")),
    ("AAPL", ("apple",), ("QQQ", "SPY")),
    ("MSFT", ("microsoft",), ("QQQ", "SPY")),
    ("AMZN", ("amazon",), ("QQQ", "SPY")),
    ("GOOGL", ("google", "alphabet"), ("QQQ", "SPY")),
    ("META", ("meta platforms", "meta", "facebook"), ("QQQ", "SPY")),
    ("TSLA", ("tesla",), ("QQQ", "SPY")),
    ("AVGO", ("broadcom",), ("QQQ", "SPY")),
    ("NFLX", ("netflix",), ("QQQ", "SPY")),
    ("COST", ("costco",), ("QQQ", "SPY")),
    ("AMD", ("amd", "advanced micro devices"), ("QQQ", "SPY")),
    ("ADBE", ("adobe",), ("QQQ",)),
    ("PEP", ("pepsi", "pepsico"), ("QQQ",)),
    ("CSCO", ("cisco",), ("QQQ",)),
    ("TMUS", ("t-mobile",), ("QQQ",)),
    ("QCOM", ("qualcomm",), ("QQQ",)),
    ("TXN", ("texas instruments",), ("QQQ",)),
    ("INTU", ("intuit",), ("QQQ",)),
    ("AMGN", ("amgen",), ("QQQ",)),
    ("ISRG", ("intuitive surgical",), ("QQQ",)),
    ("HON", ("honeywell",), ("QQQ",)),
    ("PLTR", ("palantir",), ("QQQ",)),
    ("MU", ("micron",), ("QQQ",)),
    ("PANW", ("palo alto networks",), ("QQQ",)),
    ("LRCX", ("lam research",), ("QQQ",)),
    ("KLAC", ("kla",), ("QQQ",)),
    ("MRVL", ("marvell",), ("QQQ",)),
    ("ARM", ("arm holdings",), ("QQQ",)),
    ("LLY", ("eli lilly",), ("SPY",)),
    ("JPM", ("jpmorgan", "jp morgan"), ("SPY",)),
    ("V", ("visa",), ("SPY",)),
    ("UNH", ("unitedhealth",), ("SPY",)),
    ("XOM", ("exxon",), ("SPY",)),
    ("MA", ("mastercard",), ("SPY",)),
    ("HD", ("home depot",), ("SPY",)),
    ("PG", ("procter & gamble", "procter and gamble"), ("SPY",)),
    ("JNJ", ("johnson & johnson", "johnson and johnson"), ("SPY",)),
    ("ABBV", ("abbvie",), ("SPY",)),
    ("BAC", ("bank of america",), ("SPY",)),
    ("KO", ("coca-cola",), ("SPY",)),
    ("WMT", ("walmart",), ("SPY",)),
    ("CRM", ("salesforce",), ("SPY",)),
    ("MRK", ("merck",), ("SPY",)),
    ("CVX", ("chevron",), ("SPY",)),
    ("ORCL", ("oracle",), ("SPY",)),
    ("DIS", ("disney",), ("SPY",)),
    ("GE", ("general electric", "ge aerospace"), ("SPY",)),
    ("CAT", ("caterpillar",), ("SPY",)),
    ("IBM", ("ibm",), ("SPY",)),
    ("NOW", ("servicenow",), ("SPY",)),
    ("UBER", ("uber",), ("SPY",)),
)

_INDEX_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("QQQ", ("qqq", "nasdaq-100", "nasdaq 100", "nasdaq")),
    ("SPY", ("spy", "s&p 500", "s&p500", "s&p")),
)


def company_name(symbol: str) -> str:
    """A human company name for a ticker, from the holdings aliases (best-effort)."""
    for ticker, aliases, _indices in _HOLDINGS:
        if ticker == symbol.upper() and aliases:
            return aliases[0].title()
    return symbol.upper()


def tag_symbols(title: str, summary: str = "") -> list[str]:
    """Tickers whose names appear in a headline (word-boundary match).

    Annotation only: a mention does not make an irrelevant story relevant,
    and it says nothing about direction or impact.
    """
    import re

    low = f"{title} {summary}".lower()
    found: list[str] = []
    for ticker, aliases, _indices in _HOLDINGS:
        if any(re.search(r"\b" + re.escape(a) + r"\b", low) for a in aliases):
            found.append(ticker)
    return found


def headline_indices(symbols: list[str], title: str) -> list[str]:
    """Index ETFs a headline plausibly relates to, from holdings + index names."""
    import re

    indices: set[str] = set()
    for ticker, _aliases, held_in in _HOLDINGS:
        if ticker in symbols:
            indices.update(held_in)
    low = title.lower()
    for index, aliases in _INDEX_ALIASES:
        if any(re.search(r"\b" + re.escape(a) + r"\b", low) for a in aliases):
            indices.add(index)
    return sorted(indices)


# Scheduled data releases are useful AT release time and stale afterwards.
# They get a hard post-publication window instead of the normal recency decay,
# so an 08:30 CPI print cannot occupy the panel at 14:00. Commentary ABOUT a
# release is ordinary news and decays normally.
_RELEASE_FEEDS = frozenset({
    "BLS PPI (official)", "BLS CPI (official)", "BLS employment (official)",
    "BLS indicators (official)", "Federal Reserve press",
})
_RELEASE_TITLE = None  # compiled lazily below


def _is_scheduled_release(item: dict[str, Any]) -> bool:
    import re

    global _RELEASE_TITLE
    if _RELEASE_TITLE is None:
        _RELEASE_TITLE = re.compile(
            r"latest numbers|producer price index|consumer price index|"
            r"employment situation|payroll employment|gross domestic product|"
            r"real earnings|job openings|fomc statement|federal reserve issues",
            re.IGNORECASE)
    if item.get("feed") in _RELEASE_FEEDS:
        return True
    return (item.get("claim_type") == "Economic release/report"
            and bool(_RELEASE_TITLE.search(item.get("title", ""))))



def _source_matches(source: str, candidates: tuple[str, ...]) -> bool:
    """Match publisher names as whole leading phrases, not arbitrary substrings."""
    import re

    normalized = re.sub(r"[^a-z0-9]+", " ", source.lower()).strip()
    for candidate in candidates:
        name = re.sub(r"[^a-z0-9]+", " ", candidate.lower()).strip()
        if normalized == name or normalized.startswith(name + " "):
            return True
    return False


def classify_headline(title: str, source: str = "", snippet: str = "") -> dict[str, str | int]:
    """Assign a transparent topic/priority label from headline text only.

    The labels are discovery heuristics—not sentiment, verified impact, or a
    trade signal. Article attribution is retained so forecasts are not confused
    with official policy decisions.
    """
    title_low = title.lower()
    low = f"{title} {snippet}".lower()
    topic = ""
    score = 0
    for label, phrases in _HIGH_TOPICS:
        if any(phrase in low for phrase in phrases):
            topic, score = label, 100
            break
    if not topic:
        import re

        if any(re.search(r"\b" + re.escape(p) + r"\b", low) for p in _CYBER_TOPICS):
            topic, score = "CYBER / INFRASTRUCTURE", 100
    if not topic:
        for label, phrases in _MEDIUM_TOPICS:
            if any(phrase in low for phrase in phrases):
                topic, score = label, 60
                break

    source_low = source.lower()
    if _source_matches(source_low, _PRIMARY_SOURCES):
        source_quality, source_quality_score = "PRIMARY", 3
    elif _source_matches(source_low, _SECONDARY_FINANCIAL_SOURCES):
        source_quality, source_quality_score = "SECONDARY FINANCIAL OUTLET", 1
    elif _source_matches(source_low, _ESTABLISHED_SOURCES):
        source_quality, source_quality_score = "ESTABLISHED", 2
    elif _source_matches(source_low, ("bank of america", "bofa")):
        source_quality, source_quality_score = "PRIMARY FOR ITS OWN VIEW", 3
    elif _source_matches(source_low, ("goldman sachs", "jpmorgan", "morgan stanley")):
        source_quality, source_quality_score = "PRIMARY FOR ITS OWN VIEW", 3
    else:
        source_quality, source_quality_score = "UNVERIFIED OUTLET", 0
    if topic == "RATES / CENTRAL BANK" and any(
        x in title_low for x in ("bofa", "bank of america")
    ):
        claim_type = "Bank forecast/commentary — not a Fed decision"
    elif topic == "RATES / CENTRAL BANK" and (
        any(x in title_low for x in ("fed official", "fed governor", "fed chair"))
        or ("fed" in title_low and any(
            verb in title_low for verb in (" says ", " said ", " backs ", " supports ", " urges ")
        ))
    ):
        claim_type = "Fed-official comment — not an FOMC decision"
    elif any(word in title_low for word in _COMMENTARY_WORDS) and any(
        name in source_low
        for name in ("bank of america", "bofa", "goldman", "jpmorgan", "morgan stanley")
    ):
        claim_type = "Bank forecast/commentary"
    elif any(name in source_low for name in (
        "goldman sachs", "jpmorgan", "morgan stanley", "bank of america", "bofa",
    )):
        claim_type = "Bank research/commentary — not an official release"
    elif topic in ("INFLATION / RELEASE", "JOBS / GROWTH RELEASE"):
        claim_type = "Economic release/report"
    else:
        claim_type = "Reported headline"

    return {
        "topic": topic or "",
        "importance": "HIGH" if score >= 100 else ("MEDIUM" if score else ""),
        "relevance_score": score,
        "claim_type": claim_type,
        "source_quality": source_quality,
        "source_quality_score": source_quality_score,
    }


def _story_subject(title: str, claim_type: str) -> str:
    """Conservative duplicate-story key for repeated syndication of one event."""
    import re

    fed_person = re.search(r"\b(?:[A-Z][a-z]+\s+)?Fed[’']s\s+([A-Z][a-z]+)\b", title)
    if fed_person:
        return "fed-person:" + fed_person.group(1).lower()
    low = title.lower()
    if "bank forecast/commentary — not a fed decision" in claim_type.lower():
        if "bank of america" in low or "bofa" in low:
            return "bofa-fed-outlook"
    return ""


class _TextOnly(HTMLParser):
    """Extract plain text from RSS descriptions without executing markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: str, limit: int = 700) -> str:
    parser = _TextOnly()
    try:
        parser.feed(unescape(value))
        text = " ".join(" ".join(parser.parts).split())
    except Exception:
        text = " ".join(unescape(value).split())
    return text[:limit]


def _parse_pubdate(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def _parse_feed(source: str, xml_text: str, max_age_hours: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return items

    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=max_age_hours)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        pub = _parse_pubdate(item.findtext("pubDate"))
        if pub is not None and (pub < cutoff or pub > now + timedelta(minutes=5)):
            continue
        publisher = (item.findtext("source") or "").strip() or source
        summary = (item.findtext("description") or "").strip()
        if not summary:
            encoded = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
            summary = (encoded or "").strip()
        item_data = {
            "source": publisher,
            "feed": source,
            "title": title,
            "summary": _plain_text(summary),
            "published": pub.isoformat() if pub else "",
            "url": (item.findtext("link") or "").strip(),
        }
        item_data.update(classify_headline(title, publisher, item_data["summary"]))
        item_data["symbols"] = tag_symbols(title, item_data["summary"])
        items.append(item_data)
    return items


def fetch_headlines(
    limit: int = 10,
    max_age_hours: int = 24,
    timeout: int = 10,
    *, status: dict | None = None,
    symbol: str | None = None,
    now: datetime | None = None,
    half_life_minutes: float = 45.0,
    release_window_minutes: float = 90.0,
    include_all: bool = False,
) -> list[dict[str, Any]]:
    """Fetch recent market-news headlines from the free RSS feeds.

    Ranking is recency-weighted: tier weight x exponential freshness decay
    (half-life ``half_life_minutes``), with a boost for stories about the
    traded index's large holdings when ``symbol`` is given. Tier alone never
    wins — an hours-old Fed story cannot outrank a fresh megacap catalyst.
    Scheduled releases (official BLS/Fed-press feeds, release-titled items)
    are dropped entirely once ``release_window_minutes`` past publication;
    the calendar, not the headline list, carries upcoming events.

    Args:
        limit: Maximum number of headlines to return.
        max_age_hours: Drop items older than this.
        timeout: Per-request timeout in seconds.
        symbol: Traded symbol (QQQ/SPY) whose holdings get a ranking boost.
        now: Reference clock (UTC); defaults to the current time.
        half_life_minutes: Freshness half-life for the recency decay.
        release_window_minutes: Post-publication lifetime of scheduled releases.
        include_all: Bypass the keyword relevance gate (source-quality gate,
            dedupe and release expiry still apply) so a model can judge
            semantic relevance downstream.

    Returns:
        List of headline dicts, highest rank first. Empty on total failure
        (never raises).
    """
    now = now or datetime.now(UTC)

    def fetch(feed):
        source, url = feed
        try:
            resp = requests.get(url, timeout=timeout, headers={"User-Agent": _UA})
            if resp.status_code != 200:
                return source, [], f"HTTP {resp.status_code}"
            # Parse the raw BYTES, not resp.text: some feeds (federalreserve.gov)
            # send a UTF-8 BOM with no charset header, so requests decodes it as
            # Latin-1 and the XML parser rejects the first character.
            ElementTree.fromstring(resp.content)
            return source, _parse_feed(source, resp.content, max_age_hours), None
        except Exception:
            return source, [], "unavailable"

    collected: list[dict[str, Any]] = []
    successes, failures = [], {}
    # One slow feed no longer adds its timeout to every other feed's latency.
    with ThreadPoolExecutor(max_workers=max(1, len(FEEDS))) as pool:
        for source, items, error in pool.map(fetch, FEEDS):
            if error:
                failures[source] = error
            else:
                successes.append(source)
            collected.extend(items)
    if status is not None:
        status.update(successful_sources=successes, failed_sources=failures,
                       fetched_at=datetime.now(UTC).isoformat(),
                      note="RSS polling, not a real-time news wire")

    # De-duplicate by canonical link when possible, otherwise by title.
    seen_titles: dict[str, dict[str, Any]] = {}
    seen_urls: dict[str, dict[str, Any]] = {}
    unique: list[dict[str, Any]] = []
    for h in collected:
        title_key = " ".join(h["title"].lower().split())
        url_key = h.get("url", "").strip().lower()
        prior = seen_titles.get(title_key) or (seen_urls.get(url_key) if url_key else None)
        if prior is not None:
            sources = prior.setdefault("also_reported_by", [])
            source = h.get("source", "")
            if source and source != prior.get("source") and source not in sources:
                sources.append(source)
            if h.get("source_quality_score", 0) > prior.get("source_quality_score", 0):
                previous_source = prior.get("source", "")
                prior.update({key: value for key, value in h.items()
                              if key not in ("also_reported_by",)})
                if previous_source and previous_source not in sources:
                    sources.append(previous_source)
            continue
        seen_titles[title_key] = h
        if url_key:
            seen_urls[url_key] = h
        unique.append(h)

    # Do not pad the list with irrelevant stories. Tiers gate relevance by
    # default; with include_all the keyword gate is bypassed so a downstream
    # model can judge semantic relevance (the NSA-outage story scored 0 under
    # keywords). Source quality, dedupe and release expiry still apply.
    keyword_relevant = [h for h in unique if h.get("relevance_score", 0)]
    relevant = unique if include_all else keyword_relevant
    # Unknown outlets are excluded by default. Preserve a specifically
    # attributed bank forecast, but label it unverified so it cannot masquerade
    # as an official Fed action or established reporting.
    qualified = [h for h in relevant if (
        h.get("source_quality_score", 0) > 0
        or h.get("claim_type") == "Bank forecast/commentary — not a Fed decision"
    )]

    symbol = (symbol or "").upper()
    expired_releases = 0
    ranked: list[dict[str, Any]] = []
    for item in qualified:
        published = None
        try:
            published = datetime.fromisoformat(str(item.get("published") or ""))
            if published.tzinfo is None:
                published = published.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            published = None
        age_min = ((now - published).total_seconds() / 60.0
                   if published is not None else None)
        scheduled = _is_scheduled_release(item)
        if scheduled and age_min is not None and age_min > release_window_minutes:
            expired_releases += 1
            continue
        # Unknown publication time cannot prove freshness; rank it last.
        effective_age = age_min if age_min is not None else max_age_hours * 60.0
        tier_weight = 3.0 if item.get("importance") == "HIGH" else 2.0
        decay = 0.5 ** (max(0.0, effective_age) / max(1.0, half_life_minutes))
        symbols = item.get("symbols") or []
        indices = headline_indices(symbols, item.get("title", ""))
        boost = 1.6 if symbol and symbol in indices else 1.0
        item = dict(item)
        item["age_minutes"] = round(age_min, 1) if age_min is not None else None
        item["scheduled_release"] = scheduled
        item["relevant_to"] = indices
        item["rank_score"] = round(tier_weight * decay * boost, 4)
        ranked.append(item)
    ranked.sort(key=lambda h: (h["rank_score"], h.get("published", "")), reverse=True)

    stories: list[dict[str, Any]] = []
    subjects: dict[str, dict[str, Any]] = {}
    for item in ranked:
        subject = _story_subject(item.get("title", ""), str(item.get("claim_type", "")))
        prior = subjects.get(subject) if subject else None
        if prior is not None:
            sources = prior.setdefault("also_reported_by", [])
            source = item.get("source", "")
            if source and source not in sources and source != prior.get("source"):
                sources.append(source)
            continue
        stories.append(item)
        if subject:
            subjects[subject] = item
    if status is not None:
        status["items_found"] = len(unique)
        status["relevant_items"] = len(keyword_relevant)
        status["qualified_items"] = len(stories)
        status["unverified_excluded"] = len(relevant) - len(qualified)
        status["expired_releases_dropped"] = expired_releases
        status["duplicate_stories_collapsed"] = len(qualified) - expired_releases - len(stories)
        status["ranking"] = (f"recency-weighted (half-life {half_life_minutes:.0f}m), "
                             f"scheduled releases expire after {release_window_minutes:.0f}m")
    return stories[:limit]
