"""EMA crossover to the NEXT crossover: the always-in trend-following system.

Instead of an arbitrary fixed horizon, the trade's own lifecycle defines the
hold: enter at the close of the bar that confirms a crossover, exit at the
close of the bar that confirms the OPPOSITE crossover. Always in the market,
one position, alternating long/short.

This fixes two flaws in the earlier tests:
  - no arbitrary horizon (the market decides the hold)
  - trades, not overlapping bars, so each observation is independent

Frames and pairs are swept so the result is not a single untested choice.
Entry/exit are at CLOSED-bar closes (no lookahead). Points, RTH only.

Compared against buy-and-hold long and short over the same period, because an
always-in long/short system in a trending market can look good for free.

    make ema-flip-hold-test
"""

from __future__ import annotations

import argparse
import asyncio
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from src.data.history import fetch_cached  # noqa: E402

PERIODS = (("Aug18-Sep15", "2026-08-18", "2026-09-15"),
           ("Sep16-Oct6", "2026-09-16", "2026-10-06"),
           ("Oct7-Nov20", "2026-10-07", "2026-11-20"))


def resample(bars: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if minutes == 1:
        return bars
    return bars.resample(f"{minutes}min").agg(
        {"open": "first", "high": "max", "low": "min",
         "close": "last", "volume": "sum"}).dropna()


def trades_for(bars: pd.DataFrame, fast: int, slow: int, minutes: int) -> list[dict]:
    """One entry per crossover, exited on the opposite crossover."""
    out = []
    for _sess, grp in bars.groupby(bars.index.normalize()):
        g = resample(grp, minutes)
        if len(g) < slow + 2:
            continue
        ef = g["close"].ewm(span=fast, adjust=False).mean()
        es = g["close"].ewm(span=slow, adjust=False).mean()
        state = (ef > es).to_numpy()
        times = g.index
        closes = g["close"].to_numpy()
        pos = None  # dict(direction, entry_idx, entry_px)
        for i in range(slow, len(g)):
            want = "long" if state[i] else "short"
            if pos is None:
                pos = {"direction": want, "entry_idx": i, "entry_px": closes[i]}
                continue
            if want != pos["direction"]:
                px = closes[i]
                pts = ((px - pos["entry_px"]) if pos["direction"] == "long"
                       else (pos["entry_px"] - px))
                out.append({"direction": pos["direction"], "pts": pts,
                            "bars": i - pos["entry_idx"],
                            "entry": times[pos["entry_idx"]], "exit": times[i],
                            "session": str(times[i].date())})
                pos = {"direction": want, "entry_idx": i, "entry_px": closes[i]}
        if pos is not None and len(g) - 1 > pos["entry_idx"]:
            px = closes[-1]
            pts = ((px - pos["entry_px"]) if pos["direction"] == "long"
                   else (pos["entry_px"] - px))
            out.append({"direction": pos["direction"], "pts": pts,
                        "bars": len(g) - 1 - pos["entry_idx"],
                        "entry": times[pos["entry_idx"]], "exit": times[-1],
                        "session": str(times[-1].date()), "open_at_close": True})
    return out


def block(label: str, trades: list[dict], hold: float) -> None:
    if not trades:
        print(f"    {label:<22} no trades")
        return
    pts = [t["pts"] for t in trades]
    longs = [t["pts"] for t in trades if t["direction"] == "long"]
    shorts = [t["pts"] for t in trades if t["direction"] == "short"]
    win = 100 * sum(1 for p in pts if p > 0) / len(pts)
    total = sum(pts)
    print(f"    {label:<22} n={len(pts):>4}  mean={st.mean(pts):+.2f}  "
          f"med={st.median(pts):+.2f}  win={win:>3.0f}%  total={total:+8.2f}  "
          f"avg_bars={st.mean([t['bars'] for t in trades]):>4.1f}  "
          f"vs_hold={total - hold:+8.2f}")
    print(f"      long n={len(longs):>4} mean={st.mean(longs) if longs else 0:+.2f}   "
          f"short n={len(shorts):>4} mean={st.mean(shorts) if shorts else 0:+.2f}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--pairs", default="9/21,5/9")
    ap.add_argument("--frames", default="1,2,5")
    ap.add_argument("--start", default="2026-08-18")
    ap.add_argument("--end", default="2026-11-20")
    args = ap.parse_args()

    periods = PERIODS
    if args.start != "2026-08-18" or args.end != "2026-11-20":
        periods = ((f"{args.start}..{args.end}", args.start, args.end),)
    bars = asyncio.run(fetch_cached(args.symbol, args.start, args.end, "1m"))
    mn = bars.index.hour * 100 + bars.index.minute
    bars = bars.loc[(mn >= 930) & (mn < 1600)]
    pairs = [tuple(int(x) for x in p.split("/")) for p in args.pairs.split(",")]
    frames = [int(f) for f in args.frames.split(",")]

    print(f"{args.symbol}  always-in EMA crossover system  "
          f"(entry and exit at closed-bar closes, RTH, points)\n")
    for plabel, lo, hi in periods:
        d = bars.loc[lo:hi]
        if d.empty:
            continue
        hold_long = float(d["close"].iloc[-1] - d["close"].iloc[0])
        hold_short = -hold_long
        print(f"=== {plabel}  ({d.index[0].date()} .. {d.index[-1].date()}) ===")
        print(f"  buy&hold: long {hold_long:+.2f} pts, short {hold_short:+.2f} pts")
        for fast, slow in pairs:
            for minutes in frames:
                tr = trades_for(d, fast, slow, minutes)
                block(f"EMA{fast}/{slow} {minutes}m", tr, hold_long)
        print()
    print("Points, no costs. One position at a time; trades are independent")
    print("observations (unlike the earlier bar-level tests).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
