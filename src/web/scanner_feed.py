"""Fetch the level scanner's state (src/scanner, served on :8765) for the context window."""
from __future__ import annotations

import time

import httpx

DEFAULT_URL = "http://127.0.0.1:8765"


async def fetch_scanner_state(base_url: str = DEFAULT_URL, *, symbol: str | None = None,
                              client: httpx.AsyncClient | None = None) -> dict:
    own = client is None
    http = client or httpx.AsyncClient(timeout=3.0)
    base = base_url.rstrip("/")
    try:
        alerts = (await http.get(f"{base}/alerts")).json()
        events = (await http.get(f"{base}/events", params={"limit": 40})).json()
        status = (await http.get(f"{base}/status")).json()
        # The window symbol's level grid, so its panel can show distance-to-level
        # and an approaching read even when no setup is active.
        levels = None
        if symbol:
            try:
                levels = (await http.get(f"{base}/levels/{symbol.upper()}")).json()
            except (httpx.HTTPError, ValueError):
                levels = None
        return {"ok": True, "at": time.time(), "alerts": alerts, "events": events,
                "status": status, "levels": levels,
                "symbol": (symbol or "").upper()}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "at": time.time(), "error": type(exc).__name__,
                "hint": "start the scanner in a terminal: scanner"}
    finally:
        if own:
            await http.aclose()
