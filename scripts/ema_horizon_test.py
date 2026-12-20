"""EMA/MACD flip: what happens at 5, 15 and 30 minutes, by period.

The 60-minute horizon in the earlier tests was an arbitrary default. This asks
the scalper's question: after the stack flips, what does the NEXT 5 / 15 / 30
minutes pay, and does it hold in both an up market and a down market?

Design (fixed before running):
  state    = 1-min EMA5/9/21 stacked in one direction AND MACD hist that side
  buckets  = bars since the flip:  early 1-5, mid 6-20, deep 21+
  entry    = close of the bar the flip is detected on (no lookahead)
  horizon  = 5 / 15 / 30 minutes, same session only
  baseline = EVERY bar at the same horizon (the information null)
  returns  = direction-corrected POINTS

Overlapping observations: bars inside one move are not independent, so the
magnitudes are flattering and the sign across periods is the reliable part.

    make ema-horizon-test
"""

from __future__ import annotations

import argparse
import asyncio
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from src.data.history import fetch_cached  # noqa: E402

HORIZONS = (5, 15, 30)
BUCKETS = (("early 1-5", 1, 5), ("mid 6-20", 6, 20), ("deep 21+", 21, 10**9))
PERIODS = (("Aug18-Sep15", "2026-08-18", "2026-09-15"),
           ("Sep16-Oct6", "2026-09-16", "2026-10-06"),
           ("Oct7-Nov20", "2026-10-07", "2026-11-20"))


def session_indicators(g: pd.DataFrame) -> pd.DataFrame:
    g = g.copy()
    c = g["close"]
    g["e5"] = c.ewm(span=5, adjust=False).mean()
    g["e9"] = c.ewm(span=9, adjust=False).mean()
    g["e21"] = c.ewm(span=21, adjust=False).mean()
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    g["hist"] = macd - macd.ewm(span=9, adjust=False).mean()
    dn = ((g["e5"] < g["e9"]) & (g["e9"] < g["e21"]) & (g["hist"] < 0)).to_numpy()
    up = ((g["e5"] > g["e9"]) & (g["e9"] > g["e21"]) & (g["hist"] > 0)).to_numpy()
    rd = np.zeros(len(dn), dtype=int)
    ru = np.zeros(len(up), dtype=int)
    for i in range(1, len(dn)):
        rd[i] = rd[i - 1] + 1 if dn[i] else 0
        ru[i] = ru[i - 1] + 1 if up[i] else 0
    g["run_dn"], g["run_up"] = rd, ru
    return g


def collect(rth: pd.DataFrame) -> dict:
    """Forward returns per horizon for the baseline and each bucket."""
    base = {h: [] for h in HORIZONS}
    put = {(name, h): [] for name, _, _ in BUCKETS for h in HORIZONS}
    call = {(name, h): [] for name, _, _ in BUCKETS for h in HORIZONS}
    for _sess, grp in rth.groupby(rth.index.normalize()):
        g = session_indicators(grp)
        v = g["close"].to_numpy()
        rd, ru = g["run_dn"].to_numpy(), g["run_up"].to_numpy()
        for i in range(len(v)):
            for h in HORIZONS:
                j = i + h
                if j >= len(v):
                    continue
                fwd = v[j] - v[i]
                base[h].append(fwd)
                if rd[i] >= 1:
                    for name, lo, hi in BUCKETS:
                        if lo <= rd[i] <= hi:
                            put[(name, h)].append(-fwd)
                            break
                if ru[i] >= 1:
                    for name, lo, hi in BUCKETS:
                        if lo <= ru[i] <= hi:
                            call[(name, h)].append(fwd)
                            break
    return {"base": base, "put": put, "call": call}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default="QQQ")
    args = ap.parse_args()

    bars = asyncio.run(fetch_cached(args.symbol, "2026-08-18", "2026-11-20", "1m"))
    mn = bars.index.hour * 100 + bars.index.minute
    rth_all = bars.loc[(mn >= 930) & (mn < 1600)]

    for label, lo, hi in PERIODS:
        rth = rth_all.loc[lo:hi]
        if rth.empty:
            continue
        d = collect(rth)
        b = {h: st.mean(d["base"][h]) for h in HORIZONS}
        print(f"\n=== {label} ({rth.index[0].date()} .. {rth.index[-1].date()}) ===")
        print("  baseline (every bar): " + "  ".join(
            f"{h}m short {-b[h]:+.2f}" for h in HORIZONS))
        for side, key in (("PUT", "put"), ("CALL", "call")):
            print(f"  {side} side — mean / win / edge vs baseline")
            for name, _lo, _hi in BUCKETS:
                cells = []
                for h in HORIZONS:
                    vals = d[key][(name, h)]
                    if not vals:
                        cells.append(f"{h}m: n=0".ljust(24))
                        continue
                    m = st.mean(vals)
                    win = 100 * sum(1 for x in vals if x > 0) / len(vals)
                    edge = (m + b[h]) if side == "PUT" else (m - b[h])
                    cells.append(f"{h}m: {m:+.2f} w{win:>3.0f}% e{edge:+.2f} n{len(vals):<5}")
                print(f"    {name:<10} " + " ".join(cells))
    print("\nDirection-corrected POINTS. Overlapping bars, not independent trades.")
    print("edge = bucket mean minus the baseline for the same side and horizon.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
