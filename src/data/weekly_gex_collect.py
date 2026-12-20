"""Explicit one-shot bootstrap. Normal continuous collection belongs to watch."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx

from src.data.gex_expiry import normalize_expiry_map, week_start
from src.data.gexfocus import BASE, ET, SUPPORTED, normalize_maps, timestamp
from src.data.weekly_gex_store import WeeklyGexStore


async def collect_once(symbol, key, *, cache="data/gex_weekly.sqlite", ndf_history=True,
                       client=None):
    """No WebSocket, no live-state writes and no fabricated historical expiry maps."""
    symbol = symbol.upper()
    if symbol not in SUPPORTED:
        raise ValueError("Unsupported GEXFocus symbol")
    if not key:
        raise ValueError("GEXFOCUS_API_KEY is not configured")
    owned = client is None
    client = client or httpx.AsyncClient(timeout=45, follow_redirects=False)

    async def get(path, **params):
        response = await client.get(BASE+path, params=params, headers={"x-api-key": key})
        if response.status_code == 429:
            raise ValueError("GEXFocus rate limited collection; wait at least120s before retrying")
        if response.status_code != 200:
            raise ValueError(f"GEXFocus weekly collection HTTP {response.status_code}; "
                             "no cache replaced")
        return response.json()

    try:
        raw = await get(f"/mapa_gamma/last/{symbol.lower()}")
        normalize_expiry_map(raw, symbol)
        await asyncio.sleep(1.1)
        aggregate = normalize_maps(await get(f"/greeks/last/{symbol.lower()}"), symbol).get("gex")
        samples, days = [], {}
        if ndf_history:
            today = datetime.now(ET).date()
            monday = date.fromisoformat(week_start(today))
            day = monday
            while day <= today:
                if day.weekday() < 5:
                    await asyncio.sleep(1.1)
                    payload = await get("/history/ndf", ticker=symbol.lower(), date=day.isoformat(),
                                        limit=20000, every=1)
                    if (not isinstance(payload, dict) or not isinstance(payload.get("data"), list)
                            or str(payload.get("ticker", symbol)).upper() != symbol):
                        raise ValueError("Unexpected NDF history envelope")
                    rows = payload["data"]
                    for row in rows:
                        source = timestamp(row.get("ts")) if isinstance(row, dict) else None
                        if source is None or source.astimezone(ET).date() != day:
                            raise ValueError("NDF history returned an unexpected session date")
                    samples.extend(rows)
                    days[day.isoformat()] = {"rows": len(rows), "at_row_cap": len(rows) >= 20000}
                day += timedelta(days=1)
        # Conservative availability: all fetched inputs become available on completion.
        observed = datetime.now(UTC).isoformat()
        counts = await asyncio.to_thread(
            WeeklyGexStore(cache).capture, symbol, raw, aggregate=aggregate, history=samples,
            observed_at=observed,
            collector={"status": "explicit one-shot collection; watch owns continuous updates",
                       "polled_at": observed, "ndf_history": days})
        return {**counts, "ndf_days": days, "cache": str(cache)}
    finally:
        if owned:
            await client.aclose()
