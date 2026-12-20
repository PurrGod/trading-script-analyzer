"""iTick real-time index feed (SPX …) — WebSocket quotes -> 1-minute candles.

The free tier allows one WebSocket and up to three subscriptions, and `kline@1`
over the socket is a Premium feature. So we subscribe `quote` and build the
candles ourselves: each frame carries `ld` (last) and a ms timestamp, which we
bucket by ET minute (open = first, high/low = extremes, close = last). REST
`/indices/kline` seeds the session so the chart is not empty at startup
(a few calls, within the 5/min cap).

This is an INDEX PRICE feed only — no options / GEX.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ET = ZoneInfo("America/New_York")

# US indices are served under the 'gb' region on iTick (docs: DJI$GB, SPX$GB).
INDEX_CODE = {"SPX": "SPX", "NDX": "NDX", "DJI": "DJI", "RUT": "RUT"}
_STEP = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}


def is_index(symbol: str) -> bool:
    return symbol.upper() in INDEX_CODE


def aggregate(bars: list[dict], interval: str = "5m", limit: int = 500) -> list[dict]:
    """Aggregate 1-minute candles to `interval` (off, or a higher multiple)."""
    step = _STEP.get(interval, 5) * 60
    if step <= 60:
        return list(bars)[-limit:]
    buckets: dict[int, dict] = {}
    for c in bars:
        k = c["time"] // step * step
        b = buckets.get(k)
        if b is None:
            buckets[k] = {"time": k, "open": c["open"], "high": c["high"],
                          "low": c["low"], "close": c["close"],
                          "volume": c.get("volume") or 0.0}
        else:
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["volume"] = (b.get("volume") or 0.0) + (c.get("volume") or 0.0)
    return [buckets[k] for k in sorted(buckets)][-limit:]


# ── on-disk store (backfill) read by the replay window ─────────────────────
def store_path(symbol: str, date: str, root: Path | None = None) -> Path:
    base = root or (Path(__file__).resolve().parents[2] / "data")
    return base / f"itick_{symbol.upper()}_{date}.jsonl"


def load_index_bars(symbol: str, date: str, root: Path | None = None) -> list[dict]:
    """1-minute candles for one session from the backfill store (or [])."""
    p = store_path(symbol, date, root)
    if not p.exists():
        return []
    out: list[dict] = []
    for line in p.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r.get("time"), int | float) and isinstance(r.get("close"), int | float):
            out.append({"time": int(r["time"]), "open": _f(r.get("open")),
                        "high": _f(r.get("high")), "low": _f(r.get("low")),
                        "close": float(r["close"]), "volume": _f(r.get("volume")) or 0.0})
    out.sort(key=lambda b: b["time"])
    return out


def index_bars(symbol: str, date: str, interval: str = "1m",
               root: Path | None = None) -> list[dict]:
    return aggregate(load_index_bars(symbol, date, root), interval)


class ItickIndexFeed:
    """A single index feed: REST seed + WS `quote` -> continuously built candles."""

    def __init__(self, symbol: str, api_key: str, *, base: str = "api-free.itick.org",
                 region: str = "GB", code: str | None = None):
        self.symbol = symbol.upper()
        self.code = code or INDEX_CODE.get(self.symbol, self.symbol)
        self.region = region
        self.api_key = api_key
        self.ws_url = f"wss://{base}/indices"
        self.rest_base = f"https://{base}"
        self.candles: list[dict] = []      # 1-minute candles, epoch-second `time`
        self.spot: float | None = None
        self.status = "starting"
        self._cur: dict | None = None       # the forming candle
        self._task: asyncio.Task | None = None

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def start(self) -> None:
        try:
            await asyncio.to_thread(self._seed_rest)
        except Exception as exc:  # noqa: BLE001
            self.status = f"seed failed: {str(exc)[:60]}"
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _seed_rest(self) -> None:
        r = httpx.get(f"{self.rest_base}/indices/kline",
                      params={"region": self.region, "code": self.code,
                              "kType": 1, "limit": 500},
                      headers={"token": self.api_key}, timeout=20)
        for row in r.json().get("data") or []:
            t, c = row.get("t"), row.get("c")
            if not isinstance(t, int | float) or not isinstance(c, int | float):
                continue
            minute = int(t) // 1000 // 60 * 60
            self.candles.append({"time": minute, "open": _f(row.get("o")),
                                 "high": _f(row.get("h")), "low": _f(row.get("l")),
                                 "close": float(c), "volume": _f(row.get("v")) or 0.0})
        seen = {c["time"]: c for c in self.candles}
        self.candles = [seen[k] for k in sorted(seen)]
        if self.candles:
            self.spot = self.candles[-1]["close"]

    def ingest(self, price, ts_ms) -> None:
        """Fold one quote/tick `ld` into the forming 1-minute candle."""
        if not isinstance(price, int | float) or price <= 0 or not ts_ms:
            return
        price = float(price)
        self.spot = price
        minute = int(ts_ms) // 60000 * 60
        cur = self._cur
        if cur is None or cur["time"] != minute:
            if self.candles and minute < self.candles[-1]["time"]:
                return                        # out-of-order frame; ignore
            cur = next((c for c in self.candles if c["time"] == minute), None)
            if cur is None:
                cur = {"time": minute, "open": price, "high": price,
                       "low": price, "close": price, "volume": 0.0}
                self.candles.append(cur)
            self._cur = cur
        cur["high"] = max(cur["high"], price)
        cur["low"] = min(cur["low"], price)
        cur["close"] = price

    async def _run(self) -> None:
        import websockets

        backoff = 2
        while True:
            try:
                async with websockets.connect(
                        self.ws_url, additional_headers={"token": self.api_key},
                        open_timeout=15, close_timeout=5) as ws:
                    while True:                       # drain connect + auth banners
                        m = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                        if m.get("resAc") == "auth":
                            break
                    await ws.send(json.dumps({"ac": "subscribe",
                                              "params": f"{self.code}${self.region}",
                                              "types": "quote"}))
                    self.status = "subscribed"
                    last_ping = time.monotonic()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=15)
                            d = json.loads(raw).get("data") or {}
                            if d.get("type") in ("quote", "tick") and d.get("ld") is not None:
                                self.ingest(d["ld"], d.get("t"))
                                self.status = "streaming"
                        except TimeoutError:
                            pass
                        if time.monotonic() - last_ping > 20:
                            await ws.send(json.dumps(
                                {"ac": "ping", "params": str(int(time.time() * 1000))}))
                            last_ping = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.status = f"reconnecting: {type(exc).__name__}"
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    # ── readers ────────────────────────────────────────────────────────────
    def bars(self, interval: str = "5m", limit: int = 500) -> list[dict]:
        """Candles for `interval`, aggregated from the 1-minute series."""
        return aggregate(self.candles, interval, limit)

    def chart_bars(self, interval: str = "5m", symbol: str | None = None) -> dict:
        """Shape matching `gather_chart_bars` (ts as ET-naive string tuples)."""
        sym = (symbol or self.symbol).upper()
        rows = self.bars(interval)
        out = [(datetime.fromtimestamp(c["time"], ET).strftime("%Y-%m-%d %H:%M:%S"),
                c["open"], c["high"], c["low"], c["close"]) for c in rows]
        session = (datetime.fromtimestamp(rows[-1]["time"], ET).strftime("%Y-%m-%d")
                   if rows else None)
        return {"symbol": sym, "session": session, "interval": interval,
                "bars": {sym: out}, "source": "itick"}

    def forming(self) -> dict | None:
        """The current (still-building) 1-minute candle, for a live chart update."""
        c = self._cur or (self.candles[-1] if self.candles else None)
        if not c:
            return None
        return {"time": c["time"], "open": c["open"], "high": c["high"],
                "low": c["low"], "close": c["close"]}


def _f(v):
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None
