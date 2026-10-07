"""Economic calendar via FRED — today's market-moving US releases.

Requires a free FRED API key (https://fredaccount.stlouisfed.org/apikeys),
set as FRED_API_KEY in the environment or .env.

FRED gives release DATES (not exact times), so we attach a typical time hint
for the major BLS/BEA/ISM/FOMC releases.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional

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


def _time_hint(name: str) -> str:
    low = name.lower()
    for key, hint in TIME_HINTS:
        if key in low:
            return hint
    return ""


def _is_major(name: str) -> bool:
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

    start = date.today()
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

    # De-duplicate (same release can appear multiple times)
    seen: set[tuple[str, str]] = set()
    unique: List[Dict[str, str]] = []
    for e in out:
        key = (e["name"], e["date"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(e)
    return unique


def has_event_today(events: List[Dict[str, str]]) -> bool:
    """True if any returned event falls on today's date."""
    today = date.today().isoformat()
    return any(e.get("date") == today for e in events)
