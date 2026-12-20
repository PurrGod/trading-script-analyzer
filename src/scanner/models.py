"""Shared types for the level scanner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

PUT = "PUT"
CALL = "CALL"

# Phases exposed as setup_state on /alerts.
APPROACHING = "APPROACHING"
BROKEN = "BROKEN"
RETESTED = "RETESTED"
REJECT = "BREAK_RETEST_REJECT"
HOLD = "BREAK_RETEST_HOLD"

# Event kinds.
EV_APPROACH = "APPROACHING_LEVEL"
EV_BREAK = "BREAK"
EV_RETEST = "RETEST"
EV_INVALIDATED = "INVALIDATED"
EV_TARGET = "TARGET_REACHED"
EV_EXPIRED = "EXPIRED"


@dataclass(frozen=True)
class Level:
    name: str
    price: float
    kind: str

    @property
    def key(self) -> str:
        return f"{self.price:.2f}"


@dataclass(frozen=True)
class ScannerConfig:
    approach_pct: float = 0.0020  # heads-up when spot is within this of a level
    approach_rearm_pct: float = 0.0050  # heads-up re-arms after moving this far away
    retest_pct: float = 0.0010  # retest zone width, and the reclaim buffer
    retest_window_bars: int = 12  # 5m bars a retest may take before the break resets
    break_window_bars: int = 24  # 5m bars to wait for a first retest
    fired_expiry_bars: int = 12  # 5m bars an alert stays active
    max_bar_age_s: int = 240  # newest 1m bar older than this = stale, not evaluated
    interval_s: int = 60
    ndf_short_min: int = 5
    ndf_long_min: int = 15
    gex_top_n: int = 3  # strongest gamma strikes kept per side
    gex_min_share: float = 0.25  # a strike qualifies at >= this share of the ladder peak


@dataclass
class Setup:
    ticker: str
    level: Level
    direction: str | None
    setup_state: str
    spot: float
    ts: datetime
    ema_aligned: bool | None = None
    ema_stack: str | None = None
    ndf_5m: float | None = None
    ndf_15m: float | None = None
    ndf_5m_aligned: bool | None = None
    ndf_15m_aligned: bool | None = None
    conviction_tag: str = "PENDING"
    trade_style_hint: str | None = None
    next_target_level: float | None = None
    invalidation_level: float | None = None
    retest_extreme: float | None = None
    retests: int = 0

    def to_dict(self) -> dict:
        return {
            "ticker": self.ticker,
            "trigger_level": self.level.price,
            "level_name": self.level.name,
            "direction": self.direction,
            "spot": self.spot,
            "setup_state": self.setup_state,
            "ema_aligned": self.ema_aligned,
            "ema_stack": self.ema_stack,
            "ndf_5m": self.ndf_5m,
            "ndf_15m": self.ndf_15m,
            "ndf_5m_aligned": self.ndf_5m_aligned,
            "ndf_15m_aligned": self.ndf_15m_aligned,
            "conviction_tag": self.conviction_tag,
            "trade_style_hint": self.trade_style_hint,
            "next_target_level": self.next_target_level,
            "invalidation_level": self.invalidation_level,
            "retest_extreme": self.retest_extreme,
            "retests": self.retests,
            "timestamp": self.ts.isoformat(),
        }


@dataclass
class Event:
    kind: str
    ticker: str
    level: Level
    spot: float
    ts: datetime
    setup: Setup | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "ticker": self.ticker,
            "trigger_level": self.level.price,
            "spot": self.spot,
            "timestamp": self.ts.isoformat(),
            "note": self.note,
            "setup": self.setup.to_dict() if self.setup else None,
        }
