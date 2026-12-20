"""Standalone Swing Positioning web app (uvicorn src.web.swing_app:app).

Shows options positioning for selected expiries — gamma and delta exposure by
strike for next week / the week after / monthlies — built from vendor
``/trading/swing/gex/{ticker}?dte=N`` plus the locally stored mapa_gamma
expiry matrices.  Static page: ``swing.html`` (reuses style.css, no TUI deps).
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

STATIC = Path(__file__).resolve().parent / "static"
ROOT = Path(__file__).resolve().parents[2]
_SYM_RE = re.compile(r"^[A-Z][A-Z0-9._-]{0,9}$")


def _symbol(symbol: str) -> str:
    sym = (symbol or "SPX").strip().upper()
    if not _SYM_RE.match(sym):
        return "SPX"
    return sym


def create_app() -> FastAPI:
    app = FastAPI(title="ScalpMaster Swing Positioning")

    @app.get("/api/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/swing/expiries")
    async def expiries(symbol: str = "SPX", days: int = 21) -> dict:
        """Expiry list with per-expiry net GEX/delta summaries (for chips)."""
        from src.data.swing_source import expiry_catalog

        sym = _symbol(symbol)
        try:
            return await asyncio.to_thread(expiry_catalog, sym, horizon_days=days)
        except Exception as exc:  # noqa: BLE001
            return {"symbol": sym, "expiries": [], "spot": None,
                    "error": str(exc)[:200]}

    @app.get("/api/swing/positioning")
    async def swing_positioning(symbol: str = "SPX", expiries: str = "") -> dict:
        """Gamma/delta exposure by strike for the SELECTED expiries (combined)."""
        from src.data.swing_source import positioning

        sym = _symbol(symbol)
        chosen = [x.strip() for x in (expiries or "").split(",") if x.strip()]
        try:
            return await asyncio.to_thread(positioning, sym, chosen)
        except Exception as exc:  # noqa: BLE001
            return {"symbol": sym, "selected": chosen, "per_expiry": [],
                    "combined": None, "error": str(exc)[:200]}

    app.mount("/", StaticFiles(directory=str(STATIC), html=True), name="static")
    return app


app = create_app()
