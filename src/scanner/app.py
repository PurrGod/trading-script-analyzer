"""FastAPI surface for the scanner: /alerts, /events, /levels/{symbol}, /status."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.scanner.engine import Scanner, in_session


def create_app(scanner: Scanner, *, run_loop: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(scanner.run_forever()) if run_loop else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()

    app = FastAPI(title="GEX level scanner", lifespan=lifespan)

    @app.get("/alerts")
    def alerts():
        rows = [
            s.to_dict()
            for s in sorted(scanner.active.values(), key=lambda s: (s.ticker, s.level.price))
        ]
        return {
            "as_of": scanner.last_tick.isoformat() if scanner.last_tick else None,
            "in_session": in_session(scanner.now_fn()),
            "count": len(rows),
            "setups": rows,
        }

    @app.get("/events")
    def events(limit: int = 100, date: str = ""):
        n = max(1, min(limit, 500))
        if date:
            if scanner.events_dir is None:
                return []
            import json
            path = scanner.events_dir / f"scanner_events_{date}.jsonl"
            if not path.exists():
                return []
            rows = []
            for ln in path.read_text(encoding="utf-8").splitlines():
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
            return rows[-n:]
        return [e.to_dict() for e in list(scanner.events)[-n:]]

    @app.get("/events/dates")
    def event_dates():
        if scanner.events_dir is None or not scanner.events_dir.is_dir():
            return []
        return sorted(
            (p.stem.removeprefix("scanner_events_")
             for p in scanner.events_dir.glob("scanner_events_*.jsonl")),
            reverse=True,
        )

    @app.get("/levels/{symbol}")
    def levels(symbol: str):
        return [
            {"name": lv.name, "price": lv.price, "kind": lv.kind}
            for lv in scanner.levels_seen.get(symbol.upper(), [])
        ]

    @app.get("/status")
    def status():
        return {
            "in_session": in_session(scanner.now_fn()),
            "last_tick": scanner.last_tick.isoformat() if scanner.last_tick else None,
            "trackers": len(scanner.trackers),
            "symbols": scanner.status,
        }

    return app
