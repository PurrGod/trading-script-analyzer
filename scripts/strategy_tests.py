"""Strategy tests: (A) Opening Range Breakout, (B) overnight continuation.

Both are measured HONESTLY:
  - ORB: enters within RTH, exits same day (real intraday scalp/day trade).
  - Overnight: buys the close, sells the next open (a real, holdable trade).

P&L is in $/share of SPY, in the trade's direction.
"""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr
from src.engine.volume_profile import build_volume_profile, profile_context

DATA = sys.argv[1] if len(sys.argv) > 1 else "data/equs-mini-3yr"

print(f"Loading {DATA} …")
df = load_databento(DATA, symbol="SPY")
d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
df["date"] = df.index.normalize()
print(f"{len(df)} RTH bars, {df['date'].nunique()} days")

# VWAP per day
df["tp"] = (df["high"] + df["low"] + df["close"]) / 3
df["cum_pv"] = (df["tp"] * df["volume"]).groupby(df["date"]).cumsum()
df["cum_v"] = df["volume"].groupby(df["date"]).cumsum()
df["vwap"] = df["cum_pv"] / df["cum_v"]

days = list(df.groupby("date"))


# =====================================================================
# Strategy A — Opening Range Breakout (ORB)
# =====================================================================


def test_orb(or_min: int, stop_mode: str, target_r: float | None, exit_mode: str):
    """One trade per day: first close beyond the opening range."""
    trades = []
    for date, day in days:
        if len(day) < or_min + 30:
            continue
        orb = day.iloc[:or_min]
        or_high = float(orb["high"].max())
        or_low = float(orb["low"].min())
        or_mid = (or_high + or_low) / 2
        rng = or_high - or_low
        if rng <= 0:
            continue
        after = day.iloc[or_min:]
        entry = direction = None
        entry_idx = None
        for k, (ts, bar) in enumerate(after.iterrows()):
            c = float(bar["close"])
            if c > or_high:
                entry, direction, entry_idx = c, 1, k
                break
            if c < or_low:
                entry, direction, entry_idx = c, -1, k
                break
        if entry is None:
            continue

        atr = float(day["atr5"].iloc[or_min + entry_idx])
        if not np.isfinite(atr) or atr <= 0:
            atr = rng
        if stop_mode == "or_edge":
            stop = or_low if direction == 1 else or_high
        elif stop_mode == "or_mid":
            stop = or_mid
        else:  # atr
            stop = entry - direction * 1.0 * atr

        rest = after.iloc[entry_idx + 1 :]
        pnl = None
        for ts, bar in rest.iterrows():
            hi, lo = float(bar["high"]), float(bar["low"])
            if direction == 1 and lo <= stop:
                pnl = stop - entry
                break
            if direction == -1 and hi >= stop:
                pnl = entry - stop
                break
            if target_r is not None:
                tgt = entry + direction * target_r * rng
                if direction == 1 and hi >= tgt:
                    pnl = tgt - entry
                    break
                if direction == -1 and lo <= tgt:
                    pnl = entry - tgt
                    break
        if pnl is None:
            pnl = direction * (float(day["close"].iloc[-1]) - entry)  # exit at close
        trades.append({"date": date, "dir": direction, "pnl": pnl,
                       "entry_min": or_min + entry_idx, "atr": atr})
    return pd.DataFrame(trades)


# =====================================================================
# Strategy B — Overnight continuation (close -> next open)
# =====================================================================


def test_overnight(mode: str):
    """Buy/sell at the close, exit at the next open."""
    opens = df.groupby("date")["open"].first()
    closes = df.groupby("date")["close"].last()
    dates = list(opens.index)
    trades = []
    for k in range(1, len(dates)):
        prev, cur = dates[k - 1], dates[k]
        if mode == "day_momentum":
            if k < 2:
                continue
            d = 1 if closes[prev] >= closes[dates[k - 2]] else -1
        elif mode == "close_vs_open":
            d = 1 if closes[prev] >= opens[prev] else -1
        elif mode == "always_long":
            d = 1
        else:
            d = 0
        if d == 0:
            continue
        pnl = d * (opens[cur] - closes[prev])
        trades.append({"date": cur, "dir": d, "pnl": pnl})
    return pd.DataFrame(trades)


def report(tr: pd.DataFrame, label: str):
    if len(tr) == 0:
        print(f"  {label:<40} n=0")
        return
    w = (tr["pnl"] > 0).sum()
    l = (tr["pnl"] < 0).sum()
    wr = w / (w + l) * 100 if (w + l) else 0
    print(f"  {label:<40} n={len(tr):<5} WR={wr:4.1f}%  avg=${tr['pnl'].mean():+.4f}  "
          f"total=${tr['pnl'].sum():+8.1f}  best=${tr['pnl'].max():+.2f} worst=${tr['pnl'].min():+.2f}")


print("\n" + "=" * 100)
print("A — OPENING RANGE BREAKOUT (enter on first close beyond OR; exit same day)")
print("=" * 100)
for or_min in (5, 15, 30):
    for stop in ("or_edge", "atr"):
        for tgt in (None, 1.0, 2.0):
            tr = test_orb(or_min, stop, tgt, "close")
            report(tr, f"OR={or_min}m stop={stop} target={tgt}R")

print("\n" + "=" * 100)
print("B — OVERNIGHT CONTINUATION (close -> next open)")
print("=" * 100)
for mode in ("day_momentum", "close_vs_open", "always_long"):
    report(test_overnight(mode), f"mode={mode}")
