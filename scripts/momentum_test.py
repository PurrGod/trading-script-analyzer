"""Does MOMENTUM state catch the start of moves that the rolling regime misses?

For each historical breakout, compute the momentum state at signal time and
measure directional move + same-day P&L (2ATR stop, 60min) for:
  - regime-aligned breakouts (the current rule)
  - momentum-aligned breakouts (the proposed override)
  - the overlap: regime=choppy BUT momentum building (the user's case)
"""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr
from src.engine.momentum import momentum_state

df = load_databento("data/equs-mini-3yr", symbol="SPY")
d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
ema9 = pd.Series(df["close"].values).ewm(span=9, adjust=False).mean().values

sig = pd.read_parquet("data/edge_signals.parquet").reset_index(drop=True)
dates = df.index.normalize().values
O, H, L, C = df["open"].values, df["high"].values, df["low"].values, df["close"].values
A = df["atr5"].values
n = len(df)

I = sig["i"].values.astype(int)
E = sig["e"].values.astype(float)
T = sig["t"].values
RG = sig["regime"].values

# momentum state at each signal time
states = []
for k in range(len(sig)):
    i = I[k]
    lo = max(0, i - 119)
    st, _ = momentum_state(O[lo:i+1], H[lo:i+1], L[lo:i+1], C[lo:i+1],
                           A[i] if A[i] > 0 else 0.5, ema9=ema9[i])
    states.append(st)
states = np.array(states)

is_call_bo = T == "CALL_BREAKOUT"
is_put_bo = T == "PUT_BREAKOUT"
regime_aligned = ((is_call_bo & (RG == "trending_up")) | (is_put_bo & (RG == "trending_down")))
mom_aligned = ((is_call_bo & (states == "building_up")) | (is_put_bo & (states == "building_down")))
either = regime_aligned | mom_aligned
choppy_but_mom = (((is_call_bo) | (is_put_bo)) & (RG == "choppy") & mom_aligned)


def fwd(k, h):
    i = I[k]
    j = i + h
    if j >= n or dates[j] != dates[i]:
        return np.nan
    d = 1.0 if "CALL" in T[k] else -1.0
    return d * (C[j] - E[k])


def pnl(k, stop_atr=2.0, hold=60):
    i, e = I[k], E[k]
    c = "CALL" in T[k]
    a0 = A[i]
    if not np.isfinite(a0) or a0 <= 0:
        return 0.0
    st = e - stop_atr * a0 if c else e + stop_atr * a0
    for j in range(i + 1, min(i + 1 + hold, n)):
        if dates[j] != dates[i]:
            break
        if (c and L[j] <= st) or (not c and H[j] >= st):
            return st - e if c else e - st
    j = min(i + hold, n - 1)
    while j > i and dates[j] != dates[i]:
        j -= 1
    return C[j] - e if c else e - C[j]


def rep(mask, label):
    idx = np.where(mask)[0]
    if len(idx) == 0:
        print(f"  {label:<42} n=0"); return
    r30 = np.array([fwd(k, 30) for k in idx]); r30 = r30[~np.isnan(r30)]
    p = np.array([pnl(k) for k in idx])
    w = int((p > 0.001).sum()); l = int((p < -0.001).sum())
    wr = w / (w + l) * 100 if (w + l) else 0
    print(f"  {label:<42} n={len(idx):<5} dir@30={np.nanmean(r30):+.4f}  "
          f"P&L WR={wr:4.1f}% avg=${p.mean():+.4f} total=${p.sum():+7.1f}")


print("=" * 104)
print("BREAKOUTS — regime filter vs momentum override (2ATR stop, 60min, same-day)")
print("=" * 104)
rep(is_call_bo | is_put_bo, "ALL breakouts")
rep(regime_aligned, "REGIME-aligned (current rule)")
rep(mom_aligned, "MOMENTUM-aligned (proposed override)")
rep(either, "EITHER (regime OR momentum)")
rep(choppy_but_mom, "  regime=CHOPPY but momentum building")
