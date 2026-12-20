"""Economic calendar via FRED — today's market-moving US releases.

Requires a free FRED API key (https://fredaccount.stlouisfed.org/apikeys),
set as FRED_API_KEY in the environment or .env.

FRED gives release DATES (not exact times), so we attach a typical time hint
for the major BLS/BEA/ISM/FOMC releases.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

FRED_URL = "https://api.stlouisfed.org/fred/releases/dates"

# Only surface releases that actually move the tape.
MAJOR_KEYWORDS: List[str] = [
    "consumer price index",
    "employment situation",          # NFP / jobs report
    "producer price index",
    "personal income",               # PCE
    "gross domestic product",
    "retail sales",
    "ism manufacturing",
    "ism services",
    "fomc",
    "federal open market",
    "unemployment insurance weekly claims",
    "durable goods",
    "consumer confidence",
    "nonfarm",
    "job openings",
    "new residential",
    "existing home",
    "industrial production",
    "trade balance",
    "import and export price",
]

# Typical release time (ET) by keyword. Approximate, for context only.
TIME_HINTS: List[tuple[str, str]] = [
    ("consumer price index", "08:30 ET"),
    ("employment situation", "08:30 ET"),
    ("nonfarm", "08:30 ET"),
    ("producer price index", "08:30 ET"),
    ("personal income", "08:30 ET"),
    ("gross domestic product", "08:30 ET"),
    ("retail sales", "08:30 ET"),
    ("durable goods", "08:30 ET"),
    ("unemployment insurance weekly claims", "08:30 ET"),
    ("trade balance", "08:30 ET"),
    ("import and export price", "08:30 ET"),
    ("ism manufacturing", "10:00 ET"),
    ("ism services", "10:00 ET"),
    ("consumer confidence", "10:00 ET"),
    ("job openings", "10:00 ET"),
    ("new residential", "08:30 ET"),
    ("existing home", "10:00 ET"),
    ("industrial production", "09:15 ET"),
    ("fomc", "14:00 ET"),
    ("federal open market", "14:00 ET"),
]

# ---------------------------------------------------------------------------
# Non-events — releases that publish DAILY but are NOT market catalysts.
#
# FRED treats "FOMC Press Release" as a release that updates on every business
# day (it mirrors the Fed's press-release feed), so a naive keyword match on
# "fomc" flags a phantom FOMC event seven days a week. The same applies to
# several daily data releases. We exclude them explicitly; a real FOMC decision
# arrives with an exact time via the Forex Factory source and survives filtering.
# ---------------------------------------------------------------------------
NON_EVENT_NAMES: List[str] = [
    "fomc press release",
    "federal funds data",
    "economic policy uncertainty",
    "risk-on risk-off index",
    "cboe market statistics",
    "selected interest rates",
    "foreign exchange rates",
    "temporary open market operations",
    "overnight bank funding rate",
    "secured overnight financing rate",
    "sofr averages",
    "interest rate on reserve balances",
    "commercial paper",
    "treasury inflation-indexed",
    "moody's daily",
    "ice bofa",
    "kansas city fed policy rate",
    "optimal blue mortgage",
    "standard & poors",
    "dow jones averages",
    "nasdaq daily",
    "national rates and rate caps",
    "recession indicators",
    "tri-party general collateral",
    "historical overnight ameribor",
    "euro short term rate",
    "key ecb interest rates",
    "sonia interest rate benchmark",
    "nikkei indexes",
    "coinbase cryptocurrencies",
]


def _is_non_event(name: str) -> bool:
    low = name.lower()
    return any(k in low for k in NON_EVENT_NAMES)


# Name variants that describe the SAME release — collapse them to one key.
_CANONICAL: List[tuple[str, str]] = [
    ("unemployment insurance weekly claims", "jobless claims"),
]


def _canonical_name(name: str) -> str:
    """Collapse known name variants so the same release isn't listed twice."""
    low = name.lower()
    for pattern, canon in _CANONICAL:
        if pattern in low:
            return canon
    return low


def _time_hint(name: str) -> str:
    low = name.lower()
    for key, hint in TIME_HINTS:
        if key in low:
            return hint
    return ""


def _is_major(name: str) -> bool:
    """True for a genuine, market-moving scheduled release.

    A name must match a major keyword AND not be a known daily non-event.
    """
    if _is_non_event(name):
        return False
    low = name.lower()
    return any(k in low for k in MAJOR_KEYWORDS)


def fetch_events(
    api_key: Optional[str],
    days: int = 1,
    timeout: int = 10,
) -> List[Dict[str, str]]:
    """Fetch market-moving US economic releases for today (+`days` ahead).

    Args:
        api_key: FRED API key. If falsy, returns [] (no network call).
        days: How many days ahead to include (0 = today only).
        timeout: Request timeout in seconds.

    Returns:
        List of {name, date, time} dicts for major releases, sorted by date.
        Empty list on missing key or failure (never raises).
    """
    if not api_key:
        return []

    start = datetime.now(ZoneInfo("America/New_York")).date()
    end = start + timedelta(days=days)
    params = {
        "api_key": api_key,
        "file_type": "json",
        "realtime_start": start.isoformat(),
        "realtime_end": end.isoformat(),
        "include_release_dates_with_no_data": "true",
        "sort_order": "asc",
        "limit": 1000,
    }
    try:
        resp = requests.get(FRED_URL, params=params, timeout=timeout)
        if resp.status_code != 200:
            return []
        data = resp.json()
    except Exception:
        return []

    out: List[Dict[str, str]] = []
    for item in data.get("release_dates", []):
        name = str(item.get("release_name", "")).strip()
        d = str(item.get("date", "")).strip()
        if not name or not _is_major(name):
            continue
        out.append({"name": name, "date": d, "time": _time_hint(name)})

    # De-duplicate. FRED lists the same weekly release under slightly different
    # names (e.g. "State Unemployment Insurance Weekly Claims Report" vs
    # "Unemployment Insurance Weekly Claims Report"), so collapse on a
    # canonical key of (canonical_name, date) rather than the raw name.
    seen: set[tuple[str, str]] = set()
    unique: List[Dict[str, str]] = []
    for e in out:
        key = (_canonical_name(e["name"]), e["date"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(e)
    return unique


# Routine weekly releases that are technically "major" but rarely move the
# tape on their own. They should not brand the day an EVENT DAY.
_ROUTINE_EVENTS: List[str] = [
    "weekly claims",
    "unemployment insurance weekly claims",
    "jobless claims",
    "adp weekly",
]

# Catalysts that DO define the day's character when they land.
_HIGH_IMPACT_EVENTS: List[str] = [
    "consumer price index",
    "employment situation",
    "nonfarm",
    "producer price index",
    "personal income",          # PCE
    "gross domestic product",
    "retail sales",
    "fomc",
    "federal open market",
    "interest rate decision",
    "fed",
]


def has_event_today(events: List[Dict[str, str]]) -> bool:
    """True if a *genuine* day-defining catalyst falls on today's date.

    Routine weekly prints (jobless claims, etc.) and low-impact items do NOT
    count — flagging those as "EVENT DAY" overstated the risk and skewed the
    day's read.
    """
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    for e in events:
        if e.get("date") != today:
            continue
        name = e.get("name", "").lower()
        impact = str(e.get("impact", "")).lower()
        if any(k in name for k in _ROUTINE_EVENTS) and impact != "high":
            continue
        if impact == "high":
            return True
        if any(k in name for k in _HIGH_IMPACT_EVENTS):
            return True
    return False


# ---------------------------------------------------------------------------
# Exact-time source — Forex Factory weekly calendar (key-free)
# ---------------------------------------------------------------------------

FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# Impact levels we surface. "High" always; "Medium" for USD only.
_IMPACT_KEEP = {"high", "medium"}

_UA = "Mozilla/5.0 (compatible; ScalpMasterV3/1.0)"


def _impact_rank(impact: str) -> int:
    return {"high": 3, "medium": 2, "low": 1, "holiday": 0}.get(impact.strip().lower(), 0)


# The key-free Forex Factory endpoint rate-limits aggressively (HTTP 429 and
# an HTML body). Cache the last good parse on disk so a transient limit
# degrades the calendar gracefully instead of emptying it — which previously
# caused the brief to fall back to FRED and invent a phantom FOMC event.
_FF_CACHE = os.path.join(".cache", "ff_calendar_thisweek.json")


def _fetch_ff_raw(timeout: int, status: dict | None = None) -> Optional[list]:
    """Fetch the Forex Factory weekly JSON, with a disk cache fallback."""
    import json as _json

    try:
        resp = requests.get(FF_CALENDAR_URL, timeout=timeout, headers={"User-Agent": _UA})
        if resp.status_code == 200:
            try:
                raw = resp.json()
            except Exception:
                raw = None
            if isinstance(raw, list):
                try:
                    os.makedirs(os.path.dirname(_FF_CACHE), exist_ok=True)
                    with open(_FF_CACHE, "w", encoding="utf-8") as fh:
                        _json.dump(raw, fh)
                except Exception:
                    pass
                if status is not None:
                    status.update(source="Forex Factory", mode="live", available=True,
                                  fetched_at=datetime.now(UTC).isoformat())
                return raw
        elif status is not None:
            status["last_error"] = f"HTTP {resp.status_code}"
    except Exception:
        if status is not None:
            status["last_error"] = "request failed"

    # Rate-limited / failed — fall back to the last good payload if present.
    try:
        with open(_FF_CACHE, encoding="utf-8") as fh:
            cached = _json.load(fh)
        if isinstance(cached, list):
            if status is not None:
                cache_stamp = datetime.fromtimestamp(
                    os.path.getmtime(_FF_CACHE), UTC,
                ).isoformat()
                status.update(source="Forex Factory", mode="cached", available=True,
                              cache_as_of=cache_stamp)
            return cached
    except Exception:
        pass
    if status is not None:
        status.update(source="Forex Factory", mode="unavailable", available=False)
    return None


def fetch_events_exact(
    days: int = 1,
    currencies: tuple[str, ...] = ("USD",),
    timeout: int = 10,
    min_impact: str = "medium",
    *, status: dict | None = None,
) -> List[Dict[str, str]]:
    """Fetch market-moving releases with EXACT ET times (Forex Factory).

    Key-free weekly calendar. Returns USD (and optionally other) events within
    the next `days` days, each with a real HH:MM ET time, impact, and — once
    released — forecast/previous/actual.

    Args:
        days: How many days ahead to include (0 = today only).
        currencies: Which currency tags to keep (default: USD only).
        timeout: Request timeout in seconds.
        min_impact: Lowest impact to include — "low", "medium", or "high".
            Defaults to "medium"; pass "low" to also surface minor prints
            (Housing Starts, Building Permits, etc.).

    Returns:
        List of {name, date, time, impact, forecast, previous, actual}, sorted
        by datetime. Empty on failure (never raises).
    """
    impact_floor = _impact_rank(min_impact)
    raw = _fetch_ff_raw(timeout, status)
    if not raw:
        if status is not None:
            status["selected_events"] = 0
        return []

    now = datetime.now(ZoneInfo("America/New_York"))
    horizon = now + timedelta(days=days)
    out: List[Dict[str, str]] = []

    for item in raw:
        country = str(item.get("country", "")).strip().upper()
        if country not in {c.upper() for c in currencies}:
            continue
        impact = str(item.get("impact", "")).strip()
        if _impact_rank(impact) < impact_floor or _impact_rank(impact) == 0:
            continue
        try:
            dt = datetime.fromisoformat(str(item.get("date", "")))
        except Exception:
            continue
        # Normalize to ET for the date/time fields.
        dt_et = dt.astimezone(ZoneInfo("America/New_York"))
        # Include events from today through the horizon.
        if dt_et.date() < now.date() or dt_et.date() > horizon.date():
            continue
        out.append(
            {
                "name": str(item.get("title", "")).strip(),
                "date": dt_et.date().isoformat(),
                "time": dt_et.strftime("%H:%M ET"),
                "impact": impact.lower(),
                "forecast": str(item.get("forecast", "") or "").strip(),
                "previous": str(item.get("previous", "") or "").strip(),
                "actual": str(item.get("actual", "") or "").strip(),
                "_sort": dt_et.isoformat(),
            }
        )

    out.sort(key=lambda e: e.get("_sort", ""))
    for e in out:
        e.pop("_sort", None)
    if status is not None:
        status["selected_events"] = len(out)
    return out


def merge_events(
    primary: List[Dict[str, str]],
    secondary: List[Dict[str, str]],
) -> List[Dict[str, str]]:
    """Merge two event lists, preferring entries with an exact time.

    `secondary` (exact-time) wins on name/date collisions so we don't double
    count the same release from FRED and Forex Factory.
    """
    by_key: Dict[tuple[str, str], Dict[str, str]] = {}
    for e in primary:
        by_key[(e.get("name", "").lower(), e.get("date", ""))] = e
    for e in secondary:
        by_key[(e.get("name", "").lower(), e.get("date", ""))] = e
    return sorted(by_key.values(), key=lambda e: (e.get("date", ""), e.get("time", "")))
