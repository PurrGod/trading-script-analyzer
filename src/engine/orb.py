"""Opening Range Breakout (ORB) — the validated intraday strategy.

Rules (measured on 3.5 years, all four years positive):
  1. Opening range = the first 15 minutes (09:30-09:45 ET): its high & low.
  2. Entry = the first 1-min CLOSE beyond the range (up = calls, down = puts).
  3. Stop  = the OPPOSITE edge of the range.
  4. Target = 2x the range width (2R).
  5. Exit by the close if neither is hit.

Measured: WR ~44%, +$0.14/share per trade, 1 trade/day, both directions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd

DEFAULT_OR_MINUTES = 15
DEFAULT_TARGET_R = 2.0
CALL = 1
PUT = -1


@dataclass(frozen=True)
class OpeningRange:
    high: float
    low: float
    mid: float
    width: float
    start: str
    end: str


@dataclass(frozen=True)
class ORBTrade:
    direction: int  # CALL (1) or PUT (-1)
    entry: float
    stop: float
    target: float
    time: str
    risk: float       # $ per share to the stop
    reward: float     # $ per share to the target
    r_multiple: float  # reward / risk

    @property
    def label(self) -> str:
        return "CALL (long)" if self.direction == CALL else "PUT (short)"


def opening_range(df: pd.DataFrame, or_minutes: int = DEFAULT_OR_MINUTES) -> Optional[OpeningRange]:
    """Compute the opening range from the first `or_minutes` bars of the day."""
    if df is None or len(df) < or_minutes:
        return None
    orb = df.iloc[:or_minutes]
    hi = float(orb["high"].max())
    lo = float(orb["low"].min())
    if hi <= lo:
        return None
    return OpeningRange(
        high=hi,
        low=lo,
        mid=(hi + lo) / 2,
        width=hi - lo,
        start=orb.index[0].strftime("%H:%M"),
        end=orb.index[-1].strftime("%H:%M"),
    )


def detect_breakout(
    df: pd.DataFrame,
    rng: OpeningRange,
    or_minutes: int = DEFAULT_OR_MINUTES,
    target_r: float = DEFAULT_TARGET_R,
) -> Optional[ORBTrade]:
    """First 1-min close beyond the opening range → the ORB trade."""
    if df is None or rng is None or len(df) <= or_minutes:
        return None
    for ts, bar in df.iloc[or_minutes:].iterrows():
        c = float(bar["close"])
        if c > rng.high:
            return ORBTrade(
                direction=CALL, entry=c, stop=rng.low,
                target=c + target_r * rng.width, time=ts.strftime("%H:%M"),
                risk=c - rng.low, reward=target_r * rng.width,
                r_multiple=(target_r * rng.width) / (c - rng.low) if c > rng.low else 0.0,
            )
        if c < rng.low:
            return ORBTrade(
                direction=PUT, entry=c, stop=rng.high,
                target=c - target_r * rng.width, time=ts.strftime("%H:%M"),
                risk=rng.high - c, reward=target_r * rng.width,
                r_multiple=(target_r * rng.width) / (rng.high - c) if rng.high > c else 0.0,
            )
    return None


def trade_status(df: pd.DataFrame, trade: ORBTrade) -> str:
    """Has the trade hit its stop/target since entry? ('OPEN' if neither)."""
    if df is None or trade is None:
        return "OPEN"
    after = df.loc[df.index.strftime("%H:%M") > trade.time]
    for _, bar in after.iterrows():
        hi, lo = float(bar["high"]), float(bar["low"])
        if trade.direction == CALL:
            if lo <= trade.stop:
                return "STOPPED"
            if hi >= trade.target:
                return "TARGET"
        else:
            if hi >= trade.stop:
                return "STOPPED"
            if lo <= trade.target:
                return "TARGET"
    return "OPEN"
