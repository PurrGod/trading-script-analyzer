"""How would a fast confirmation tier perform on the existing price triggers?

Pre-stated design (fixed before running; derived from the Nov-20 finding that
fresh 1-min EMA alignment beat the baseline while established alignment lost):

  direction  = 1-min EMA5/9/21 stack agrees with the trigger direction
  tier       = bars since the stack flipped into that direction
                 run 0        -> opposed
                 1..3         -> A fresh      (best bucket in the prior study)
                 4..9         -> B working
                 10+          -> C extended   (downgrade: late)
  vetoes     = MACD histogram sign (1-min) and 2-min EMA9/21 position.
               Either opposing downgrades ONE tier. Neither can upgrade.

Test set: every PUT/CALL price trigger in the stored signal audit, joined to
cached 1-min bars, forward 30-minute direction-corrected POINTS.

Baseline for the period (any bar, 30 min): short +0.29, long -0.29, win 54%.
A bucket only matters if it beats the baseline for its own side.

The tier cutoffs were chosen on this same data, so the full-sample numbers are
IN-SAMPLE and flattering. The first-half / second-half split is a weak check.

    make confirm-test
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from src.data.history import fetch_cached  # noqa: E402

AUDIT = Path("data/gex_signal_audit.jsonl")
HORIZON = 30
TIER_FRESH, TIER_WORKING = 3, 9


def load_signals(lo: str, hi: str) -> list[tuple[pd.Timestamp, str, str]]:
    seen, out = set(), []
    for line in AUDIT.open():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        bt = str(r.get("bar_ts") or "")
        if not (lo <= bt[:10] <= hi):
            continue
        t = r.get("type") or ""
        if not any(k in t for k in ("PUT", "CALL")):
            continue
        if "CONFIRMED" in t or "FADE" in t or "PULLBACK" in t:
            continue  # price triggers only
        if (bt, t) in seen:
            continue
        seen.add((bt, t))
        out.append((pd.Timestamp(bt), "down" if t.startswith("PUT") else "up",
                    r.get("verdict") or ""))
    return out


def session_frame(bars: pd.DataFrame) -> pd.DataFrame:
    """1-min indicators plus the last COMPLETED 2-min EMA position per bar."""
    frames = []
    for _sess, g in bars.groupby(bars.index.normalize()):
        g = g.copy()
        c = g["close"]
        g["e5"] = c.ewm(span=5, adjust=False).mean()
        g["e9"] = c.ewm(span=9, adjust=False).mean()
        g["e21"] = c.ewm(span=21, adjust=False).mean()
        macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
        g["hist"] = macd - macd.ewm(span=9, adjust=False).mean()

        up = (g["e5"] > g["e9"]) & (g["e9"] > g["e21"])
        dn = (g["e5"] < g["e9"]) & (g["e9"] < g["e21"])
        ru, rd, u, d = [], [], 0, 0
        for a, b in zip(up.to_numpy(), dn.to_numpy()):
            u, d = (u + 1, 0) if a else ((0, d + 1) if b else (0, 0))
            ru.append(u)
            rd.append(d)
        g["run_up"], g["run_dn"] = ru, rd

        # 2-min closes; a bar labelled L closes at L+2min, so it is only usable
        # from L+2min onwards (no lookahead).
        two = g["close"].resample("2min").last().dropna()
        e9_2 = two.ewm(span=9, adjust=False).mean()
        e21_2 = two.ewm(span=21, adjust=False).mean()
        below = (e9_2 < e21_2)
        close_at = two.index + pd.Timedelta(minutes=2)
        idx = np.searchsorted(close_at.values, g.index.values, side="right") - 1
        g["tf2_down"] = [bool(below.iloc[i]) if i >= 0 else None for i in idx]
        frames.append(g)
    return pd.concat(frames)


def classify(row, side: str) -> tuple[str, bool, bool, bool]:
    run = int(row["run_dn"] if side == "down" else row["run_up"])
    opposed = run == 0
    if opposed:
        tier = "opposed"
    elif run <= TIER_FRESH:
        tier = "A fresh"
    elif run <= TIER_WORKING:
        tier = "B working"
    else:
        tier = "C extended"
    macd_ok = bool(row["hist"] < 0) if side == "down" else bool(row["hist"] > 0)
    t2 = row["tf2_down"]
    tf2_ok = None if t2 is None else (t2 if side == "down" else not t2)
    return tier, macd_ok, bool(tf2_ok) if tf2_ok is not None else True, opposed


ORDER = ["A fresh", "B working", "C extended", "opposed"]


def downgrade(tier: str, *vetoes: bool) -> str:
    if tier == "opposed":
        return tier
    idx = ORDER.index(tier)
    for ok in vetoes:
        if not ok:
            idx += 1
    return ORDER[min(idx, len(ORDER) - 1)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--start", default="2026-10-20")
    ap.add_argument("--end", default="2026-11-20")
    ap.add_argument("--entry-offset", type=int, default=1,
                    help="bars after bar_ts to enter. 1 = close of the CONFIRMATION "
                         "bar (the honest decision point: momentum_v1 confirms on the "
                         "closed bar after the break bar). 0 = close of the signal bar.")
    args = ap.parse_args()

    bars = asyncio.run(fetch_cached(args.symbol, args.start, args.end, "1m"))
    mn = bars.index.hour * 100 + bars.index.minute
    bars = bars.loc[(mn >= 930) & (mn < 1600)]
    frame = session_frame(bars)
    sigs = load_signals(args.start, args.end)

    rows = []
    for ts, side, verdict in sigs:
        if ts not in frame.index:
            continue
        i = frame.index.get_loc(ts)
        e = i + args.entry_offset  # entry bar (confirmation bar by default)
        if e + HORIZON >= len(frame):
            continue
        if frame.index[e + HORIZON].normalize() != ts.normalize():
            continue
        fwd = frame["close"].iloc[e + HORIZON] - frame["close"].iloc[e]
        tier, macd_ok, tf2_ok, opposed = classify(frame.iloc[i], side)
        rows.append({
            "date": ts.strftime("%Y-%m-%d"), "side": side, "verdict": verdict,
            "raw_tier": tier, "tier": downgrade(tier, macd_ok, tf2_ok),
            "tier_macd_only": downgrade(tier, macd_ok),
            "ret": (-fwd if side == "down" else fwd),
        })
    if not rows:
        print("no joined signals")
        return 0

    def show(label: str, sub: list[dict], side: str | None = None) -> None:
        if not sub:
            print(f"  {label:<26} n=  0")
            return
        base = 0.286 if (side or "down") == "down" else -0.286
        mean = st.mean([r["ret"] for r in sub])
        med = st.median([r["ret"] for r in sub])
        win = 100 * sum(1 for r in sub if r["ret"] > 0) / len(sub)
        print(f"  {label:<26} n={len(sub):>4}  mean={mean:+.2f}  median={med:+.2f}  "
              f"win={win:>3.0f}%  edge_vs_base={mean - base:+.2f}")

    print(f"{args.symbol}  {args.start}..{args.end}  horizon {HORIZON}m  "
          f"signals joined {len(rows)}")
    print("baseline: short +0.29 (win 54%) / long -0.29 (win 46%)\n")

    for side in ("down", "up"):
        s = [r for r in rows if r["side"] == side]
        print(f"--- {side.upper()} triggers (n={len(s)}) ---")
        for tier in ORDER:
            show(tier, [r for r in s if r["tier"] == tier], side)
        show("A+B combined", [r for r in s if r["tier"] in ("A fresh", "B working")], side)
        print()

    print("--- raw tier (NO vetoes), per side ---")
    for side in ("down", "up"):
        s_ = [r for r in rows if r["side"] == side]
        print(f"  {side} (n={len(s_)}):")
        for tier in ORDER:
            show(tier, [r for r in s_ if r["raw_tier"] == tier], side)
    print()

    half = len(set(r["date"] for r in rows)) // 2
    days = sorted(set(r["date"] for r in rows))
    split = days[half] if half < len(days) else days[-1]
    print(f"\n--- SPLIT at {split} (weak out-of-sample check) ---")
    for name, sub in (("first half", [r for r in rows if r["date"] < split]),
                      ("second half", [r for r in rows if r["date"] >= split])):
        print(f"  {name} (raw tier, no vetoes):")
        for side in ("down", "up"):
            sd = [r for r in sub if r["side"] == side]
            for tier in ORDER:
                show(f"{side} {tier}", [r for r in sd if r["raw_tier"] == tier], side)

    print("\n--- what the CURRENT gate passed vs what the tier would pass ---")
    show("current verdict TAKE", [r for r in rows if r["verdict"] == "TAKE"])
    show("tier A fresh (new)", [r for r in rows if r["tier"] == "A fresh"])
    print("\nDirection-corrected POINTS, 30m, no costs, not option P&L.")
    print("Tier cutoffs were chosen on this data: full-sample numbers are in-sample.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
