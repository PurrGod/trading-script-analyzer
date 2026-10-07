"""When are FADES good? Condition call/put fades on RSI + VWAP stretch."""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr

df = load_databento("data/equs-mini-3yr", symbol="SPY")
sig = pd.read_parquet("data/edge_signals.parquet").reset_index(drop=True)

close = df["close"].values
n = len(df)

# RSI(14) Wilder
delta = np.diff(close, prepend=close[0])
up = pd.Series(np.where(delta > 0, delta, 0.0)).ewm(alpha=1 / 14, adjust=False).mean()
dn = pd.Series(np.where(delta < 0, -delta, 0.0)).ewm(alpha=1 / 14, adjust=False).mean()
rsi = (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50).values

# per-day VWAP
tp = (df["high"] + df["low"] + df["close"]) / 3
dates = df.index.normalize().values
cum_pv = (tp * df["volume"]).groupby(dates).cumsum()
cum_v = df["volume"].groupby(dates).cumsum()
vwap = (cum_pv / cum_v).values

I = sig["i"].values.astype(int)
E = sig["e"].values.astype(float)
T = sig["t"].values

fades = np.isin(T, ["CALL_FADE", "PUT_FADE"])
IS_CALL_FADE = T == "CALL_FADE"


def fwd(k, h):
    """direction-signed forward move: call-fade = +1, put-fade = -1."""
    i = I[k]
    j = i + h
    if j >= n or dates[j] != dates[i]:
        return np.nan
    d = 1.0 if IS_CALL_FADE[k] else -1.0
    return d * (close[j] - E[k])


def rep(idx, label):
    if len(idx) == 0:
        print(f"  {label:<34} n=0"); return
    r30 = np.array([fwd(k, 30) for k in idx])
    r30 = r30[~np.isnan(r30)]
    if len(r30) == 0:
        print(f"  {label:<34} n=0"); return
    hit = (r30 > 0).mean() * 100
    print(f"  {label:<34} n={len(idx):<5} dir@30={r30.mean():+.4f}  hit30={hit:.0f}%")


fidx = np.where(fades)[0]
print("=" * 92)
print("FADES — directional move @30min (positive = the fade paid)")
print("=" * 92)
rep(fidx, "ALL fades")
print("\n  — by RSI at signal —")
for lo, hi, lbl in [(0, 25, "deep oversold (<25)"), (25, 35, "oversold (25-35)"),
                    (35, 65, "neutral (35-65)"), (65, 75, "overbought (65-75)"),
                    (75, 101, "deep overbought (>75)")]:
    # call fades want LOW rsi; put fades want HIGH rsi -> measure "extreme in the fade's favor"
    idx = [k for k in fidx
           if (IS_CALL_FADE[k] and lo <= rsi[I[k]] < hi) or ((not IS_CALL_FADE[k]) and lo <= 100 - rsi[I[k]] < hi)]
    rep(np.array(idx), f"RSI {lbl}")

print("\n  — depth from VWAP (stretch) —")
stretch = np.array([abs(E[k] - vwap[I[k]]) for k in range(len(sig))])
for lo, hi, lbl in [(0, 0.3, "near VWAP (<0.3)"), (0.3, 0.8, "0.3-0.8"),
                    (0.8, 1.5, "0.8-1.5"), (1.5, 99, "far (>1.5)")]:
    idx = [k for k in fidx if lo <= stretch[k] < hi]
    rep(np.array(idx), f"stretch {lbl}")

print("\n  — combined: extreme RSI AND stretched —")
for rlo, rhi, slo, lbl in [(0, 35, 0.5, "RSI<35 & stretch>0.5"), (0, 35, 0.8, "RSI<35 & stretch>0.8"),
                           (0, 25, 0.5, "RSI<25 & stretch>0.5")]:
    idx = [k for k in fidx
           if ((IS_CALL_FADE[k] and rsi[I[k]] < rhi) or ((not IS_CALL_FADE[k]) and 100 - rsi[I[k]] < rhi))
           and stretch[k] > slo and (rsi[I[k]] >= rlo)]
    rep(np.array(idx), lbl)
