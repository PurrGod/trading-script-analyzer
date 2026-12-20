"""Probe GEXfocus `ws/ndf` live-stream coverage, one connection per ticker.

Diagnostic for "single-name tickers connect but receive nothing". It opens the
SAME URL the provider uses (key redacted in the output), holds each socket for
`--seconds`, and counts messages. Safe to share with the vendor — the API key is
never printed.

    poetry run python scripts/ws_ndf_probe.py
    poetry run python scripts/ws_ndf_probe.py --tickers qqq,msft --seconds 30
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ET = ZoneInfo("America/New_York")
URL = "wss://apitrading.gexfocus.app/trading/ws/ndf"
DEFAULT_TICKERS = "qqq,spy,ndx,spx,aapl,msft,amzn,googl,meta,nvda,tsla"


async def probe(api_key: str, ticker: str, seconds: float) -> dict:
    """One connection to ws/ndf; returns messages seen, first latency, close note."""
    import websockets

    url = f"{URL}?{urlencode({'key': api_key, 'ticker': ticker.lower()})}"
    t0 = time.monotonic()
    msgs, first, note, connected = 0, None, "", False
    try:
        async with websockets.connect(url, open_timeout=12, close_timeout=5) as ws:
            connected = True
            loop = asyncio.get_event_loop()
            end = loop.time() + seconds
            while loop.time() < end:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=8)
                except TimeoutError:
                    continue
                msgs += 1
                if first is None:
                    first = time.monotonic() - t0
                try:
                    json.loads(raw)
                except ValueError:
                    note = "non-JSON frame"
    except Exception as exc:  # noqa: BLE001
        note = f"{type(exc).__name__}: {str(exc)[:90]}"
    return {"ticker": ticker.upper(), "connected": connected, "msgs": msgs,
            "first_s": first, "note": note}


async def run(tickers: list[str], seconds: float, gap: float) -> list[dict]:
    out = []
    for t in tickers:
        r = await probe(_key(), t, seconds)
        out.append(r)
        await asyncio.sleep(gap)
    return out


def _key() -> str:
    import os

    from src.config import settings

    return (os.environ.get("GEXFOCUS_API_KEY", "").strip()
            or settings.gexfocus_api_key)


def main() -> None:
    ap = argparse.ArgumentParser(description="Probe GEXfocus ws/ndf coverage")
    ap.add_argument("--tickers", default=DEFAULT_TICKERS)
    ap.add_argument("--seconds", type=float, default=20.0, help="hold per ticker")
    ap.add_argument("--gap", type=float, default=3.0, help="pause between tickers")
    a = ap.parse_args()
    tickers = [t.strip() for t in a.tickers.split(",") if t.strip()]

    print(f"GEXfocus ws/ndf coverage probe — {datetime.now(ET):%Y-%m-%d %H:%M:%S %Z}")
    print(f"URL: {URL}?key=<redacted>&ticker=<T>   (one connection at a time)")
    print(f"hold {a.seconds:g}s per ticker, {a.gap:g}s between\n")

    rows = asyncio.run(run(tickers, a.seconds, a.gap))

    print(f"{'TICKER':<7}{'CONN':<6}{'MSGS':<6}{'FIRST':<8}NOTE")
    for r in rows:
        first = f"{r['first_s']:.1f}s" if r["first_s"] is not None else "-"
        print(f"{r['ticker']:<7}{('yes' if r['connected'] else 'no'):<6}"
              f"{r['msgs']:<6}{first:<8}{r['note']}")
    streaming = [r["ticker"] for r in rows if r["msgs"] > 0]
    silent = [r["ticker"] for r in rows if r["msgs"] == 0]
    print(f"\nstreaming ({len(streaming)}): {', '.join(streaming) or '(none)'}")
    print(f"silent    ({len(silent)}): {', '.join(silent) or '(none)'}")


if __name__ == "__main__":
    main()
