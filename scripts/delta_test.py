"""Delta sweep — does CVD/delta context lift the breakout edge?

Loads a Databento `trades` CSV for SPY, computes delta profiles at each signal
bar, and measures whether any delta-derived flag (CVD divergence, absorption,
CVD trend) adds lift above the baseline on the 3.5-year signal set.

The discipline that matters: a flag only counts if it is POSITIVE EVERY YEAR.

Prerequisites:
    1. A Databento EQUS.MINI trades CSV placed in `data/` or a subdirectory.
       Expected filename: something matching `*trades*.csv` or `*EQUS*.csv`.

    2. Precomputed signal tables:
         data/edge_signals.parquet
         data/direction_test.parquet

Usage:
    python scripts/delta_test.py [TRADES_CSV_PATH]
    python scripts/delta_test.py data/equs-mini-trades/equs-mini-trades.csv
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, ".")
from src.engine.delta import (  # noqa: E402
    compute_delta_profile,
    load_trades_csv,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Try to find a trades CSV automatically, or accept it as argv[1]
TRADES_PATH = None
for arg in sys.argv[1:]:
    p = Path(arg)
    if p.exists() and p.suffix == ".csv":
        TRADES_PATH = str(p)
        break

if TRADES_PATH is None:
    # Auto-detect in data/ directories
    candidates = sorted(Path("data").rglob("*trades*.csv")) + sorted(Path("data").rglob("*EQUS*"))
    candidates = [c for c in candidates if c.suffix == ".csv"]
    if candidates:
        TRADES_PATH = str(candidates[0])

if TRADES_PATH is None:
    print("=" * 72)
    print("  NO TRADES CSV FOUND")
    print("=" * 72)
    print()
    print("This script needs a Databento EQUS.MINI trades CSV export.")
    print()
    print("To get one:")
    print("  1. Go to databento.com → Portal → Batch → New Job")
    print("  2. Dataset: EQUS.MINI    Schema: trades    Symbol: SPY")
    print("  3. Date range: match your OHLCV (e.g. 2023-03-29 to 2026-10-02)")
    print("  4. Encoding: CSV    Options: pretty_px=on, map_symbols=on")
    print("  5. Place the CSV in data/ and re-run this script.")
    print()
    print("Usage:  python scripts/delta_test.py data/equs-mini-trades.csv")
    print()
    # Exit gracefully — this is not an error, the user hasn't pulled the data yet.
    raise SystemExit(0)

print(f"Trades CSV: {TRADES_PATH}")

# ---------------------------------------------------------------------------
# Load data
# ---------------------------------------------------------------------------

print("Loading trades …")
trades = load_trades_csv(TRADES_PATH)
trades = trades[trades["symbol"] == "SPY"] if "symbol" in trades.columns else trades
print(f"  {len(trades):,} trades, {trades.index.normalize().nunique()} days")

# Sessions with at least one trade
trade_dates = set(trades.index.normalize().unique())

print("Loading signals …")
sig = pd.read_parquet("data/edge_signals.parquet")
d30 = pd.read_parquet("data/direction_test.parquet")
print(f"  {len(sig)} signals, {len(d30)} with direction data")

# Filter to days where we have trades data
bar_dates = d30["r30"].notna().values
sig["has_trades"] = [sig["i"].iloc[k] for k in range(len(sig))]  # placeholder

# Build bar-index → trade-date lookup from the OHLCV
from src.data.databento import load_databento  # noqa: E402

DATA = "data/equs-mini-3yr"
print(f"Loading OHLCV from {DATA} …")
ohlcv = load_databento(DATA, symbol="SPY")
ohlcv_dates = ohlcv.index.normalize()
print(f"  {len(ohlcv)} bars, {ohlcv_dates.nunique()} days")

# Match signal bar indices to ohlcv dates
signal_dates = [ohlcv_dates[int(sig["i"].iloc[k])] for k in range(len(sig))]
sig["date"] = signal_dates
has_trades_mask = [d in trade_dates for d in signal_dates]

# Align with direction_test
sig = sig[bar_dates].reset_index(drop=True)
d30 = d30[bar_dates].reset_index(drop=True)
has_trades_mask = [m for m, b in zip(has_trades_mask, bar_dates) if b]

sig["has_trades"] = has_trades_mask
d30["has_trades"] = has_trades_mask

print(f"  {has_trades_mask.count(True):,} / {len(sig):,} signals have trades data "
      f"({has_trades_mask.count(True) / max(len(sig), 1) * 100:.0f}%)")

# ---------------------------------------------------------------------------
# Compute CVD series (once)
# ---------------------------------------------------------------------------

print("Computing CVD series …")
cvd = trades["size"].copy()
mask_buy = trades["side"] == "B"
mask_sell = trades["side"] == "A"
cvd[mask_buy] = cvd[mask_buy]
cvd[mask_sell] = -cvd[mask_sell]
cvd[~(mask_buy | mask_sell)] = 0
cvd_series = cvd.groupby(trades.index.normalize()).cumsum()

# Precompute bar-aligned CVD values for efficiency
print("Precomputing bar-aligned CVD …")
bar_cvd = np.full(len(ohlcv), np.nan)
for i in range(len(ohlcv)):
    ts = ohlcv.index[i]
    before = cvd_series.loc[cvd_series.index <= ts]
    if len(before) > 0:
        bar_cvd[i] = float(before.iloc[-1])
    else:
        bar_cvd[i] = 0.0

# ---------------------------------------------------------------------------
# Compute delta flags per signal (only for signals with trades data)
# ---------------------------------------------------------------------------

print("Computing delta profiles for each signal …")
bar_high = ohlcv["high"].values
bar_low = ohlcv["low"].values
bar_close = ohlcv["close"].values

flags = {
    "cvd_positive": [],
    "cvd_5m_positive": [],
    "cvd_div_bull": [],
    "cvd_div_bear": [],
    "abs_up": [],
    "abs_down": [],
    "delta_cvd": [],
    "delta_5m": [],
}

for k in range(len(sig)):
    if not sig["has_trades"].iloc[k]:
        for key in flags:
            flags[key].append(np.nan)
        continue
    i = int(sig["i"].iloc[k])
    try:
        profile = compute_delta_profile(trades, cvd_series, ohlcv.index, bar_high, bar_low, i)
    except Exception:
        for key in flags:
            flags[key].append(np.nan)
        continue

    flags["cvd_positive"].append(profile.cvd > 0)
    flags["cvd_5m_positive"].append(profile.cvd_5m > 0)
    flags["cvd_div_bull"].append(profile.cvd_divergence_bullish)
    flags["cvd_div_bear"].append(profile.cvd_divergence_bearish)
    flags["abs_up"].append(profile.absorption_up)
    flags["abs_down"].append(profile.absorption_down)
    flags["delta_cvd"].append(profile.cvd)
    flags["delta_5m"].append(profile.cvd_5m)

for key in flags:
    d30[key] = flags[key]

# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

d30["is_bo"] = d30["t"].str.contains("BREAKOUT")
d30["is_call"] = d30["t"].str.contains("CALL")

# Baseline: all breakouts WITH trades data
bo = d30[(d30["is_bo"]) & (d30["has_trades"])].copy()
if len(bo) == 0:
    print("\nNo breakouts with trades data. Check that the trades CSV date range")
    print("covers the same period as the OHLCV data and edge_signals.parquet.")
    raise SystemExit(1)

base = bo["r30"].mean()
print(f"\n{'='*90}")
print(
    f"BREAKOUT BASELINE (with trades): n={len(bo)} "
    f"hit={(bo['r30'] > 0).mean() * 100:.1f}% avg={base:+.4f}"
)
print(f"{'='*90}")


def lift_label(s: pd.Series, name: str) -> str:
    sub = s[s.notna()]
    if len(sub) == 0:
        return f"  {name:<25} n=0 (no data)"
    avg = sub["r30"].mean()
    lift = avg - base
    hit = (sub["r30"] > 0).mean() * 100
    return (
        f"  {name:<25} n={len(sub):<6} keep={len(sub) / len(bo) * 100:3.0f}% "
        f"hit={hit:4.1f}% avg={avg:+.4f} lift={lift:+.4f}"
    )


print("\n=== SINGLE DELTA FLAGS (all breakouts with trades) ===")
print(f"  {'Flag':<25} {'n':<6} {'keep':>4} {'hit':>6} {'avg':>7} {'lift':>7}")
print(f"  {'─'*24} {'─'*6} {'─'*4} {'─'*6} {'─'*7} {'─'*7}")

_true = lambda col: col.fillna(False).astype(bool)  # noqa: E731

# CVD positive = cumulative buying
cvd_pos = bo[_true(bo["cvd_positive"])]
print(lift_label(cvd_pos, "CVD > 0 (buying)"))

# CVD 5-min positive
cvd_5m_pos = bo[_true(bo["cvd_5m_positive"])]
print(lift_label(cvd_5m_pos, "5-min delta > 0"))

# Bullish divergence → good for calls
div_bull = bo[_true(bo["cvd_div_bull"])]
print(lift_label(div_bull, "Bullish divergence"))

# Bearish divergence → good for puts
div_bear = bo[_true(bo["cvd_div_bear"])]
print(lift_label(div_bear, "Bearish divergence"))

# Absorption up (support)
abs_up = bo[_true(bo["abs_up"])]
print(lift_label(abs_up, "Absorption UP (support)"))

# Absorption down (resistance)
abs_down = bo[_true(bo["abs_down"])]
print(lift_label(abs_down, "Absorption DOWN (resist)"))

# Any divergence
any_div = bo[_true(bo["cvd_div_bull"]) | _true(bo["cvd_div_bear"])]
print(lift_label(any_div, "Any divergence"))

# Any absorption
any_abs = bo[_true(bo["abs_up"]) | _true(bo["abs_down"])]
print(lift_label(any_abs, "Any absorption"))

# Directional: CVD aligned with signal direction
bo["delta_aligned"] = (
    (bo["is_call"] & _true(bo["cvd_positive"]))
    | (~bo["is_call"] & ~_true(bo["cvd_positive"]))
)
print(lift_label(bo[_true(bo["delta_aligned"])], "CVD aligned w/ signal"))

# 5-min delta aligned with signal direction
bo["delta_5m_aligned"] = (
    (bo["is_call"] & _true(bo["cvd_5m_positive"]))
    | (~bo["is_call"] & ~_true(bo["cvd_5m_positive"]))
)
print(lift_label(bo[_true(bo["delta_5m_aligned"])], "5m delta aligned w/ signal"))

# CVD divergence aligned with signal
bo["div_aligned"] = (
    (bo["is_call"] & _true(bo["cvd_div_bull"]))
    | (~bo["is_call"] & _true(bo["cvd_div_bear"]))
)
print(lift_label(bo[_true(bo["div_aligned"])], "Div aligned w/ signal"))

# Absorption aligned with signal
bo["abs_aligned"] = (
    (bo["is_call"] & _true(bo["abs_up"]))
    | (~bo["is_call"] & _true(bo["abs_down"]))
)
print(lift_label(bo[_true(bo["abs_aligned"])], "Absorption aligned"))

# ---------------------------------------------------------------------------
# Per-year stability (the real test)
# ---------------------------------------------------------------------------

years = np.array([pd.Timestamp(x).year for x in ohlcv.index])
bo["year"] = [years[int(sig["i"].iloc[k])] if int(sig["i"].iloc[k]) < len(years) else 0
              for k in bo.index]

print("\n=== PER-YEAR STABILITY ===")
combos = [
    ("CVD aligned", bo["delta_aligned"]),
    ("5m delta aligned", bo["delta_5m_aligned"]),
    ("Divergence aligned", bo["div_aligned"]),
    ("Absorption aligned", bo["abs_aligned"]),
]
for label, mask in combos:
    print(f"\n  {label}:")
    any_pos = False
    for y in sorted(bo["year"].unique()):
        if y == 0:
            continue
        sy = bo[bo["year"] == y]
        st = sy[mask]
        if len(sy) == 0:
            continue
        any_pos = True
        if len(st) == 0:
            print(f"    {y}  n=0 (no signals)")
            continue
        print(
            f"    {y}  base n={len(sy):<5} avg={sy['r30'].mean():+.4f}  |  "
            f"flag n={len(st):<5} avg={st['r30'].mean():+.4f} "
            f"hit={(st['r30'] > 0).mean() * 100:.1f}%"
        )
    if not any_pos:
        print("    (no year data)")

# ---------------------------------------------------------------------------
# Stack test: CORE + best delta flags
# ---------------------------------------------------------------------------

print("\n=== CORE + DELTA STACKS ===")
# Build CORE filter (regime + session + VWAP, same as filter_sweep.py)
reg = (bo["is_call"] & (bo["regime"] == "trending_up")) | (
    ~bo["is_call"] & (bo["regime"] == "trending_down")
)
sess = bo["session"].isin(["morning", "afternoon"])
# VWAP: above_vwap isn't in direction_test, need to pull from edge_signals
sig_bo = sig.loc[bo.index]
vwap_ok = (bo["is_call"].values & sig_bo["above_vwap"].values) | (
    ~bo["is_call"].values & ~sig_bo["above_vwap"].values
)
core_mask = reg.values & sess.values & vwap_ok
core = bo[core_mask].copy()

print(f"  CORE only:          n={len(core):<6} avg={core['r30'].mean():+.4f} "
      f"hit={(core['r30'] > 0).mean() * 100:.1f}%")

for label, mask in combos:
    if not mask.loc[core_mask].any():
        print(f"  CORE+{label}:    n=0 (no overlap)")
        continue
    st = core[mask.loc[core_mask]]
    print(f"  CORE+{label:<18} n={len(st):<6} avg={st['r30'].mean():+.4f} "
          f"hit={(st['r30'] > 0).mean() * 100:.1f}%")

print(f"\n{'='*90}")
print("Done. If any delta flag is positive in ALL years, wire it into the feed.")
print(f"{'='*90}")
