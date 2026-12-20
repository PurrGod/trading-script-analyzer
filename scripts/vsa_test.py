"""VSA breakout filter test — does Volume Spread Analysis improve expectancy?

Encodes four crude VSA proxies from the Reddit comment, then tests whether
breakouts meeting VSA confirmation criteria produce HIGHER expectancy (not just
higher win rate) than plain breakouts on the 3.5-year validated signal set.

The VSA sequence described: (1) price breaks level, (2) pulls back on LOW volume,
(3) prints a narrow-range "no supply/demand" candle, (4) high-volume wide-spread
candle closes back in trend direction.

Proxies (on 1-min bars, entry bar and prior 3 bars):
  1. "Low volume pullback"     — prior bars drop below entry level with vol < 0.7×VMA
  2. "No supply/demand candle" — bar with range < 0.4× ATR and vol < 0.8× VMA
  3. "Wide spread with volume" — bar with range > 1.0× ATR and vol > 1.3× VMA
  4. "Close in trend direction" — for calls, close near top of bar; for puts, near bottom

VSA confirmation = ALL four conditions met on/following the breakout bar.

If VSA does NOT improve per-year P&L, it is NOT worth adding.
"""

import sys
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
sys.path.insert(0, ".")

from src.engine.indicators import calc_atr  # noqa: E402
from src.data.databento import load_databento  # noqa: E402

DATA_DIR = "data/equs-mini-3yr"
SIGS = "data/edge_signals.parquet"
COOLDOWN_BARS = 3

# VSA proxy thresholds (tunable — start with conservative defaults)
VOLL_LOW = 0.7
RNG_NARROW = 0.4
VOLL_NO_DEMAND = 0.8
RNG_WIDE = 1.0
VOLL_WIDE = 1.3
CLOSE_TOP_PCT = 0.40


def main() -> None:
    print(f"Loading {DATA_DIR} …")
    df = load_databento(DATA_DIR, symbol="SPY")
    d5 = df.resample("5min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}
    ).dropna()
    d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
    df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()

    hi = df["high"].values
    lo = df["low"].values
    cl = df["close"].values
    vol = df["volume"].values
    a5 = df["atr5"].values
    n = len(df)
    dates = df.index.normalize().values

    # Rolling volume moving average (20-bar, same as the signal detector)
    vol_ma = pd.Series(vol).rolling(20, min_periods=5).mean().bfill().values

    rec = pd.read_parquet(SIGS)
    bo = rec[rec["t"].str.contains("BREAKOUT")]

    def _vsa_confirmed(i, is_call):
        """Check VSA confirmation on/around breakout bar i."""
        if i < 3 or i >= n - 1:
            return False
        # Entry bar conditions
        e_rng = (hi[i] - lo[i]) / max(a5[i], 0.01)
        e_vol = vol[i] / max(vol_ma[i], 1)
        e_wide = e_rng >= RNG_WIDE and e_vol >= VOLL_WIDE
        if not e_wide:
            return False
        # Close direction check
        close_pct = (cl[i] - lo[i]) / max(hi[i] - lo[i], 0.01)
        close_ok = (
            (is_call and close_pct >= CLOSE_TOP_PCT)
            or (not is_call and close_pct <= (1 - CLOSE_TOP_PCT))
        )
        if not close_ok:
            return False
        # Pullback check: one of prior 3 bars shows low-volume pullback
        pb_ok = False
        for j in range(i - 3, i):
            if lo[j] >= cl[i]:
                continue  # bar didn't touch below
            rng_j = (hi[j] - lo[j]) / max(a5[j], 0.01)
            vol_j = vol[j] / max(vol_ma[j], 1)
            if vol_j < VOLL_LOW and rng_j < RNG_NARROW:
                pb_ok = True
                break
            # Alternative: the prior bar closes on low volume (no demand/supply)
            if vol_j < VOLL_NO_DEMAND and rng_j < RNG_NARROW:
                pb_ok = True
                break
        return pb_ok

    results = []
    last_signal = {}  # cooldown per type
    for _, row in bo.iterrows():
        i = int(row["i"])
        e = float(row["e"])
        t = str(row["t"])
        is_call = "CALL" in t
        d0 = dates[i]

        if i - last_signal.get(t, -999) < COOLDOWN_BARS:
            continue
        last_signal[t] = i

        vsa = _vsa_confirmed(i, is_call)

        # Forward 60-min outcome (same-day, drawdown-constrained P&L)
        # Exit model: 1.0x stop, 0.5x trail, activate +0.75x, 60 bars, same-day
        a0 = float(a5[i])
        if not np.isfinite(a0) or a0 <= 0:
            continue
        stop_dist = 1.5 * a0
        trail_dist = 0.5 * a0
        act_dist = 0.75 * a0
        trail = e - stop_dist if is_call else e + stop_dist
        peak = e
        activated = False
        result = 0.0
        end = min(i + 61, n)
        for j in range(i + 1, end):
            if dates[j] != d0:
                break
            h_j = float(hi[j])
            l_j = float(lo[j])
            if is_call and l_j <= trail:
                result = trail - e
                break
            if not is_call and h_j >= trail:
                result = e - trail
                break
            if is_call:
                peak = max(peak, h_j)
            else:
                peak = min(peak, l_j)
            if not activated:
                profit = peak - e if is_call else e - peak
                if profit >= act_dist:
                    activated = True
            if activated:
                nt = peak - trail_dist if is_call else peak + trail_dist
                trail = max(trail, nt) if is_call else min(trail, nt)

        results.append({
            "i": i, "t": t, "is_call": is_call, "vsa": vsa,
            "pnl": result, "a5": a0, "year": pd.Timestamp(d0).year,
        })

    R = pd.DataFrame(results)
    R["is_win"] = R["pnl"] > 0.001
    R["is_loss"] = R["pnl"] < -0.001

    def stats(sub, label):
        if len(sub) == 0:
            return f"  {label:<25} n=0"
        w = sub["is_win"].sum()
        l_val = sub["is_loss"].sum()
        wr = w / max(w + l_val, 1) * 100
        pnl_sum = sub["pnl"].sum()
        pnl_avg = sub["pnl"].mean()
        return (
            f"  {label:<25} n={len(sub):<6} WR={wr:5.1f}% "
            f"total=\${pnl_sum:+8.1f}  avg=\${pnl_avg:+7.4f}"
        )

    print("\n" + "=" * 80)
    print("VSA FILTER TEST — stop 1.5x ATR · activate 0.75x · trail 0.5x · 60 bars")
    print("=" * 80)
    print(f"  VSA confirmed = all 4 conditions (wide entry bar, close in direction,")
    print(f"                   low-vol pullback prior)")
    print()

    all_bo = R[R["t"].str.contains("BREAKOUT")]
    vsa_bo = all_bo[R["vsa"]]
    no_vsa = all_bo[~R["vsa"]]

    print(stats(all_bo, "ALL breakouts"))
    print(stats(vsa_bo, "VSA CONFIRMED"))
    print(stats(no_vsa, "Not VSA confirmed"))
    print(f"  VSA signal rate: {len(vsa_bo)}/{len(all_bo)} ({len(vsa_bo)/max(len(all_bo),1)*100:.0f}%)")
    print()

    print("Per-year expectancy (the real test):")
    print(f"  {'Year':<6} {'Setting':<26} {'n':<6} {'WR':>6} {'total $':>10} {'avg $':>8}")
    print(f"  {'─'*5} {'─'*25} {'─'*6} {'─'*6} {'─'*10} {'─'*8}")
    for y in sorted(R["year"].unique()):
        sy = R[R["year"] == y]
        bo_y = sy[sy["t"].str.contains("BREAKOUT")]
        vsa_y = bo_y[sy["vsa"]]
        no_y = bo_y[~sy["vsa"]]
        for lab, sub in [("ALL BO", bo_y), ("VSA", vsa_y), ("no VSA", no_y)]:
            if len(sub) == 0:
                continue
            w = sub["is_win"].sum()
            l_val = sub["is_loss"].sum()
            wr = w / max(w + l_val, 1) * 100
            print(
                f"  {y:<6} {lab:<26} {len(sub):<6} {wr:>5.1f}% "
                f"\${sub['pnl'].sum():>+9.1f}  \${sub['pnl'].mean():>+7.4f}"
            )
        print()

    print("=" * 80)
    vsa_total = vsa_bo["pnl"].sum()
    all_total = all_bo["pnl"].sum()
    if len(vsa_bo) > 0:
        print(f"  VSA lift on total P&L: \${vsa_total - all_total:+.1f}")
        print(f"  Per-signal lift:       \${vsa_bo['pnl'].mean() - all_bo['pnl'].mean():+.4f}")
    print()
    if vsa_bo["pnl"].mean() > all_bo["pnl"].mean():
        print("  ⚠ VSA improves avg P&L — check per-year ↑ for stability")
    else:
        print("  ❌ VSA does NOT improve avg P&L over raw breakouts")
    print("=" * 80)


if __name__ == "__main__":
    main()
