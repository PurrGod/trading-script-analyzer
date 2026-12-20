"""Scanner engine: fetch -> closed 5m candles -> per-level trackers -> alerts."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from src.scanner.bars import ET, add_emas, closed_5m, rth_only, to_et
from src.scanner.fsm import LevelTracker
from src.scanner.models import (
    EV_APPROACH,
    HOLD,
    REJECT,
    Event,
    Level,
    ScannerConfig,
    Setup,
)
from src.scanner.ndf import ndf_slope

# Notifications (terminal and webhook) fire only on a confirmed 5m reject or hold.
# Approaches are shown in the LEVEL ALERTS panel, and in the terminal when asked for.
NOTIFY_KINDS = {REJECT, HOLD}
PRINT_KINDS = NOTIFY_KINDS | {EV_APPROACH}


def in_session(now: datetime) -> bool:
    t = pd.Timestamp(now).tz_convert(ET)
    if t.weekday() >= 5:
        return False
    return (9, 30) <= (t.hour, t.minute) < (16, 0)


class Scanner:
    def __init__(
        self,
        *,
        price,
        levels,
        ndf,
        symbols,
        cfg: ScannerConfig | None = None,
        now_fn: Callable[[], datetime] | None = None,
        always_on: bool = False,
        stale_ok: bool = False,
        events_dir: Path | None = Path("data"),
    ):
        self.price = price
        self.levels = levels
        self.ndf = ndf
        self.symbols = [s.upper() for s in symbols]
        self.cfg = cfg or ScannerConfig()
        self.now_fn = now_fn or (lambda: datetime.now(UTC))
        self.always_on = always_on
        self.stale_ok = stale_ok
        self.events_dir = Path(events_dir) if events_dir is not None else None
        self.trackers: dict[tuple[str, str], LevelTracker] = {}
        self.active: dict[tuple[str, str], Setup] = {}
        self.events: deque[Event] = deque(maxlen=500)
        self.status: dict[str, dict] = {}
        self.levels_seen: dict[str, list[Level]] = {}
        self.listeners: list[Callable[[list[Event]], None]] = []
        self.last_tick: datetime | None = None

    async def tick(self) -> list[Event]:
        now = self.now_fn()
        out: list[Event] = []
        for sym in self.symbols:
            try:
                out += await self._scan(sym, now)
            except Exception as exc:  # noqa: BLE001 - one bad ticker must not stop the scan
                self.status[sym] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        self.last_tick = now
        self.events.extend(out)
        if out:
            self._persist_events(out)
            for fn in self.listeners:
                try:
                    fn(out)
                except Exception:  # noqa: BLE001 - a broken listener must not stop the scan
                    pass
        return out

    def _persist_events(self, events: list[Event]) -> None:
        if self.events_dir is None:
            return
        try:
            self.events_dir.mkdir(parents=True, exist_ok=True)
            by_day: dict[str, list[str]] = {}
            for ev in events:
                day = ev.ts.astimezone(ZoneInfo(ET)).strftime("%Y-%m-%d")
                by_day.setdefault(day, []).append(json.dumps(ev.to_dict()))
            for day, lines in by_day.items():
                path = self.events_dir / f"scanner_events_{day}.jsonl"
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
        except OSError:
            pass

    async def run_forever(self) -> None:
        while True:
            if self.always_on or in_session(self.now_fn()):
                await self.tick()
            await asyncio.sleep(self.cfg.interval_s)

    async def _scan(self, sym: str, now: datetime) -> list[Event]:
        now_ts = pd.Timestamp(now)
        raw = await self.price.bars_1m(sym)
        if raw is None or len(raw) == 0:
            self.status[sym] = {"ok": False, "error": "no bars"}
            return []
        raw = to_et(raw)
        age = (now_ts - raw.index[-1]).total_seconds()
        stale = age > self.cfg.max_bar_age_s
        spot = float(raw["close"].iloc[-1])
        self.status[sym] = {
            "ok": not stale,
            "stale": stale,
            "bar_age_s": round(age),
            "spot": spot,
            "last_bar": raw.index[-1].isoformat(),
        }
        if stale and not self.stale_ok:
            # Data stopped moving: a setup we cannot see resolve is no longer active.
            for key in [k for k in self.active if k[0] == sym]:
                self.active.pop(key, None)
            return []

        # EMAs warm up on every candle, but only the newest session is evaluated,
        # so yesterday's breaks never surface as live setups.
        bars5 = rth_only(add_emas(closed_5m(raw, now_ts)))
        if not bars5.empty:
            bars5 = bars5[bars5.index.date == bars5.index[-1].date()]
        levels = await self.levels.levels(sym, raw)
        self.levels_seen[sym] = levels
        ndf_series = self.ndf.series(sym)
        n5 = ndf_slope(ndf_series, now_ts, self.cfg.ndf_short_min)
        n15 = ndf_slope(ndf_series, now_ts, self.cfg.ndf_long_min)
        self.status[sym].update(ndf_5m=n5, ndf_15m=n15)

        out: list[Event] = []
        wanted: set[tuple[str, str]] = set()
        for lvl in levels:
            key = (sym, lvl.key)
            wanted.add(key)
            tr = self.trackers.get(key)
            fresh = tr is None
            if fresh:
                tr = self.trackers[key] = LevelTracker(sym, lvl, self.cfg)
            tr.level = lvl
            new = bars5 if tr.last_ts is None else bars5[bars5.index > tr.last_ts]
            # A tracker seen for the first time replays history silently, so a
            # restart never re-announces a break that already happened.
            out += tr.process_bars(new, levels, n5, n15, emit=not fresh)
            out += tr.process_spot(spot, now_ts, levels, n5, n15, emit=not fresh)
            setup = tr.current_setup(spot, now_ts, n5, n15)
            if setup is not None:
                self.active[key] = setup
            else:
                self.active.pop(key, None)
        for key in [k for k in self.active if k[0] == sym and k not in wanted]:
            self.active.pop(key, None)
        return out


def _px(v) -> str:
    return "-" if v is None else f"{v:g}"


def _ndf(v) -> str:
    return "n/a" if v is None else f"{v / 1e6:+,.0f}M"


def _aligned(v) -> str:
    return "n/a" if v is None else ("aligned" if v else "not aligned")


def format_event(e: Event) -> str:
    stamp = pd.Timestamp(e.ts).tz_convert(ET).strftime("%H:%M:%S")
    head = f"[{stamp} ET] {e.ticker:<5} {e.kind}"
    lvl = f"{e.level.price:g} ({e.level.name})"
    s = e.setup
    if s is None:
        return f"{head}  level {lvl}  spot {e.spot:g}  {e.note}".rstrip()
    lines = [
        f"{head}  {s.direction or 'n/a'} @ {lvl}  spot {e.spot:g}",
        f"   target {_px(s.next_target_level)} · invalidation {_px(s.invalidation_level)} · "
        f"retests {s.retests} · EMA {s.ema_stack or 'n/a'} aligned={s.ema_aligned}",
        f"   NDF 5m {_ndf(s.ndf_5m)} ({_aligned(s.ndf_5m_aligned)}) · "
        f"15m {_ndf(s.ndf_15m)} ({_aligned(s.ndf_15m_aligned)}) · {s.conviction_tag}"
        + (f" · {s.trade_style_hint}" if s.trade_style_hint else ""),
    ]
    return "\n".join(lines)


def webhook_listener(url: str) -> Callable[[list[Event]], None]:
    def send(events: list[Event]) -> None:
        for e in events:
            if e.kind in NOTIFY_KINDS:
                try:
                    httpx.post(url, json=e.to_dict(), timeout=3)
                except httpx.HTTPError:
                    pass

    return send
