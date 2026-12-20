"""Standalone GEX replay web app (uvicorn src.web.replay_app:app).

Serves the replay page and `/api/replay/*` from local archives (with a vendor
history fallback for dates we did not collect). The live context dashboard is a
separate app; this one never polls live state — the page scrubs a chosen
session. Reuses the same static assets (app.js/style.css in replay mode).
"""

from __future__ import annotations

import asyncio
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

ET = ZoneInfo("America/New_York")
STATIC = Path(__file__).resolve().parent / "static"
ROOT = Path(__file__).resolve().parents[2]

# Replay "download options chain" jobs: one background subprocess per
# (symbol, date). In-memory only — a restart forgets a finished job, which is
# fine (the files it wrote remain).
_DOWNLOADS: dict[str, dict] = {}
# Replay backfill jobs (aggregate ladder + NDF/premiums from vendor history).
_BACKFILLS: dict[str, dict] = {}


def _opra_download_cmd(symbol: str, date_s: str, *, download: bool) -> list[str]:
    """`scripts/databento_opra_fetch.py` for one explicit session."""
    cmd = [sys.executable, str(ROOT / "scripts" / "databento_opra_fetch.py"),
           "--symbol", symbol.upper(), "--dates", date_s,
           "--out", str(ROOT / "data" / f"opra-{symbol.lower()}")]
    if download:
        # Force: a partial/interrupted pull must not leave a half session that a
        # re-click would skip. The cost is shown before the user confirms.
        cmd += ["--download", "--force"]
    return cmd


async def _run_opra_download(key: str, symbol: str, date_s: str, download: bool) -> None:
    """Run the fetch subprocess, streaming its log; finish as ready/done/error.

    Without `--download` it is a free cost estimate (`ready`); with it, the real
    pull (`done`). Cost is parsed from the script's "Estimated total:" line.
    """
    job = _DOWNLOADS[key]
    job["state"] = "downloading" if download else "estimating"
    try:
        proc = await asyncio.create_subprocess_exec(
            *_opra_download_cmd(symbol, date_s, download=download),
            cwd=str(ROOT), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
    except Exception as exc:  # noqa: BLE001
        job["state"] = "error"
        job["log_tail"] = [f"spawn failed: {exc}"[:200]]
        return
    lines: list[str] = []
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            break
        text = raw.decode(errors="replace").rstrip()
        if text:
            lines.append(text)
            job["log_tail"] = lines[-14:]
        m = re.search(r"Estimated total:\s*\$([0-9.]+)", text)
        if m:
            job["estimate_usd"] = float(m.group(1))
    rc = await proc.wait()
    job["returncode"] = rc
    job["state"] = ("done" if download else "ready") if rc == 0 else "error"


def create_app() -> FastAPI:
    app = FastAPI(title="GEX Replay")

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/replay/dates")
    async def dates(symbol: str = "QQQ"):
        from src.data.replay_source import list_dates

        sym = symbol.upper()
        return {"symbol": sym,
                "dates": await asyncio.to_thread(list_dates, sym),
                "today": datetime.now(ET).date().isoformat()}

    @app.get("/api/replay/frames")
    async def frames(symbol: str = "QQQ", date: str = "", scope: str = "aggregate"):
        from src.data.replay_source import frames_for

        return await asyncio.to_thread(frames_for, symbol, date, scope)

    @app.get("/api/replay/bars")
    async def bars(symbol: str = "QQQ", date: str = "", interval: str = "5m"):
        from src.data.replay_source import bars_for

        return await asyncio.to_thread(bars_for, symbol, date, interval)

    @app.get("/api/replay/dex")
    async def dex(symbol: str = "QQQ", date: str = ""):
        from src.data.replay_source import dex_for

        return await asyncio.to_thread(dex_for, symbol, date)

    @app.get("/api/replay/greeks")
    async def replay_greeks(symbol: str = "QQQ", date: str = "", greek: str = "vanna"):
        """Per-minute per-strike exposure ladder for delta / vanna / charm.

        Backs the replay ladder's GEX|DEX|VANNA|CHARM switcher. Same vendor
        history endpoint the live /api/greeks poll mirrors.
        """
        from src.data.replay_source import greeks_for

        return await asyncio.to_thread(greeks_for, symbol, date, greek)

    @app.get("/api/replay/backfill")
    async def replay_backfill_status(symbol: str = "QQQ", date: str = ""):
        """Status of the last/current aggregate-history backfill for a session."""
        key = f"{symbol.upper()}:{date}"
        return _BACKFILLS.get(key) or {"state": "idle"}

    @app.post("/api/replay/backfill")
    async def replay_backfill(symbol: str = "QQQ", date: str = ""):
        """Backfill ONE replay session's AGGREGATE ladder + NDF/premiums.

        Runs the same repair as the live GEX panel's backfill button scoped to
        `symbol`/`date`: vendor history per-minute frames are merged under the
        local archive (live 5s rows kept, stale rows dropped, missing minutes
        added). Used when a session's archive is partial (collector outage) so
        the replay scrubber covers the whole day.
        """
        sym = symbol.upper()
        d = (date or "").strip()
        if len(d) != 10 or d[4] != "-" or d[7] != "-":
            return {"ok": False, "error": "date must be YYYY-MM-DD"}
        key = f"{sym}:{d}"
        cur = _BACKFILLS.get(key)
        if cur and cur.get("state") == "running":
            return {"ok": True, "busy": True, **cur}
        job = {"state": "running", "symbol": sym, "date": d,
               "started": datetime.now(ET).isoformat(timespec="seconds")}
        _BACKFILLS[key] = job

        async def _run() -> None:
            try:
                from scripts.gex_backfill import backfill

                res = await asyncio.to_thread(
                    backfill, [sym], 1, ROOT / "data", merge=True, dates=[d])
                note = (res.get(sym) or {}).get(d) or str(res.get(sym))[:160]
                job.update({"state": "done", "note": note})
            except BaseException as exc:  # noqa: BLE001 - SystemExit when no key
                job.update({"state": "error", "error": str(exc)[:200]})

        asyncio.create_task(_run())
        return {"ok": True, **job}

    # ── local Databento OPRA options chain (data/opra-<sym>/<date>/) ─────────
    @app.get("/api/opra/symbols")
    async def opra_symbols():
        from src.data.opra import opra_symbols as _syms

        return {"symbols": await asyncio.to_thread(_syms)}

    @app.get("/api/opra/{symbol}/overview")
    async def opra_overview(symbol: str):
        from src.data.opra import opra_overview as _ov

        return await asyncio.to_thread(_ov, symbol)

    @app.get("/api/opra/{symbol}/{date}/chain")
    async def opra_chain(symbol: str, date: str):
        from src.data.opra import opra_chain as _ch

        return await asyncio.to_thread(_ch, symbol, date)

    @app.get("/api/opra/{symbol}/{date}/strikes")
    async def opra_strikes(symbol: str, date: str):
        from src.data.opra import opra_strikes as _st

        return await asyncio.to_thread(_st, symbol, date)

    @app.get("/api/opra/{symbol}/{date}/contract")
    async def opra_contract(symbol: str, date: str, raw: str, interval: str = "1m",
                            rth: bool = False):
        from src.data.opra import opra_contract as _ct

        return await asyncio.to_thread(_ct, symbol, date, raw, interval, rth)

    @app.post("/api/opra/{symbol}/{date}/webull")
    async def opra_webull(symbol: str, date: str):
        """Cache a session's 0DTE chain from Webull into the local replay store."""
        from src.data.wb_chain import collect
        return await asyncio.to_thread(collect, symbol, date, force=True)

    @app.get("/api/opra/{symbol}/{date}/download")
    async def opra_download_status(symbol: str, date: str):
        return _DOWNLOADS.get(f"{symbol.upper()}:{date}") or {"state": "idle"}

    @app.post("/api/opra/{symbol}/{date}/download")
    async def opra_download(symbol: str, date: str, action: str = "estimate"):
        key = f"{symbol.upper()}:{date}"
        job = _DOWNLOADS.get(key)
        if job and job.get("state") in ("estimating", "downloading"):
            return {"state": job["state"], "busy": True,
                    "estimate_usd": job.get("estimate_usd")}
        if action not in ("estimate", "download"):
            return {"error": "action must be 'estimate' or 'download'"}
        estimate = (job or {}).get("estimate_usd")
        _DOWNLOADS[key] = {"state": "starting", "action": action,
                           "estimate_usd": estimate, "log_tail": []}
        asyncio.create_task(
            _run_opra_download(key, symbol, date, action == "download"))
        return {"state": "starting"}

    app.mount("/", StaticFiles(directory=str(STATIC), html=True), name="static")
    return app


app = create_app()
