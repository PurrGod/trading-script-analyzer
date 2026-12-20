"""Measure how often the ±10 GEXfocus adjustment changes tier or verdict.

Replays the most recent cached session (or a given --date), scores every signal
at baseline, then at every possible adjustment level (-10 through +10 in steps
of 5), and reports tier and verdict sensitivity.

Run: poetry run python scripts/assess_gexfocus_impact.py [--date YYYY-MM-DD]
"""

import argparse
import asyncio
from collections import Counter
from pathlib import Path

import pandas as pd

from src.engine.scoring import score_signal


def _pick_latest_session() -> str | None:
    """Return the newest cached session date, or None."""
    cache = Path(".cache")
    if not cache.exists():
        return None
    latest: pd.Timestamp | None = None
    for path in cache.glob("*.parquet"):
        try:
            df = pd.read_parquet(path)
        except Exception:
            continue
        if df.empty or not isinstance(df.index, pd.DatetimeIndex):
            continue
        days = df.index.normalize()
        if len(days) == 0:
            continue
        candidate = days[-1]
        if latest is None or candidate > latest:
            latest = candidate
    return latest.strftime("%Y-%m-%d") if latest is not None else None


def _verdict(stype: str, ctx: dict) -> str:
    """Minimal replica of explain() verdict logic; tier-aware, no AI."""
    score = ctx.get("score", 0)
    tier = ctx.get("tier", "C")
    regime = ctx.get("regime", "choppy")
    mstate = str(ctx.get("momentum", "")).strip()
    is_call = "CALL" in stype
    is_fade = "FADE" in stype
    is_breakout = "BREAKOUT" in stype

    if is_fade:
        return "SKIP" if regime not in ("choppy",) else "CAUTION"

    reg_aligned = (is_call and regime == "trending_up") or (
        not is_call and regime == "trending_down")
    mom_aligned = (is_call and mstate == "building up") or (
        not is_call and mstate == "building down")
    aligned = reg_aligned or mom_aligned
    if is_breakout and not aligned:
        return "SKIP"

    if mom_aligned:
        return "TAKE"
    if tier == "A" or tier == "B":
        return "TAKE"
    return "CAUTION"


async def replay_session(date_str: str) -> list[dict]:
    """Run the watch replay path and collect signal dicts."""
    from src.runner.watch import _load_today

    _, signals = await _load_today("SPY", day=date_str)
    return signals


def assess(signals: list[dict]):
    adjustments = range(-10, 11, 5)  # -10, -5, 0, +5, +10
    tier_counts = Counter()
    verdict_counts = Counter()

    for s in signals:
        baseline = s["ctx"].get("baseline_score")
        if baseline is None:
            # Old replay signals don't carry baseline_score yet; recompute.
            base_qs = score_signal(s["type"], s["ctx"])
            baseline = base_qs.total
            s["ctx"]["baseline_score"] = baseline

        base_tier = "A" if baseline >= 75 else ("B" if baseline >= 50 else "C")
        base_ctx = {**s["ctx"], "score": baseline, "tier": base_tier}
        base_verdict = _verdict(s["type"], base_ctx)

        for adj in adjustments:
            adjusted = max(0, min(100, baseline + adj))
            adj_tier = "A" if adjusted >= 75 else ("B" if adjusted >= 50 else "C")
            adj_ctx = {**s["ctx"], "score": adjusted, "tier": adj_tier}
            adj_verdict = _verdict(s["type"], adj_ctx)

            if adj_tier != base_tier:
                tier_counts[adj] += 1
            if adj_verdict != base_verdict:
                verdict_counts[adj] += 1

    total = len(signals)
    print(f"Signals evaluated: {total}")
    print()
    print("Baseline score distribution:")
    all_scores = sorted(
        s["ctx"].get("baseline_score", 0) for s in signals
    )
    buckets = {"C (0-49)": 0, "B low (50-59)": 0, "B mid (60-64)": 0,
               "B high (65-74)": 0, "A (75+)": 0}
    for sc in all_scores:
        if sc < 50:
            buckets["C (0-49)"] += 1
        elif sc < 60:
            buckets["B low (50-59)"] += 1
        elif sc < 65:
            buckets["B mid (60-64)"] += 1
        elif sc < 75:
            buckets["B high (65-74)"] += 1
        else:
            buckets["A (75+)"] += 1
    for label, count in buckets.items():
        pct = count / total * 100 if total else 0
        bar = "█" * max(1, round(pct / 2))
        print(f"  {label:<20} {count:>3}  {pct:5.1f}%  {bar}")

    print()
    print("Tier changes per adjustment level:")
    for adj in adjustments:
        t = tier_counts[adj]
        v = verdict_counts[adj]
        print(f"  {adj:+3d}  →  {t:>3} tier changes ({t/total*100:4.1f}%)"
              f"    {v:>3} verdict changes ({v/total*100:4.1f}%)")

    print()
    near_boundary = [s for s in signals
                     if 40 <= s["ctx"].get("baseline_score", 0) <= 60
                     or 65 <= s["ctx"].get("baseline_score", 0) <= 85]
    print(f"Signals within ±10 of a tier boundary: {len(near_boundary)} "
          f"({len(near_boundary)/total*100:.1f}%)")
    print()
    print("Interpretation:")
    print("  'Tier changes' count how many signals cross A/B or B/C at that "
          "adjustment level.")
    print("  'Verdict changes' count how many signals flip TAKE/CAUTION/SKIP.")
    print("  A low percentage supports the hypothesis that GEX adjustments "
          "rarely change outcomes. A high percentage would mean these small "
          "adjustments matter more than expected.")
    if tier_counts[5] / total < 0.05 and tier_counts[-5] / total < 0.05:
        print()
        print("  → GEX barely affects scoring: fewer than 5% of signals change "
              "tier at ±5. The adjustment is fine-tuning, not regime-shifting.")
    else:
        print()
        print("  → GEX adjustments change tier for a meaningful fraction of "
              "signals. Consider dialling GEXFOCUS_GEX_POINTS or "
              "GEXFOCUS_FLOW_POINTS lower, or increasing the score gating "
              "thresholds.")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="YYYY-MM-DD; defaults to newest cached session")
    parser.add_argument("--symbol", default="SPY")
    args = parser.parse_args()

    date_str = args.date or _pick_latest_session()
    if date_str is None:
        print("No cached sessions found. Run a live session or backtest first.")
        return
    print(f"Replaying {args.symbol} session: {date_str}")
    signals = await replay_session(date_str)
    if not signals:
        print("No signals found for that session.")
        return
    assess(signals)


if __name__ == "__main__":
    asyncio.run(main())
