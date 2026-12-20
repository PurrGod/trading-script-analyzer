"""Live Opening Range Breakout feed.

Usage:
    python -m src.runner.main orb              # live: watch the OR and the break
    python -m src.runner.main orb --replay     # show today's ORB at a glance

Shows the 09:30-09:45 opening range, then alerts on the first 1-min close
beyond it — with entry, stop (opposite edge), 2R target, and your confluence
checks (VWAP, RSI, POC/VAH/VAL, path ahead).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import pandas as pd

from src.engine.orb import CALL, DEFAULT_OR_MINUTES, detect_breakout, opening_range, trade_status
from src.engine.volume_profile import build_volume_profile, profile_context

C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "red": "\033[91m", "yellow": "\033[93m",
    "cyan": "\033[96m", "grey": "\033[90m", "white": "\033[97m",
    "bg_green": "\033[42m", "bg_red": "\033[41m",
}


async def _load_day(symbol: str, live: bool = True) -> pd.DataFrame:
    """Load recent 1-min bars (live) or the last cached day (replay)."""
    from src.data.history import fetch_cached, _standardize_df

    if live:
        import yfinance as yf

        raw = await asyncio.to_thread(
            lambda: yf.download(symbol, period="2d", interval="1m", auto_adjust=True, progress=False)
        )
        df = _standardize_df(raw)
    else:
        from zoneinfo import ZoneInfo

        # ET session date, never UTC: after 19:00 ET the UTC date is tomorrow.
        now_et = datetime.now(ZoneInfo("America/New_York"))
        end = now_et.strftime("%Y-%m-%d")
        start = (now_et - timedelta(days=4)).strftime("%Y-%m-%d")
        df = await fetch_cached(symbol, start, end, "1m")

    if df.empty:
        return df

    # Keep only regular hours (09:30-16:00)
    mins = df.index.hour * 60 + df.index.minute
    df = df[(mins >= 9 * 60 + 30) & (mins < 16 * 60)]
    return df


def _rsi(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    d = np.diff(closes)
    gain = np.where(d > 0, d, 0.0)
    loss = np.where(d < 0, -d, 0.0)
    ag, al = gain[-period:].mean(), loss[-period:].mean()
    if al == 0:
        return 100.0
    rs = ag / al
    return round(100 - 100 / (1 + rs), 1)


def _confluence(day: pd.DataFrame, up_to: pd.DataFrame, trade) -> list[str]:
    """Plain-English confluence checks at the breakout."""
    out: list[str] = []
    is_call = trade.direction == CALL
    close = up_to["close"].values

    # VWAP
    tp = (up_to["high"] + up_to["low"] + up_to["close"]) / 3
    vwap = float((tp * up_to["volume"]).sum() / up_to["volume"].sum()) if up_to["volume"].sum() else float(close[-1])
    aligned = (is_call and trade.entry >= vwap) or (not is_call and trade.entry <= vwap)
    out.append(f"VWAP {vwap:.2f} {'✓ aligned' if aligned else '✗ against'}")

    # RSI
    out.append(f"RSI {_rsi(close):.0f}")

    # Volume profile (today, up to the break)
    try:
        vp = build_volume_profile(up_to)
        pctx = profile_context(vp, trade.entry)
        out.append(f"POC {vp.poc:.2f} · VAH {vp.vah:.2f} · VAL {vp.val:.2f}")
        # path: is the target beyond a wall (HVN) or through thin air (LVN)?
        target = trade.target
        lo, hi = (trade.entry, target) if is_call else (target, trade.entry)
        wall = any(lo < h < hi for h in vp.hvn_levels)
        alley = any(lo < l < hi for l in vp.lvn_levels)
        if wall:
            out.append("path: ⚠ into an HVN (wall) — expect a stall")
        elif alley:
            out.append("path: ✓ clear (LVN ahead)")
        else:
            out.append("path: neutral")
    except Exception:
        pass

    return out


def _fmt_trade(symbol: str, rng, trade, day: pd.DataFrame) -> str:
    is_call = trade.direction == CALL
    color = C["bg_green"] if is_call else C["bg_red"]
    status = trade_status(day, trade)
    status_color = {"TARGET": C["green"], "STOPPED": C["red"], "OPEN": C["yellow"]}[status]

    lines = [
        f"{C['grey']}──────────────────────────────────────────────────────{C['reset']}",
        f" {C['bold']}{trade.time}{C['reset']}  {color}{C['white']} BREAKOUT {'UP' if is_call else 'DOWN'} {C['reset']}"
        f"  {C['bold']}{trade.label}{C['reset']}",
        f"   entry  {C['white']}{trade.entry:.2f}{C['reset']}   stop {C['red']}{trade.stop:.2f}{C['reset']}"
        f"   target {C['green']}{trade.target:.2f}{C['reset']}   (R:R 1:{trade.r_multiple:.2f})",
    ]
    up_to = day.loc[day.index.strftime("%H:%M") <= trade.time]
    for c in _confluence(day, up_to, trade):
        lines.append(f"   {C['dim']}{c}{C['reset']}")
    lines.append(f"   status: {status_color}{status}{C['reset']}")
    return "\n".join(lines)


async def orb_watch(symbol: str = "SPY", or_minutes: int = DEFAULT_OR_MINUTES,
                    poll: int = 15, replay: bool = False) -> None:
    import logging as _logging
    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    if replay:
        df = await _load_day(symbol, live=False)
        if df.empty:
            print(f"No data for {symbol}.")
            return
        day = df.loc[df.index.normalize() == df.index.normalize()[-1]]
        rng = opening_range(day, or_minutes)
        if rng is None:
            print("Opening range not available yet (need 15 min of data).")
            return
        print(f"\n{C['bold']}{symbol} ORB — {day.index[0].strftime('%a %b %d %Y')}{C['reset']}")
        print(f"Opening range ({rng.start}–{rng.end}):  {rng.high:.2f} – {rng.low:.2f}  (width ${rng.width:.2f})")
        tr = detect_breakout(day, rng, or_minutes)
        if tr is None:
            print(f"\n  {C['dim']}No breakout yet — price still inside the range.{C['reset']}\n")
        else:
            print(_fmt_trade(symbol, rng, tr, day))
        return

    print(f"\n{C['bold']}Live ORB — {symbol}{C['reset']}  (Ctrl+C to stop)")
    print(f"{C['dim']}Watching 09:30–09:45 range, then the first close beyond it…{C['reset']}\n")
    announced_range = announced_break = None
    while True:
        try:
            df = await _load_day(symbol, live=True)
            if not df.empty:
                today = df.index.normalize()[-1]
                day = df.loc[df.index.normalize() == today]
                rng = opening_range(day, or_minutes)
                if rng and announced_range != (rng.high, rng.low):
                    announced_range = (rng.high, rng.low)
                    print(f"{C['cyan']}Opening range {rng.start}–{rng.end}: "
                          f"{rng.high:.2f} – {rng.low:.2f}  (width ${rng.width:.2f}){C['reset']}")
                if rng:
                    tr = detect_breakout(day, rng, or_minutes)
                    if tr and announced_break != tr.time:
                        announced_break = tr.time
                        print(_fmt_trade(symbol, rng, tr, day))
        except Exception:
            pass
        await asyncio.sleep(poll)
