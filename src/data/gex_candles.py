"""Candles built from GEXfocus price samples (the watch's archive).

Webull's OpenAPI has no index category, so for SPX/NDX the chart can't come
from Webull. The GEXfocus stream/archive carries the underlying `price` every
few seconds, so we bucket those samples into OHLC candles. Price-only: there is
no volume, and the highs/lows are sample extremes, not exchange ticks.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ARCHIVE = Path("data")
_INTERVAL_MIN = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}


def _latest_archive(symbol: str, date: str | None = None) -> Path | None:
    if date:
        p = ARCHIVE / f"gex_archive_{symbol.upper()}_{date}.jsonl"
        return p if p.exists() else None
    files = sorted(ARCHIVE.glob(f"gex_archive_{symbol.upper()}_*.jsonl"), reverse=True)
    return Path(files[0]) if files else None


def candles_from_archive(symbol: str, interval: str = "5m", limit: int = 1200,
                         date: str | None = None) -> dict | None:
    """OHLC candles from a session's archive price samples, or None if empty."""
    path = _latest_archive(symbol, date)
    if path is None:
        return None
    step = _INTERVAL_MIN.get(interval, 5)
    buckets: dict[str, list[float]] = {}
    session = None
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        px, ts = row.get("price"), row.get("ts")
        if px is None or ts is None or not isinstance(px, int | float):
            continue
        # A frozen feed repeats the last snapshot with stale=True; bucketing it
        # drew a long flat bar run that never happened.
        if row.get("stale") is True:
            continue
        try:
            et = datetime.fromisoformat(str(ts))
        except ValueError:
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=ET)
        et = et.astimezone(ET)
        session = et.date().isoformat()
        minute = (et.hour * 60 + et.minute) // step * step
        bucket = et.replace(hour=minute // 60, minute=minute % 60,
                            second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")
        cur = buckets.get(bucket)
        if cur is None:
            buckets[bucket] = [float(px), float(px), float(px), float(px)]
        else:
            cur[1] = max(cur[1], float(px))
            cur[2] = min(cur[2], float(px))
            cur[3] = float(px)
    if not buckets:
        return None
    keys = sorted(buckets)[-limit:]
    bars = [[k, *buckets[k]] for k in keys]
    return {"bars": {symbol.upper(): bars}, "session": session,
            "partial_errors": {"source": "gexfocus price samples (no volume)"}}
