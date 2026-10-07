"""Directional diagnostic — do the signals predict direction (within RTH)?

Ignores exits entirely. For every signal, measures the favorable move in the
signal's direction over the next 5/15/30/60 minutes, plus MFE/MAE, all
constrained to the SAME trading day.

If the average directional move is positive, the signals carry information.
"""

import sys

import numpy as np
import pandas as pd

sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.indicators import calc_atr

DATA = sys.argv[1] if len(sys.argv) > 1 else "data/equs-mini-3yr"

print(f"Loading {DATA} …")
df = load_databento(DATA, symbol="SPY")             # RTH only
dfx = load_databento(DATA, symbol="SPY", regular_hours=False)
print("RTH hours:      ", sorted(set(df.index.hour)))
print("ALL hours:      ", sorted(set(dfx.index.hour)))
print(f"RTH bars {len(df)}  |  all bars {len(dfx)}  (pre-market bars: {len(dfx)-len(df)})")
del dfx

d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()

sig = pd.read_parquet("data/edge_signals.parquet")
dates = df.index.normalize().values
close = df["close"].values
high = df["high"].values
low = df["low"].values
atr5 = df["atr5"].values
n = len(df)

rows = []
for k, (i, e, t) in enumerate(zip(sig["i"].values, sig["e"].values, sig["t"].values)):
    i = int(i)
    is_call = "CALL" in str(t)
    sgn = 1.0 if is_call else -1.0
    day = dates[i]
    a5 = atr5[i]
    row = {"t": t, "session": sig["session"].iloc[k], "regime": sig["regime"].iloc[k],
           "at_level": bool(sig["at_level"].iloc[k]), "a5": a5}
    for h in (5, 15, 30, 60):
        j = i + h
        row[f"r{h}"] = sgn * (close[j] - e) if (j < n and dates[j] == day) else np.nan
    seg_h, seg_l = [], []
    for j in range(i + 1, min(i + 61, n)):
        if dates[j] != day:
            break
        seg_h.append(high[j])
        seg_l.append(low[j])
    if seg_h:
        row["mfe"] = max(seg_h) - e if is_call else e - min(seg_l)
        row["mae"] = e - min(seg_l) if is_call else max(seg_h) - e
    else:
        row["mfe"] = row["mae"] = np.nan
    rows.append(row)

R = pd.DataFrame(rows)
R.to_parquet("data/direction_test.parquet")


def rep(sub: pd.DataFrame, label: str) -> None:
    if len(sub) == 0:
        print(f"  {label:<30} n=0")
        return
    hits = (sub["r30"] > 0).mean() * 100 if sub["r30"].notna().any() else 0
    mfe_atr = (sub["mfe"] / sub["a5"]).mean()
    mae_atr = (sub["mae"] / sub["a5"]).mean()
    print(
        f"  {label:<26} n={len(sub):<6} "
        f"r5={sub['r5'].mean():+.3f} r15={sub['r15'].mean():+.3f} "
        f"r30={sub['r30'].mean():+.3f} r60={sub['r60'].mean():+.3f}  "
        f"MFE={mfe_atr:.2f}x MAE={mae_atr:.2f}x  hit30={hits:.0f}%"
    )


print("\n" + "=" * 100)
print("DIRECTIONAL MOVE IN THE SIGNAL'S DIRECTION ($/share) — positive = signal was right")
print("=" * 100)
rep(R, "ALL")
print("\nBy type:")
for t in ["CALL_BREAKOUT", "PUT_BREAKOUT", "CALL_FADE", "PUT_FADE"]:
    rep(R[R["t"] == t], t)
print("\nBy session:")
for s in ["open", "morning", "lunch", "afternoon", "close"]:
    rep(R[R["session"] == s], s)
print("\nBy regime:")
for g in ["trending_up", "trending_down", "choppy", "transitioning"]:
    rep(R[R["regime"] == g], g)
print("\nBy level:")
rep(R[R["at_level"]], "at_level")
rep(R[~R["at_level"]], "not_at_level")
print("\nType x session:")
for t in ["CALL_BREAKOUT", "PUT_BREAKOUT"]:
    for s in ["morning", "lunch", "afternoon", "close"]:
        rep(R[(R["t"] == t) & (R["session"] == s)], f"{t} / {s}")
