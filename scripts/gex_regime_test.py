"""Phase 1 — GEX-regime concept test (chop vs trend) on the 3.5-year signal set.

WHY THIS IS A PROXY, NOT A GEX TEST
-----------------------------------
GEX-regime needs option open interest. OI is published once daily and there is
NO historical OI in our local data, so a true GEX-regime backtest is impossible
with current data. This script tests the *concept behind* GEX-regime — that
breakouts pay better on directional ("negative gamma") days than on pinned,
ranging ("positive gamma") days — using a free, historical proxy.

PROXIES FOR THE GAMMA REGIME (all computable from OHLCV):
  - Opening-range width / ATR  (wide = likely trend, narrow = likely pin)
  - Prior-day trendiness |close-open| / (high-low)
  - First-hour realized move vs ATR

MEASURED IN THE RIGHT CURRENCY FOR AN OPTIONS TRADER:
  Raw $/share is misleading for 0-2 DTE options — a flat underlying is a LOSS
  to theta. So we also report MFE/MAE (favorable vs adverse excursion) and the
  share of signals whose favorable move clears a theta-paying threshold.

Usage:
    python scripts/gex_regime_test.py [DATA_DIR]
"""

import sys
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
import logging  # noqa: E402

import structlog  # noqa: E402

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
sys.path.insert(0, ".")

from src.data.databento import load_databento  # noqa: E402
from src.engine.indicators import calc_atr  # noqa: E402

DATA_DIR = next((a for a in sys.argv[1:] if not a.startswith("--")), "data/equs-mini-3yr")
SIGS = "data/edge_signals.parquet"

# A move must clear this many × 5-min ATR to pay for theta on a short-dated option.
THETA_BREAKEVEN_ATR = 0.5


def main() -> None:
    print(f"Loading {DATA_DIR} …")
    df = load_databento(DATA_DIR, symbol="SPY")
    d5 = df.resample("5min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}
    ).dropna()
    d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
    df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()

    high = df["high"].values
    low = df["low"].values
    close = df["close"].values
    n = len(df)
    dates = df.index.normalize().values

    rec = pd.read_parquet(SIGS)
    print(f"  {n} bars, {len(rec)} signals")

    # ── Daily structure: opening range, prior-day trendiness ──────────────
    daily = df.groupby(dates).agg(
        o=("open", "first"), c=("close", "last"), h=("high", "max"), l=("low", "min"),
    )
    day_range = (daily["h"] - daily["l"]).replace(0, np.nan)
    daily["trendiness"] = (daily["c"] - daily["o"]).abs() / day_range
    daily["range_atr"] = (daily["h"] - daily["l"])  # absolute, scaled later
    med_trend = float(daily["trendiness"].median())

    # Opening range (first 15 min, 09:30-09:45) width per day
    # Keyed by ISO date string — numpy datetime64 keys with differing units
    # ([ns] vs [us]) are equal but hash differently, silently breaking lookups.
    or_width = {}
    for d in daily.index:
        dkey = pd.Timestamp(d).strftime("%Y-%m-%d")
        day_bars = (dates == np.datetime64(d))
        idxs = np.where(day_bars)[0]
        if len(idxs) == 0:
            continue
        first15 = idxs[:15]
        if len(first15) == 0:
            continue
        w = high[first15].max() - low[first15].min()
        a5 = np.nanmedian(df["atr5"].values[idxs])
        or_width[dkey] = w / a5 if a5 and a5 > 0 else np.nan
    med_or = np.nanmedian(list(or_width.values()))

    print(f"  median daily trendiness = {med_trend:.3f}")
    print(f"  median opening-range/ATR = {med_or:.3f}")

    # ── Forward MFE/MAE + $ move per signal (same-day, 60-bar window) ─────
    bo_mask = rec["t"].str.contains("BREAKOUT").values
    rows = []
    for k in range(len(rec)):
        i = int(rec["i"].iloc[k])
        e = float(rec["e"].iloc[k])
        t = str(rec["t"].iloc[k])
        is_call = "CALL" in t
        sgn = 1.0 if is_call else -1.0
        d0 = dates[i]
        a5 = float(df["atr5"].iloc[i])
        if not np.isfinite(a5) or a5 <= 0:
            continue

        mfe = mae = 0.0
        fwd = None
        for j in range(i + 1, min(i + 61, n)):
            if dates[j] != d0:
                break
            if is_call:
                mfe = max(mfe, high[j] - e)
                mae = max(mae, e - low[j])
            else:
                mfe = max(mfe, e - low[j])
                mae = max(mae, high[j] - e)
            fwd = sgn * (close[j] - e)

        rows.append({
            "i": i,
            "t": t,
            "is_bo": bool(bo_mask[k]),
            "is_call": is_call,
            "a5": a5,
            "mfe_atr": mfe / a5,
            "mae_atr": mae / a5,
            "r60": fwd,
            "trendiness": daily["trendiness"].get(d0, np.nan),
            "or_atr": or_width.get(pd.Timestamp(d0).strftime("%Y-%m-%d"), np.nan),
        })

    sig = pd.DataFrame(rows)
    sig = sig[sig["is_bo"]].copy()  # breakouts only — the system's core
    sig["is_trend_day"] = sig["trendiness"] >= med_trend
    sig["is_wide_open"] = sig["or_atr"] >= med_or

    def report(label: str, sub: pd.DataFrame) -> None:
        if len(sub) == 0:
            print(f"  {label:<28} n=0")
            return
        # Shares: fraction of trades with a *clean enough* move to beat theta
        clears = (
            (sub["mfe_atr"] >= THETA_BREAKEVEN_ATR) & (sub["mfe_atr"] > sub["mae_atr"])
        ).mean() * 100
        print(
            f"  {label:<28} n={len(sub):<6} "
            f"MFE={sub['mfe_atr'].mean():.2f}x MAE={sub['mae_atr'].mean():.2f}x  "
            f"edge={sub['mfe_atr'].mean() - sub['mae_atr'].mean():+.2f}x  "
            f"clears_theta={clears:4.1f}%  r60=${sub['r60'].mean():+.4f}"
        )

    print("\n" + "=" * 104)
    print("BREAKOUTS on TREND-ish vs CHOP-ish days (proxy for GEX negative vs positive gamma)")
    print("=" * 104)
    print("\nBy prior-day trendiness (|close-open| / (high-low)):")
    report("TREND-ish day", sig[sig["is_trend_day"]])
    report("CHOP-ish day", sig[~sig["is_trend_day"]])

    print("\nBy opening-range width / ATR (wide = trend, narrow = pin):")
    report("WIDE open (trend)", sig[sig["is_wide_open"]])
    report("NARROW open (pin)", sig[~sig["is_wide_open"]])

    print("\nQuartiles of opening-range width:")
    sig["or_q"] = pd.qcut(sig["or_atr"], 4, duplicates="drop")
    for q, sub in sig.groupby("or_q", observed=True):
        report(f"OR/ATR {q}", sub)

    print("\nQuartiles of prior-day trendiness:")
    sig["tr_q"] = pd.qcut(sig["trendiness"], 4, duplicates="drop")
    for q, sub in sig.groupby("tr_q", observed=True):
        report(f"trend {q}", sub)

    print("\nBy direction (trend vs chop):")
    for lab, sub in [("TREND", sig[sig["is_trend_day"]]), ("CHOP", sig[~sig["is_trend_day"]])]:
        report(f"{lab} — CALL", sub[sub["is_call"]])
        report(f"{lab} — PUT", sub[~sub["is_call"]])

    print("\n" + "=" * 104)
    print("INTERPRETATION")
    print("=" * 104)
    print("  If TREND-ish rows show higher MFE/MAE ratio AND higher 'clears_theta'%,")
    print("  the GEX 'avoid pin/chop' thesis holds and paid live GEX is worth buying.")
    print("  If CHOP-ish rows win, the thesis is wrong and GEX should NOT drive day selection.")
    print("\n  CAVEAT: this is a PROXY, not GEX. It cannot validate GEX itself — only the")
    print("  chop-vs-trend claim GEX is supposed to encode. GEX still needs paid/OI data.")


if __name__ == "__main__":
    main()
