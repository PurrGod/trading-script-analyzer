"""ORB deep-dive: stability (by year), long/short, and filter sensitivity."""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr

DATA = sys.argv[1] if len(sys.argv) > 1 else "data/equs-mini-3yr"

df = load_databento(DATA, symbol="SPY")
d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
df["date"] = df.index.normalize()
df["tp"] = (df["high"] + df["low"] + df["close"]) / 3
df["cum_pv"] = (df["tp"] * df["volume"]).groupby(df["date"]).cumsum()
df["cum_v"] = df["volume"].groupby(df["date"]).cumsum()
df["vwap"] = df["cum_pv"] / df["cum_v"]
df["prev_close"] = df.groupby("date")["close"].transform("last").shift(1)
days = list(df.groupby("date"))


def orb(or_min=15, target_r=2.0, stop_mode="or_edge", vwap_filter=False, gap_filter=False, long_only=False, short_only=False):
    trades = []
    for date, day in days:
        if len(day) < or_min + 30:
            continue
        orb_ = day.iloc[:or_min]
        or_high, or_low = float(orb_["high"].max()), float(orb_["low"].min())
        or_mid = (or_high + or_low) / 2
        rng = or_high - or_low
        if rng <= 0:
            continue
        after = day.iloc[or_min:]
        entry = direction = eidx = None
        for k, (ts, bar) in enumerate(after.iterrows()):
            c = float(bar["close"])
            if c > or_high:
                entry, direction, eidx = c, 1, k
                break
            if c < or_low:
                entry, direction, eidx = c, -1, k
                break
        if entry is None:
            continue
        ent_bar = after.iloc[eidx]
        if long_only and direction == -1:
            continue
        if short_only and direction == 1:
            continue
        if vwap_filter:
            v = float(ent_bar["vwap"])
            if direction == 1 and entry < v:
                continue
            if direction == -1 and entry > v:
                continue
        if gap_filter:
            pc = day["prev_close"].iloc[0]
            if np.isfinite(pc):
                gap_up = float(day["open"].iloc[0]) >= pc
                if direction == 1 and not gap_up:
                    continue
                if direction == -1 and gap_up:
                    continue
        stop = or_low if direction == 1 else or_high
        if stop_mode == "atr":
            atr = float(day["atr5"].iloc[or_min + eidx])
            stop = entry - direction * (atr if np.isfinite(atr) and atr > 0 else rng)
        tgt = entry + direction * target_r * rng
        rest = after.iloc[eidx + 1 :]
        pnl = None
        for ts, bar in rest.iterrows():
            hi, lo = float(bar["high"]), float(bar["low"])
            if direction == 1 and lo <= stop:
                pnl = stop - entry
                break
            if direction == -1 and hi >= stop:
                pnl = entry - stop
                break
            if direction == 1 and hi >= tgt:
                pnl = tgt - entry
                break
            if direction == -1 and lo <= tgt:
                pnl = entry - tgt
                break
        if pnl is None:
            pnl = direction * (float(day["close"].iloc[-1]) - entry)
        trades.append({"date": date, "year": date.year, "dir": direction, "pnl": pnl})
    return pd.DataFrame(trades)


def rep(tr, label):
    if len(tr) == 0:
        print(f"  {label:<34} n=0")
        return
    w = (tr["pnl"] > 0).sum()
    l = (tr["pnl"] < 0).sum()
    wr = w / (w + l) * 100 if (w + l) else 0
    print(f"  {label:<34} n={len(tr):<5} WR={wr:4.1f}%  avg=${tr['pnl'].mean():+.4f}  total=${tr['pnl'].sum():+7.1f}")


print("=" * 90)
print("ORB (OR=15m, stop=OR edge, target=2R) — breakdowns")
print("=" * 90)
base = orb()
rep(base, "BASE (all)")
print("\nBy year:")
for y in sorted(base["year"].unique()):
    rep(base[base["year"] == y], str(y))
print("\nBy direction:")
rep(base[base["dir"] == 1], "longs")
rep(base[base["dir"] == -1], "shorts")
print("\nFilters:")
rep(orb(vwap_filter=True), "VWAP-aligned")
rep(orb(gap_filter=True), "gap-aligned")
rep(orb(target_r=1.0), "target=1R")
rep(orb(target_r=3.0), "target=3R")
rep(orb(stop_mode="atr"), "stop=1xATR")
rep(orb(or_min=30), "OR=30m")
rep(orb(or_min=5), "OR=5m")
print("\nCombos:")
rep(orb(vwap_filter=True, gap_filter=True), "VWAP + gap aligned")
rep(orb(vwap_filter=True, target_r=3.0), "VWAP-aligned, 3R")
