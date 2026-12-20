"""Backfill iTick index 1-minute candles into data/itick_<SYM>_<date>.jsonl.

iTick REST `/indices/kline` returns at most ~500 bars, ending at the `et`
timestamp, so we page backwards: each loop uses `et = oldest_bar - 1 minute`
until we reach the requested start. The free tier allows 5 REST calls/min, so
calls are paced (~13 s apart).

Usage:
    poetry run python scripts/itick_backfill.py --symbols SPX --start 2026-11-16 --end 2026-12-09
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ET = ZoneInfo("America/New_York")
CODE = {"SPX": "SPX", "NDX": "NDX", "DJI": "DJI", "RUT": "RUT"}


def _fetch(api_key: str, base: str, code: str, et_ms: int, limit: int = 500) -> list[dict]:
    r = httpx.get(f"https://{base}/indices/kline",
                  params={"region": "GB", "code": code, "kType": 1, "limit": limit,
                          "et": et_ms},
                  headers={"token": api_key}, timeout=25)
    r.raise_for_status()
    return r.json().get("data") or []


def backfill_one(api_key: str, base: str, symbol: str, start: date, end: date,
                 *, sleep: float = 13.0) -> tuple[dict[str, list[dict]], int]:
    code = CODE.get(symbol.upper(), symbol.upper())
    et = int(datetime.combine(end, dtime(23, 59), tzinfo=ET).timestamp() * 1000)
    floor = int(datetime.combine(start, dtime(0, 0), tzinfo=ET).timestamp() * 1000)
    by_day: dict[str, list[dict]] = {}
    calls = 0
    while True:
        rows = _fetch(api_key, base, code, et)
        calls += 1
        if not rows:
            break
        oldest = None
        for row in rows:
            t, c = row.get("t"), row.get("c")
            if not isinstance(t, int | float) or not isinstance(c, int | float):
                continue
            day = datetime.fromtimestamp(t / 1000, ET).strftime("%Y-%m-%d")
            by_day.setdefault(day, []).append(
                {"time": int(t) // 1000, "open": row.get("o"), "high": row.get("h"),
                 "low": row.get("l"), "close": float(c), "volume": row.get("v") or 0})
            oldest = t if oldest is None else min(oldest, t)
        if oldest is None or oldest <= floor:
            break
        et = int(oldest) - 60_000
        time.sleep(sleep)
    return by_day, calls


def main() -> None:
    ap = argparse.ArgumentParser(description="Backfill iTick index candles")
    ap.add_argument("--symbols", default="SPX")
    ap.add_argument("--start", default="", help="YYYY-MM-DD (default: 30 days ago)")
    ap.add_argument("--end", default="", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--sleep", type=float, default=13.0, help="seconds between REST calls (5/min)")
    a = ap.parse_args()

    from src.config import settings

    if not settings.itick_api_key:
        raise SystemExit("ITICK_API_KEY not set")
    base = settings.itick_base_url or "api-free.itick.org"
    today = datetime.now(ET).date()
    start = date.fromisoformat(a.start) if a.start else today - timedelta(days=30)
    end = date.fromisoformat(a.end) if a.end else today
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    for sym in [s.strip().upper() for s in a.symbols.replace(" ", ",").split(",") if s.strip()]:
        by_day, calls = backfill_one(settings.itick_api_key, base, sym, start, end,
                                     sleep=a.sleep)
        total = 0
        for day, bars in sorted(by_day.items()):
            seen = {b["time"]: b for b in bars}
            rows = [seen[k] for k in sorted(seen)]
            with (out / f"itick_{sym}_{day}.jsonl").open("w", encoding="utf-8") as fh:
                for b in rows:
                    fh.write(json.dumps(b) + "\n")
            total += len(rows)
            print(f"  {sym} {day}: {len(rows)} bars")
        print(f"{sym}: {total} bars across {len(by_day)} sessions ({calls} REST calls)")


if __name__ == "__main__":
    main()
