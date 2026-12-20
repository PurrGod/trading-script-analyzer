"""Does the lagging regime detector skip profitable trend-change breakouts?

Motivation (2026-10-29): three PUT_BREAKOUTs at 12:11 / 12:15 / 12:48 were all
verdict SKIP because the regime read "choppy". Holding them 1 hour returned
+1.23 / +1.62 / +1.86 points. The regime detector needs the trend to already be
efficient (ER > 0.10), so it labels a *forming* trend "choppy" and the signals
that catch the beginning of the move get skipped.

This script replays the stored signal audit against the stored bars and asks,
for every signal:
  - what forward return did it actually deliver (30 / 60 min)?
  - what was the regime at the bar, and how long had it held ("dwell")?
  - was it a *fresh* regime (dwell small = trend just turned) or established?

Then it groups by verdict and by dwell so the question "would taking the
early/skipped breakouts have paid, over the days we have data for?" gets a
number instead of an opinion. It changes nothing and reads only cached data.

    make regime-test
    make regime-test ARGS="--min-dwell 3"
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from src.data.history import fetch_cached  # noqa: E402
from src.engine.regime import detect_regime  # noqa: E402

AUDIT = Path("data/gex_signal_audit.jsonl")
WARMUP = 100


def load_signals(path: Path) -> list[dict]:
    rows = []
    with path.open() as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def dedupe(signals: list[dict]) -> list[dict]:
    """One row per (bar_ts, type) — the audit logs re-derived signals."""
    latest: dict[tuple, dict] = {}
    for r in signals:
        latest[(str(r.get("bar_ts")), r.get("type"))] = r
    return list(latest.values())


def regime_dwell(bars: pd.DataFrame) -> pd.Series:
    """For each bar index, bars since the regime label last changed.

    A small dwell means the regime just flipped — the trend is fresh, which is
    exactly where the detector is most likely to be lagging.
    """
    dwell = {}
    prior = None
    streak = 0
    for i in range(WARMUP, len(bars) + 1):
        w = bars.iloc[i - WARMUP : i]
        reg = detect_regime(w).value
        if reg == prior:
            streak += 1
        else:
            streak = 0
            prior = reg
        dwell[bars.index[i - 1]] = (streak, reg)
    return dwell


def forward_return(bars: pd.DataFrame, at, is_call: bool, minutes: int):
    """Direction-corrected return in points over `minutes` from bar `at`."""
    if at not in bars.index:
        return None
    i = bars.index.get_loc(at)
    j = min(len(bars) - 1, i + minutes)
    if j <= i:
        return None
    p0 = float(bars["close"].iloc[i])
    p1 = float(bars["close"].iloc[j])
    return (p1 - p0) if is_call else (p0 - p1)


def summarize(rows: list[dict]) -> dict:
    r30 = [x["ret30"] for x in rows if x.get("ret30") is not None]
    r60 = [x["ret60"] for x in rows if x.get("ret60") is not None]
    return {
        "n": len(rows),
        "avg30": statistics.fmean(r30) if r30 else None,
        "avg60": statistics.fmean(r60) if r60 else None,
        "wr60": (sum(1 for v in r60 if v > 0) / len(r60) * 100) if r60 else None,
    }


def fmt(v, spec="+.2f"):
    return format(v, spec) if v is not None else "—"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-dwell", type=int, default=3,
                        help="Regime held >= this many bars = 'established'")
    parser.add_argument("--start", default="2026-10-23")
    parser.add_argument("--end", default="2026-10-29")
    parser.add_argument("--symbol", default="QQQ")
    args = parser.parse_args()

    signals = dedupe(load_signals(AUDIT))
    signals = [s for s in signals
               if args.start <= str(s.get("bar_ts", ""))[:10] <= args.end
               and str(s.get("symbol", "")).upper() == args.symbol.upper()]
    if not signals:
        print("No signals in range.")
        return 0

    import asyncio

    bars = asyncio.run(fetch_cached(args.symbol, args.start, args.end, "1m"))
    bars = bars[["open", "high", "low", "close", "volume"]].copy()
    if bars.empty:
        print("No bars available.")
        return 0

    dwell_by_day: dict[str, dict] = {}
    for day in sorted({str(s["bar_ts"])[:10] for s in signals}):
        day_bars = bars.loc[bars.index.normalize() == pd.Timestamp(day)]
        if len(day_bars) >= WARMUP + 1:
            dwell_by_day[day] = regime_dwell(day_bars)

    enriched = []
    for s in signals:
        day = str(s["bar_ts"])[:10]
        at = pd.Timestamp(s["bar_ts"])
        is_call = "CALL" in str(s["type"]).upper()
        dwell_map = dwell_by_day.get(day, {})
        d, reg = dwell_map.get(at, (None, s.get("regime")))
        enriched.append({
            **s,
            "ret30": forward_return(bars, at, is_call, 30),
            "ret60": forward_return(bars, at, is_call, 60),
            "dwell": d,
            "regime_now": reg,
        })

    # ── report ────────────────────────────────────────────────────────────
    print(f"\n{'=' * 70}")
    print(f"  REGIME-LAG STUDY — {args.symbol} {args.start}..{args.end} "
          f"— {len(enriched)} signals")
    print(f"{'=' * 70}")

    by_verdict = defaultdict(list)
    for x in enriched:
        by_verdict[x.get("verdict") or "?"].append(x)
    print(f"\n  BY VERDICT  {'n':>4}{'avg30':>9}{'avg60':>9}{'WR60':>7}")
    for v in ("TAKE", "CAUTION", "SKIP"):
        if v in by_verdict:
            s = summarize(by_verdict[v])
            print(f"    {v:<9}{s['n']:>4}{fmt(s['avg30']):>9}"
                  f"{fmt(s['avg60']):>9}{fmt(s['wr60'], '.0f'):>7}")

    by_regime = defaultdict(list)
    for x in enriched:
        by_regime[x.get("regime_now") or "?"].append(x)
    print(f"\n  BY REGIME AT SIGNAL  {'n':>4}{'avg30':>9}{'avg60':>9}{'WR60':>7}")
    for r in ("trending_up", "trending_down", "transitioning", "choppy"):
        if r in by_regime:
            s = summarize(by_regime[r])
            print(f"    {r:<18}{s['n']:>4}{fmt(s['avg30']):>9}"
                  f"{fmt(s['avg60']):>9}{fmt(s['wr60'], '.0f'):>7}")

    # The core test: breakouts split by regime freshness.
    bks = [x for x in enriched if "BREAKOUT" in str(x["type"])]
    fresh = [x for x in bks if x["dwell"] is not None
             and x["dwell"] < args.min_dwell]
    estab = [x for x in bks if x["dwell"] is not None
             and x["dwell"] >= args.min_dwell]
    skipped_fresh = [x for x in fresh if x.get("verdict") == "SKIP"]
    print(f"\n  BREAKOUTS BY REGIME FRESHNESS (dwell < {args.min_dwell} = fresh)")
    for label, grp in (("fresh (trend just turned)", fresh),
                       ("  of which SKIP", skipped_fresh),
                       ("established", estab)):
        s = summarize(grp)
        print(f"    {label:<26}{s['n']:>4}{fmt(s['avg30']):>9}"
              f"{fmt(s['avg60']):>9}{fmt(s['wr60'], '.0f'):>7}")

    print(f"\n  {'─' * 66}")
    print("  Read: if 'fresh' breakouts have positive avg60, the detector is")
    print("  skipping the front of the move (the 12:11/12:15/12:48 case).")
    print("  'of which SKIP' isolates exactly what the regime gate cost.")
    print(f"{'=' * 70}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
