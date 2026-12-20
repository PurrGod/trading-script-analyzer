"""Check data freshness and bar coverage — `make check-data`.

Answers the two failure modes that look like bugs but are not:
  1. Are the shared state files being written (is `watch` alive)?
  2. Does the price feed have complete 1-minute sessions, or gaps?
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

PER_SESSION = 390  # 09:30-15:59 inclusive at 1-minute resolution


def _age_seconds(stamp: str) -> float | None:
    try:
        ts = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds()


def shared_state() -> None:
    print("SHARED STATE  (written by `watch` every 5s)")
    files = sorted(Path("data").glob("gex_live_*.json"))
    if not files:
        print("  none found — `watch` has never run, or data/ is empty\n")
        return
    for path in files:
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            print(f"  {path.name:24} unreadable ({exc})")
            continue
        age = _age_seconds(payload.get("written_at", ""))
        if age is None:
            flag, shown = "??", "unknown"
        else:
            flag = "OK " if age < 30 else "STALE"
            shown = f"{age:.0f}s"
        print(f"  {flag} {path.name:22} wrote {shown:>6} ago   "
              f"spot={payload.get('price')}   "
              f"provider={payload.get('provider')}")
    stale = any(
        (_age_seconds(json.loads(p.read_text()).get("written_at", "")) or 1e9) > 30
        for p in files if p.exists()
    )
    if stale:
        print("  -> at least one file is stale: is `watch` running?")
    print()


def bars(symbol: str = "QQQ", sessions: int = 3) -> None:
    from src.data.history import fetch_cached

    from zoneinfo import ZoneInfo

    now_et = datetime.now(ZoneInfo("America/New_York"))
    end = now_et.strftime("%Y-%m-%d")
    start = (now_et - timedelta(days=7)).strftime("%Y-%m-%d")
    print(f"BARS · {symbol}  (yfinance 1-minute)")
    try:
        df = asyncio.run(fetch_cached(symbol, start, end, "1m"))
    except Exception as exc:  # network / provider errors must not crash the check
        print(f"  fetch failed: {exc}\n")
        return
    if df.empty:
        print("  no data returned\n")
        return

    df = df.between_time("09:30", "16:00")
    days = sorted(set(df.index.strftime("%Y-%m-%d")))[-sessions:]
    for day in days:
        seg = df[df.index.strftime("%Y-%m-%d") == day]
        count = len(seg)
        flag = "OK  " if count == PER_SESSION else "GAP "
        deltas = seg.index.to_series().diff().dt.total_seconds().dropna()
        worst = int(deltas.max()) if not deltas.empty else 0
        print(f"  {flag}{day}  {count:3} bars   worst gap {worst:>4}s")
    print(f"  ({PER_SESSION} bars = complete session)\n")


def main() -> None:
    symbol = sys.argv[1] if len(sys.argv) > 1 else "QQQ"
    shared_state()
    bars(symbol)


if __name__ == "__main__":
    main()
