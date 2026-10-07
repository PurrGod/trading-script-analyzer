"""Does filtering to TREND (and skipping chop) give the old signals an edge?

Tests the user's hypothesis: the signals work when aligned with a trend and
fail in chop. Uses the already-computed per-signal directional data.
"""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr

D = pd.read_parquet("data/direction_test.parquet")

aligned = (((D["t"] == "CALL_BREAKOUT") & (D["regime"] == "trending_up")) |
           ((D["t"] == "PUT_BREAKOUT") & (D["regime"] == "trending_down")))
trend_bo = D["t"].isin(["CALL_BREAKOUT", "PUT_BREAKOUT"]) & D["regime"].isin(["trending_up", "trending_down"])
nonchop_bo = D["t"].isin(["CALL_BREAKOUT", "PUT_BREAKOUT"]) & (D["regime"] != "choppy")
fades = D["t"].isin(["CALL_FADE", "PUT_FADE"])


def rep(sub, label):
    if len(sub) == 0:
        print(f"  {label:<34} n=0")
        return
    hits = (sub["r30"] > 0).mean() * 100
    print(f"  {label:<34} n={len(sub):<6} dir@5={sub['r5'].mean():+.3f} "
          f"@15={sub['r15'].mean():+.3f} @30={sub['r30'].mean():+.3f} @60={sub['r60'].mean():+.3f} "
          f"hit30={hits:.0f}%  MFE={(sub['mfe']/sub['a5']).mean():.2f}x MAE={(sub['mae']/sub['a5']).mean():.2f}x")


print("=" * 108)
print("DIRECTIONAL MOVE in the signal's direction ($/share) — positive = signal was right")
print("=" * 108)
rep(D, "ALL signals")
rep(D[aligned], "ALIGNED (call-in-uptrend / put-in-downtrend)")
rep(D[trend_bo], "breakouts in TREND regimes")
rep(D[nonchop_bo], "breakouts EX-choppy")
rep(D[fades], "fades")

# ---- Same-day P&L with the tight trail, for the same subsets ----
df = load_databento("data/equs-mini-3yr", symbol="SPY")
d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
sig = pd.read_parquet("data/edge_signals.parquet")
dates = df.index.normalize().values
H, L, C = df["high"].values, df["low"].values, df["close"].values
A = df["atr5"].values
n = len(df)


def tight_sameday(i, e, is_call, tm=0.5, act=1.0, stop=1.0, hold=30):
    a0 = A[i]
    if not np.isfinite(a0) or a0 <= 0:
        return 0.0
    d0 = dates[i]
    dist = tm * a0
    a = act * a0
    tr = e - stop * a0 if is_call else e + stop * a0
    peak = e
    on = False
    for j in range(i + 1, min(i + 1 + hold, n)):
        if dates[j] != d0:
            break
        hi, lo = H[j], L[j]
        if is_call and lo <= tr:
            return tr - e
        if not is_call and hi >= tr:
            return e - tr
        peak = max(peak, hi) if is_call else min(peak, lo)
        if not on and ((is_call and peak - e >= a) or (not is_call and e - peak >= a)):
            on = True
        if on:
            ct = peak - dist if is_call else peak + dist
            tr = max(tr, ct) if is_call else min(tr, ct)
    return 0.0


sig["pnl"] = [tight_sameday(int(i), e, "CALL" in str(t))
              for i, e, t in zip(sig["i"], sig["e"], sig["t"])]
sig = sig.reset_index(drop=True)


def rep_pnl(mask, label):
    sub = sig[mask.values]
    if len(sub) == 0:
        print(f"  {label:<34} n=0")
        return
    w = int((sub["pnl"] > 0.001).sum())
    l = int((sub["pnl"] < -0.001).sum())
    wr = w / (w + l) * 100 if (w + l) else 0
    print(f"  {label:<34} n={len(sub):<6} WR={wr:4.1f}%  avg=${sub['pnl'].mean():+.4f}  total=${sub['pnl'].sum():+8.1f}")


print("\n" + "=" * 108)
print("SAME-DAY TIGHT-TRAIL P&L ($/share) — the corrected intraday measure")
print("=" * 108)
rep_pnl(pd.Series(True, index=sig.index), "ALL signals")
rep_pnl(aligned.reset_index(drop=True), "ALIGNED (call-uptrend/put-downtrend)")
rep_pnl(trend_bo.reset_index(drop=True), "breakouts in TREND regimes")
rep_pnl(nonchop_bo.reset_index(drop=True), "breakouts EX-choppy")
rep_pnl(fades.reset_index(drop=True), "fades")
