"""Manual trade journal — a dead-simple CSV log for live scalps.

Design goals:
  * One line per trade, written in ~5 seconds while the next setup forms.
  * No database, no server, no subscription — just a CSV you can open
    in Excel/Sheets later.
  * Auto-computes dollar P&L from option premium, quantity and direction,
    so you never do arithmetic under pressure.
  * Computes the stats that actually matter for an edge:
    win rate, expectancy, profit factor, avg win/loss, and breakdowns by
    signal type, hour, verdict and whether you followed the plan.

File location:  data/journal.csv  (override with JOURNAL_FILE or --file)
"""

from __future__ import annotations

import csv
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

_ET = ZoneInfo("America/New_York")

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

FIELDS = [
    "id",             # sequential row number
    "timestamp",      # when logged (ISO)
    "date",           # trading date YYYY-MM-DD
    "symbol",         # SPY / QQQ
    "direction",      # CALL / PUT
    "signal_type",    # CALL_BREAKOUT, PUT_FADE, MANUAL, ...
    "verdict",        # TAKE / CAUTION / SKIP (from the feed)
    "expiry",         # option expiry YYYY-MM-DD
    "strike",         # option strike
    "quantity",       # contracts
    "entry_time",     # HH:MM (ET)
    "entry_price",    # option premium paid (per share)
    "exit_time",      # HH:MM
    "exit_price",     # option premium received
    "pnl_dollars",    # auto-computed
    "pnl_pct",        # auto-computed
    "exit_reason",    # TRAIL / STOP / TARGET / TIMEOUT / MANUAL
    "session",        # open/morning/lunch/afternoon/close
    "followed_plan",  # Y / N — did you follow the mechanical rules?
    "skipped",        # Y if you only logged a signal you did NOT take
    "notes",          # free text
]


def journal_path(file: Optional[str] = None) -> Path:
    """Resolve the journal CSV path (--file > $JOURNAL_FILE > data/journal.csv)."""
    if file:
        return Path(file)
    return Path(os.environ.get("JOURNAL_FILE", "data/journal.csv"))


def session_for(entry_time: str) -> str:
    """Infer the trading session (ET) from an HH:MM string.

    open < 9:45, morning 9:45-11:00, lunch 11:00-13:30,
    afternoon 13:30-15:30, close >= 15:30.
    """
    try:
        hh, mm = (int(x) for x in entry_time.split(":")[:2])
    except (ValueError, AttributeError):
        return ""
    minutes = hh * 60 + mm
    if minutes < 9 * 60 + 45:
        return "open"
    if minutes < 11 * 60:
        return "morning"
    if minutes < 13 * 60 + 30:
        return "lunch"
    if minutes < 15 * 60 + 30:
        return "afternoon"
    return "close"


# ---------------------------------------------------------------------------
# Trade record
# ---------------------------------------------------------------------------


@dataclass
class Trade:
    """A single logged trade (or a skipped signal)."""

    symbol: str = "SPY"
    direction: str = "CALL"
    signal_type: str = "MANUAL"
    verdict: str = ""
    expiry: str = ""
    strike: float = 0.0
    quantity: int = 1
    entry_time: str = ""
    entry_price: float = 0.0
    exit_time: str = ""
    exit_price: float = 0.0
    exit_reason: str = ""
    session: str = ""
    followed_plan: str = "Y"
    skipped: str = "N"
    notes: str = ""
    # filled on write
    id: int = 0
    timestamp: str = ""
    date: str = ""
    pnl_dollars: float = 0.0
    pnl_pct: float = 0.0

    def compute_pnl(self) -> None:
        """Compute P&L for a LONG option position (calls and puts alike).

        Option premium is quoted per share; one contract = 100 shares.
        P&L = (exit - entry) * quantity * 100

        Skipped signals are the exception: we log the UNDERLYING price, not
        an option premium, so we record the raw point move instead.
        """
        if self.skipped == "Y":
            self.pnl_dollars = round(self.exit_price - self.entry_price, 2)
            self.pnl_pct = 0.0
            return
        self.pnl_dollars = round(
            (self.exit_price - self.entry_price) * self.quantity * 100, 2
        )
        if self.entry_price:
            self.pnl_pct = round(
                (self.exit_price - self.entry_price) / self.entry_price * 100, 2
            )

    def to_row(self) -> dict:
        return {f: getattr(self, f) for f in FIELDS}


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------


def load_trades(file: Optional[str] = None) -> list[Trade]:
    """Read all trades from the journal CSV (empty list if none)."""
    path = journal_path(file)
    if not path.exists():
        return []
    trades: list[Trade] = []
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            trades.append(_row_to_trade(row))
    return trades


def _row_to_trade(row: dict) -> Trade:
    def num(key: str, default=0.0) -> float:
        try:
            return float(row.get(key) or default)
        except (TypeError, ValueError):
            return default

    return Trade(
        id=int(num("id")),
        timestamp=row.get("timestamp", ""),
        date=row.get("date", ""),
        symbol=row.get("symbol", "SPY"),
        direction=row.get("direction", "CALL"),
        signal_type=row.get("signal_type", "MANUAL"),
        verdict=row.get("verdict", ""),
        expiry=row.get("expiry", ""),
        strike=num("strike"),
        quantity=int(num("quantity", 1)),
        entry_time=row.get("entry_time", ""),
        entry_price=num("entry_price"),
        exit_time=row.get("exit_time", ""),
        exit_price=num("exit_price"),
        pnl_dollars=num("pnl_dollars"),
        pnl_pct=num("pnl_pct"),
        exit_reason=row.get("exit_reason", ""),
        session=row.get("session", ""),
        followed_plan=row.get("followed_plan", "Y"),
        skipped=row.get("skipped", "N"),
        notes=row.get("notes", ""),
    )


def append_trade(trade: Trade, file: Optional[str] = None) -> Trade:
    """Append one trade to the journal, assigning id/timestamp/date + P&L."""
    path = journal_path(file)
    path.parent.mkdir(parents=True, exist_ok=True)

    existing = load_trades(file)
    trade.id = len(existing) + 1
    trade.timestamp = datetime.now(_ET).isoformat(timespec="seconds")
    if not trade.date:
        trade.date = datetime.now(_ET).strftime("%Y-%m-%d")
    if not trade.session:
        trade.session = session_for(trade.entry_time)
    trade.compute_pnl()

    is_new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if is_new:
            writer.writeheader()
        writer.writerow(trade.to_row())
    return trade


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def compute_stats(trades: Optional[list[Trade]] = None, file: Optional[str] = None) -> dict:
    """Compute the metrics that matter for judging a manual edge."""
    if trades is None:
        trades = load_trades(file)

    taken = [t for t in trades if t.skipped != "Y"]
    skipped = [t for t in trades if t.skipped == "Y"]

    pnls = [t.pnl_dollars for t in taken]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    total = sum(pnls)

    def _wr(subset: list[Trade]) -> dict:
        s_pnl = [t.pnl_dollars for t in subset]
        w = [p for p in s_pnl if p > 0]
        l = [p for p in s_pnl if p < 0]
        return {
            "count": len(subset),
            "wins": len(w),
            "losses": len(l),
            "win_rate_pct": round(len(w) / len(subset) * 100, 1) if subset else 0.0,
            "total_pnl": round(sum(s_pnl), 2),
            "avg_pnl": round(sum(s_pnl) / len(subset), 2) if subset else 0.0,
        }

    # breakdowns
    def _group(key_fn) -> dict[str, dict]:
        buckets: dict[str, list[Trade]] = {}
        for t in taken:
            buckets.setdefault(key_fn(t), []).append(t)
        return {k: _wr(v) for k, v in sorted(buckets.items())}

    stats = {
        "total_logged": len(trades),
        "taken": _wr(taken),
        "skipped": _wr(skipped) if skipped else None,
        "total_pnl": round(total, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "expectancy": round(total / len(taken), 2) if taken else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else float("inf"),
        "best_trade": round(max(pnls), 2) if pnls else 0.0,
        "worst_trade": round(min(pnls), 2) if pnls else 0.0,
        "by_signal_type": _group(lambda t: t.signal_type or "UNKNOWN"),
        "by_hour": _group(lambda t: (t.entry_time or "??")[:2] + ":00"),
        "by_verdict": _group(lambda t: t.verdict or "UNKNOWN"),
        "by_followed_plan": _group(lambda t: t.followed_plan or "?"),
        "by_exit_reason": _group(lambda t: t.exit_reason or "UNKNOWN"),
        "by_direction": _group(lambda t: t.direction or "?"),
    }
    return stats
