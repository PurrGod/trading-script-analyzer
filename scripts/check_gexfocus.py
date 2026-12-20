"""Bounded Trading API diagnostic; reads .env without printing secrets or URLs.

Run: poetry run python scripts/check_gexfocus.py --symbol SPY --seconds 20
"""

import argparse
import asyncio
import json
import logging
import os
from urllib.parse import urlencode

import httpx
import websockets
from dotenv import load_dotenv


async def check(symbol, seconds):
    load_dotenv()
    key = os.environ.get("GEXFOCUS_API_KEY", "").strip()
    if not key:
        print("GEXFOCUS_API_KEY missing. Add your Trading API key to .env.")
        return
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            response = await client.get(
                f"https://apitrading.gexfocus.app/trading/greeks/last/{symbol.lower()}",
                headers={"x-api-key": key})
            print(f"REST HTTP {response.status_code}")
            if response.status_code == 200:
                payload = response.json()
                for name in ("gex", "delta", "vanna", "charm"):
                    item = payload.get(name) or {}
                    print(f"  {name}: ts={item.get('ts_iso')} "
                          f"bars={len(item.get('bars', []))} "
                          f"net={item.get('net_exposure')}")
        except Exception:
            print("REST request failed (details suppressed to protect credentials).")
    silent = logging.Logger("gexfocus.check", level=logging.CRITICAL + 1)
    silent.addHandler(logging.NullHandler())
    query = urlencode({"key": key, "ticker": symbol.lower()})
    try:
        async with websockets.connect(
                f"wss://apitrading.gexfocus.app/trading/ws/ndf?{query}",
                logger=silent, open_timeout=10, close_timeout=3) as ws:
            print(f"WebSocket connected; waiting up to {seconds}s for a populated update…", flush=True)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + seconds
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    print("No populated message within timeout. "
                          "Re-run; the first message after connect is often an empty heartbeat.")
                    return
                try:
                    message = await asyncio.wait_for(ws.recv(), remaining)
                except TimeoutError:
                    print("No populated message within timeout. Re-run to catch "
                          "the next message (first after connect is often empty).")
                    return
                data = json.loads(message)
                # Skip heartbeats — first message after connect is often null-filled.
                if data.get("ts") is None or data.get("price") is None:
                    continue
                safe = {k: data.get(k) for k in (
                    "ticker", "ts", "ndf", "price", "fep", "gex_total",
                    "gamma_flip", "call_wall_gamma", "put_wall_gamma")}
            print(json.dumps(safe, indent=2))
    except Exception as exc:
        response = getattr(exc, "response", None)
        print(f"WebSocket failed: {type(exc).__name__}; "
              f"HTTP status={getattr(response, 'status_code', None)}. "
              "Check Trading API key/access; no URL or key printed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--seconds", type=int, default=20)
    args = parser.parse_args()
    asyncio.run(check(args.symbol, max(1, min(60, args.seconds))))
