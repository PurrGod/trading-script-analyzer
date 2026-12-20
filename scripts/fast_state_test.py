"""Does a fast 1-minute trend state find breakouts earlier than the regime gate?

The regime gate (src/engine/regime.py) needs the WHOLE 100-bar window to be
efficient, so a round trip cancels a clean trend: on 2026-11-20 at 10:14 the
label said transitioning/choppy while price had fallen 6 points in 14 minutes
(ER over 30 bars 0.014, over 15 bars 0.498).

This test states a fast rule UP FRONT and measures it on cached 1-minute bars:

    fast_down at bar i  =  EMA5 < EMA9 < EMA21  AND  MACD(12,26,9) hist < 0
                           on 3 CONSECUTIVE closed bars (i-2, i-1, i)
    fast_up             =  the mirror

Indicators reset each session; decisions use the close of bar i only, and
forward returns start at that close (no lookahead). Direction-corrected
returns in POINTS: for fast_down, profit = p0 - p1.

Buckets the result by what the CURRENT regime label said at the same bar,
so "did the gate block a trend the fast state could see?" gets a number.

Underlying points only. Not option P&L. No costs. One symbol.

    make fast-state-test
    python scripts/fast_state_test.py --start 2026-10-20 --end 2026-11-20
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
from src.engine.regime import detect_regime  # noqa: E402

HORIZONS = (15, 30, 60)
HOLD_BARS = 3  # consecutive closed bars the stack must hold


def indicators(df: pd.DataFrame) -> pd.DataFrame:
    """EMA 5/9/21 and MACD histogram, computed within each session."""
    out = df.copy()
    out["e5"] = out.groupby("session")["close"].transform(
        lambda s: s.ewm(span=5, adjust=False).mean())
    out["e9"] = out.groupby("session")["close"].transform(
        lambda s: s.ewm(span=9, adjust=False).mean())
    out["e21"] = out.groupby("session")["close"].transform(
        lambda s: s.ewm(span=21, adjust=False).mean())
    for sess, idx in out.groupby("session").groups.items():
        c = out.loc[idx, "close"]
        macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        out.loc[idx, "hist"] = macd - macd.ewm(span=9, adjust=False).mean()
    return out


def held(series: np.ndarray, n: int) -> np.ndarray:
    """True where the boolean series has been True for n consecutive bars."""
    result = np.zeros(len(series), dtype=bool)
    run = 0
    for i, v in enumerate(series):
        run = run + 1 if v else 0
        result[i] = run >= n
    return result


def onsets(flag: np.ndarray) -> np.ndarray:
    """First bar of each run of True (the state just became true)."""
    out = np.zeros(len(flag), dtype=bool)
    prev = False
    for i, v in enumerate(flag):
        out[i] = bool(v and not prev)
        prev = bool(v)
    return out


def forward_points(df: pd.DataFrame, i: int, minutes: int) -> float | None:
    """Direction-neutral points over `minutes`, staying inside the session."""
    j = i + minutes
    if j >= len(df):
        return None
    if df["session"].iloc[j] != df["session"].iloc[i]:
        return None
    return float(df["close"].iloc[j] - df["close"].iloc[i])


def stat_block(rows: list[float]) -> dict:
    if not rows:
        return {"n": 0}
    wins = sum(1 for r in rows if r > 0)
    return {"n": len(rows), "mean": st.mean(rows), "median": st.median(rows),
            "win": wins / len(rows) * 100}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--start", default="2026-10-20")
    ap.add_argument("--end", default="2026-11-20")
    ap.add_argument("--hold-bars", type=int, default=HOLD_BARS)
    args = ap.parse_args()

    bars = asyncio.run(fetch_cached(args.symbol, args.start, args.end, "1m"))
    if bars.empty:
        print("no bars")
        return 1
    minutes = bars.index.hour * 100 + bars.index.minute
    rth = bars.loc[(minutes >= 930) & (minutes < 1600)].copy()
    rth["session"] = rth.index.normalize()
    print(f"{args.symbol}: {len(rth)} RTH bars, "
          f"{rth['session'].nunique()} sessions, {rth.index[0]} -> {rth.index[-1]}")
    print(f"rule: EMA5<EMA9<EMA21 and MACD hist<0 held {args.hold_bars} bars "
          f"(mirror for up), onset only\n")

    rows = []
    for sess, grp in rth.groupby("session"):
        g = indicators(grp.reset_index())
        down_raw = ((g["e5"] < g["e9"]) & (g["e9"] < g["e21"])
                    & (g["hist"] < 0)).to_numpy()
        up_raw = ((g["e5"] > g["e9"]) & (g["e9"] > g["e21"])
                  & (g["hist"] > 0)).to_numpy()
        down = onsets(held(down_raw, args.hold_bars))
        up = onsets(held(up_raw, args.hold_bars))
        g["session"] = sess
        for i in range(len(g)):
            if not (down[i] or up[i]):
                continue
            if i < 100:  # regime needs 100 bars; skip warmup onsets
                continue
            window = g.iloc[i - 99:i + 1][["close"]]
            regime = detect_regime(window).value
            is_down = bool(down[i])
            rec = {"session": str(sess)[:10], "time": g["time"].iloc[i].strftime("%H:%M"),
                   "side": "down" if is_down else "up", "regime": regime}
            for h in HORIZONS:
                fwd = forward_points(g, i, h)
                if fwd is None:
                    rec[f"r{h}"] = None
                else:
                    rec[f"r{h}"] = -fwd if is_down else fwd
            rows.append(rec)

    if not rows:
        print("no onsets found")
        return 0

    print(f"onsets: {len(rows)}  "
          f"(down {sum(1 for r in rows if r['side'] == 'down')}, "
          f"up {sum(1 for r in rows if r['side'] == 'up')})\n")
    print(f"{'bucket':<44}{'n':>5}{'mean15':>9}{'mean30':>9}{'mean60':>9}{'win60':>7}")
    print("-" * 83)

    def show(label: str, subset: list[dict]) -> None:
        line = f"{label:<44}{len(subset):>5}"
        for h in HORIZONS:
            vals = [r[f"r{h}"] for r in subset if r.get(f"r{h}") is not None]
            line += f"{st.mean(vals):>+9.2f}" if vals else f"{'—':>9}"
        vals60 = [r["r60"] for r in subset if r.get("r60") is not None]
        if vals60:
            line += f"{sum(1 for v in vals60 if v > 0) / len(vals60) * 100:>6.0f}%"
        print(line)

    for side in ("down", "up"):
        side_rows = [r for r in rows if r["side"] == side]
        if not side_rows:
            continue
        trending = f"trending_{side}"
        show(f"{side}: regime AGREES (gate would allow)",
             [r for r in side_rows if r["regime"] == trending])
        show(f"{side}: regime CHOPPY/TRANSITIONING (gate blocks)",
             [r for r in side_rows if r["regime"] in ("choppy", "transitioning")])
        show(f"{side}: regime OPPOSITE",
             [r for r in side_rows if r["regime"] not in (trending, "choppy", "transitioning")])
        show(f"{side}: ALL onsets", side_rows)
        print()

    show("ALL onsets (both sides)", rows)
    print("\nwin60 counts a direction-corrected + return. Underlying points, "
          "no costs, not option P&L.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
