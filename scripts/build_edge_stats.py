"""Build a conditional edge-stats table from historical signals.

Replaces the hardcoded verdict assumptions in `watch` with real numbers.
Detects signals over a date range, resolves each with the validated tight
trail, captures context (type, session, regime, level, VWAP), and aggregates
win-rate + average P&L by dimension and key combinations.

Output: data/edge_stats.json

Usage:
    python scripts/build_edge_stats.py [DATA_DIR]
    python scripts/build_edge_stats.py data/equs-mini-3yr
    python scripts/build_edge_stats.py data/equs-mini
"""

import gc
import json
import sys
import time
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

import logging

import structlog

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
sys.path.insert(0, ".")

from src.data.databento import load_databento
from src.engine.context import add_all_context
from src.engine.indicators import calc_atr
from src.engine.levels import detect_levels, level_confluence
from src.engine.regime import detect_regime
from src.engine.signal_detector import SignalDetector

WARMUP = 100
COOLDOWN = 3
LEVEL_WINDOW = 240
LEVEL_TOL_ATR = 0.5
LEVEL_MIN_REV_ATR = 1.0
OUT = "data/edge_stats.json"

DATA_DIR = sys.argv[1] if len(sys.argv) > 1 else "data/equs-mini-3yr"
CACHE = "data/edge_signals.parquet"


def _session(mins: int) -> str:
    if mins < 9 * 60 + 45:
        return "open"
    if mins < 11 * 60:
        return "morning"
    if mins < 13 * 60 + 30:
        return "lunch"
    if mins < 15 * 60 + 30:
        return "afternoon"
    return "close"


def rss_mb() -> float:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * 4096 / 1024 / 1024
    except Exception:
        return 0.0


t0 = time.time()
print(f"Loading {DATA_DIR} …")
df = load_databento(DATA_DIR, symbol="SPY")
print(f"{len(df)} bars, {df.index.normalize().nunique()} days  (RSS {rss_mb():.0f} MB)")

d5 = df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
del d5
gc.collect()

# VWAP + above_vwap context
df = add_all_context(df)
print(f"context added  ({time.time()-t0:.0f}s)")

n = len(df)


def tight(i, e, ic, trail_mult=0.5, act=1.0, stop=1.0, hold=30):
    a0 = float(df["atr5"].iloc[i])
    if not np.isfinite(a0) or a0 <= 0:
        return 0.0
    dist = trail_mult * a0
    a = act * a0
    trail = e - stop * a0 if ic else e + stop * a0
    peak = e
    on = False
    for j in range(int(i) + 1, min(int(i) + 1 + hold, n)):
        hi = float(df["high"].iloc[j])
        lo = float(df["low"].iloc[j])
        if ic and lo <= trail:
            return trail - e
        if not ic and hi >= trail:
            return e - trail
        if ic:
            peak = max(peak, hi)
        else:
            peak = min(peak, lo)
        if not on and ((ic and peak - e >= a) or (not ic and e - peak >= a)):
            on = True
        if on:
            ct = peak - dist if ic else peak + dist
            trail = max(trail, ct) if ic else min(trail, ct)
    return 0.0


if __import__("os").path.exists(CACHE):
    records = pd.read_parquet(CACHE)
    print(f"Loaded {len(records)} cached signals")
else:
    det = SignalDetector()
    rows = []
    last = {}
    months = sorted(set(df.index.to_period("M")))
    for m in months:
        idx = np.where(df.index.to_period("M") == m)[0]
        if len(idx) == 0:
            continue
        lo = max(WARMUP, idx[0])
        hi = min(n, idx[-1] + 1)
        for i in range(lo, hi):
            w = df.iloc[i - WARMUP + 1 : i + 1]
            sigs = det.evaluate(w, "SPY")
            if not sigs:
                del w
                continue
            a5 = float(df["atr5"].iloc[i])
            levels = []
            if a5 > 0 and np.isfinite(a5):
                lw = df.iloc[max(0, i - LEVEL_WINDOW + 1) : i + 1]
                levels = detect_levels(lw["high"].values, lw["low"].values, a5,
                                       min_reversal_atr=LEVEL_MIN_REV_ATR)
                del lw
            tol = LEVEL_TOL_ATR * a5 if a5 > 0 else 0.0
            for s in sigs:
                st = s.signal_type.value
                if i - last.get(st, -999) < COOLDOWN:
                    continue
                last[st] = i
                ts = df.index[i]
                is_call = "CALL" in st
                at_level, _ = level_confluence(levels, s.entry_price, is_call, tol)
                row = df.iloc[i]
                rows.append({
                    "i": i,
                    "t": st,
                    "e": s.entry_price,
                    "a5": a5,
                    "regime": detect_regime(w).value,
                    "session": _session(ts.hour * 60 + ts.minute),
                    "at_level": bool(at_level),
                    "above_vwap": bool(row.get("above_vwap", False)),
                })
            del w
        gc.collect()
        print(f"  {m}  signals={len(rows):<6} RSS={rss_mb():.0f} MB  {time.time()-t0:.0f}s")
        if rss_mb() > 4000:
            print("  !! RSS limit"); break
    records = pd.DataFrame(rows)
    records.to_parquet(CACHE)
    print(f"Detected {len(records)} signals, cached")

records["pnl"] = [tight(i, e, "CALL" in str(t)) for i, e, t in zip(records["i"], records["e"], records["t"])]


def agg(sub: pd.DataFrame) -> dict:
    if len(sub) == 0:
        return {"n": 0, "wr": 0.0, "avg": 0.0}
    w = int((sub["pnl"] > 0.001).sum())
    l = int((sub["pnl"] < -0.001).sum())
    return {
        "n": int(len(sub)),
        "wr": round(w / (w + l) * 100, 1) if (w + l) else 0.0,
        "avg": round(float(sub["pnl"].mean()), 4),
    }


def group(keys) -> dict:
    out = {}
    for key, sub in records.groupby(keys):
        if not isinstance(key, tuple):
            key = (key,)
        out["|".join(str(k) for k in key)] = agg(sub)
    return out


stats = {
    "meta": {
        "symbol": "SPY",
        "source": DATA_DIR,
        "signals": int(len(records)),
        "days": int(df.index.normalize().nunique()),
        "overall": agg(records),
    },
    "by_type": group(["t"]),
    "by_session": group(["session"]),
    "by_regime": group(["regime"]),
    "by_level": group(["at_level"]),
    "by_type_session": group(["t", "session"]),
    "by_type_regime": group(["t", "regime"]),
    "by_type_level": group(["t", "at_level"]),
    "by_session_regime": group(["session", "regime"]),
    "by_type_session_regime": group(["t", "session", "regime"]),
}

import os

os.makedirs("data", exist_ok=True)
with open(OUT, "w") as f:
    json.dump(stats, f, indent=2)

print(f"\nWrote {OUT}  ({time.time()-t0:.0f}s, RSS {rss_mb():.0f} MB)")
print("Overall:", stats["meta"]["overall"])
