"""Find the exit that captures the aligned-breakout drift (same-day only)."""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr

df = load_databento("data/equs-mini-3yr", symbol="SPY")
d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
sig = pd.read_parquet("data/edge_signals.parquet").reset_index(drop=True)
dates = df.index.normalize().values
H, L, C = df["high"].values, df["low"].values, df["close"].values
A = df["atr5"].values
n = len(df)

aligned = (((sig["t"] == "CALL_BREAKOUT") & (sig["regime"] == "trending_up")) |
           ((sig["t"] == "PUT_BREAKOUT") & (sig["regime"] == "trending_down"))).values

I = sig["i"].values.astype(int)
E = sig["e"].values.astype(float)
IS_CALL = np.array(["CALL" in str(t) for t in sig["t"].values])


def _last_bar_of_day(i):
    k = i
    while k + 1 < n and dates[k + 1] == dates[i]:
        k += 1
    return k


def close_at(k, h):
    i, e, c = I[k], E[k], IS_CALL[k]
    j = i + h
    if j < n and dates[j] == dates[i]:
        return C[j] - e if c else e - C[j]
    j = _last_bar_of_day(i)
    return C[j] - e if c else e - C[j]


def with_stop(k, stop_atr, hold):
    i, e, c = I[k], E[k], IS_CALL[k]
    a0 = A[i]
    if not np.isfinite(a0) or a0 <= 0:
        return 0.0
    stop = e - stop_atr * a0 if c else e + stop_atr * a0
    for j in range(i + 1, min(i + 1 + hold, n)):
        if dates[j] != dates[i]:
            break
        if (c and L[j] <= stop) or (not c and H[j] >= stop):
            return stop - e if c else e - stop
    j = min(i + hold, n - 1)
    while j > i and dates[j] != dates[i]:
        j -= 1
    return C[j] - e if c else e - C[j]


def rep(pnls, label):
    if len(pnls) == 0:
        print(f"  {label:<36} n=0"); return
    w = int((pnls > 0.001).sum())
    l = int((pnls < -0.001).sum())
    wr = w / (w + l) * 100 if (w + l) else 0
    print(f"  {label:<36} n={len(pnls):<6} WR={wr:4.1f}%  avg=${pnls.mean():+.4f}  total=${pnls.sum():+8.1f}")


idx = np.where(aligned)[0]

print("=" * 96)
print("ALIGNED breakouts — exit variants (same-day)")
print("=" * 96)
for h in (15, 30, 60, 120, 240):
    rep(np.array([close_at(k, h) for k in idx]), f"hold {h} min")
for sa, hh in [(1.0, 60), (1.5, 60), (2.0, 60), (1.0, 120)]:
    rep(np.array([with_stop(k, sa, hh) for k in idx]), f"stop {sa}ATR, exit {hh} min")
print("\nReference: tight 0.5xATR trail on aligned → avg=-0.0122  total=-104.2")
