"""Filter sweep — find which context filters actually lift breakout edge.

Runs on the precomputed 3.5-year per-signal datasets (no re-backtest needed):
  data/direction_test.parquet  — every signal + forward returns + MFE/MAE + regime/session/level
  data/edge_signals.parquet    — same signals + bar index + above_vwap

Measures every subset on the 30-min directional move ($/share, positive = signal
was right) and reports n, hit rate, average, and lift vs. the breakout baseline.
The discipline that matters: a filter only counts if it is POSITIVE EVERY YEAR.

Usage:
    poetry run python scripts/filter_sweep.py
"""

import itertools

import numpy as np
import pandas as pd

from src.data.databento import load_databento
from src.engine.indicators import calc_ema, calc_sma

DATA = "data/equs-mini-3yr"


def load_signals() -> pd.DataFrame:
    full = pd.read_parquet("data/direction_test.parquet")
    sig = pd.read_parquet("data/edge_signals.parquet")
    mask = full["r30"].notna().values  # drop bars with no 30-min forward window
    d = full[mask].reset_index(drop=True)
    s = sig[mask].reset_index(drop=True)
    d["above_vwap"] = s["above_vwap"].values
    d["bar_i"] = s["i"].values
    d["is_bo"] = d["t"].str.contains("BREAKOUT")
    d["is_call"] = d["t"].str.contains("CALL")
    return d


def add_new_filters(d: pd.DataFrame) -> pd.DataFrame:
    """Attach SMA50-slope and MACD-histogram alignment flags."""
    prices = load_databento(DATA, symbol="SPY")
    c = prices["close"].values.astype(float)

    sma50 = calc_sma(c, 50)
    slope3 = np.full(len(c), np.nan)
    slope3[3:] = sma50[3:] - sma50[:-3]

    macd = calc_ema(c, 12) - calc_ema(c, 26)
    valid = ~np.isnan(macd)
    hist = np.full(len(c), np.nan)
    hist[valid] = macd[valid] - calc_ema(macd[valid], 9)
    rising = hist > np.roll(hist, 1)
    rising[0] = False

    def at(i, arr):
        return arr[i] if 0 <= i < len(arr) else np.nan

    bi = d["bar_i"].values
    d["sma_slope"] = [at(i, slope3) for i in bi]
    d["hist"] = [at(i, hist) for i in bi]
    d["hist_rising"] = [at(i, rising) for i in bi]

    d["slope_aln"] = np.where(d["is_call"], d["sma_slope"] >= 0, d["sma_slope"] <= 0)
    d["macd_aln"] = np.where(
        d["is_call"], (d["hist"] > 0) & d["hist_rising"], (d["hist"] < 0) & ~d["hist_rising"]
    )
    return d


def core(df: pd.DataFrame) -> pd.Series:
    reg = (df["is_call"] & (df["regime"] == "trending_up")) | (
        ~df["is_call"] & (df["regime"] == "trending_down")
    )
    sess = df["session"].isin(["morning", "afternoon"])
    vwap = (df["is_call"] & df["above_vwap"]) | (~df["is_call"] & ~df["above_vwap"])
    return reg & sess & vwap


def main() -> None:
    d = load_signals()
    d = add_new_filters(d)
    bo = d[d["is_bo"]].copy()
    base = bo["r30"].mean()

    print(f"BREAKOUT baseline: n={len(bo)} hit={(bo['r30'] > 0).mean() * 100:.1f}% avg={base:+.4f}\n")

    bo["F_reg"] = (bo["is_call"] & (bo["regime"] == "trending_up")) | (
        ~bo["is_call"] & (bo["regime"] == "trending_down")
    )
    bo["F_sess"] = bo["session"].isin(["morning", "afternoon"])
    bo["F_vwap"] = (bo["is_call"] & bo["above_vwap"]) | (~bo["is_call"] & ~bo["above_vwap"])
    bo["F_level"] = bo["at_level"] == True  # noqa: E712
    q = bo["a5"].quantile(0.66)
    bo["F_hivol"] = bo["a5"] >= q

    print("=== SINGLE FILTERS ===")
    for f in ["F_reg", "F_sess", "F_vwap", "F_level", "F_hivol", "slope_aln", "macd_aln"]:
        sub = bo[bo[f] == True]  # noqa: E712
        print(
            f"  {f:<10} n={len(sub):<6} hit={(sub['r30'] > 0).mean() * 100:4.1f}% "
            f"avg={sub['r30'].mean():+.4f} lift={sub['r30'].mean() - base:+.4f} "
            f"keep={len(sub) / len(bo) * 100:.0f}%"
        )

    print("\n=== COMBINATIONS (min n=200), ranked by lift ===")
    flags = ["F_reg", "F_sess", "F_vwap", "F_level", "F_hivol", "slope_aln", "macd_aln"]
    rows = []
    for k in (2, 3, 4):
        for combo in itertools.combinations(flags, k):
            m = np.ones(len(bo), dtype=bool)
            for f in combo:
                m &= bo[f].values
            sub = bo[m]
            if len(sub) < 200:
                continue
            rows.append((combo, len(sub), (sub["r30"] > 0).mean() * 100, sub["r30"].mean()))
    rows.sort(key=lambda r: -r[3])
    for combo, n, hit, avg in rows[:15]:
        print(
            f"  {'+'.join(combo):<46} n={n:<6} hit={hit:4.1f}% avg={avg:+.4f} "
            f"lift={avg - base:+.4f}"
        )

    print("\n=== PER-YEAR STABILITY: the CORE stack (reg+session+vwap) ===")
    prices = load_databento(DATA, symbol="SPY")
    years = np.array([pd.Timestamp(x).year for x in prices.index])
    bo["year"] = [years[i] if 0 <= i < len(years) else 0 for i in bo["bar_i"].values]
    bo["STACK"] = bo["F_reg"] & bo["F_sess"] & bo["F_vwap"]
    for y, sub in bo[bo["year"] > 0].groupby("year"):
        st = sub[sub["STACK"]]
        print(
            f"  {y}  base n={len(sub):<5} avg={sub['r30'].mean():+.4f}  |  "
            f"stack n={len(st):<5} avg={st['r30'].mean():+.4f} "
            f"hit={(st['r30'] > 0).mean() * 100:.1f}%"
        )


if __name__ == "__main__":
    main()
