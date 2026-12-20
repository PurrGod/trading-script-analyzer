"""Does volume quality separate outcomes? Measurement, not opinion.

Reads the collected labels (data/signal_outcomes.jsonl) and feature snapshots
(data/gex_signal_audit.jsonl), joins them on (symbol, type, bar_ts), and
measures whether the "dying volume" flag is associated with worse forward
returns. Also reports the raw volume-health distribution so a zero-sample
verdict is visible rather than implied.

    make volume-test                 # today's labels, all signals
    make volume-test ARGS="--symbol QQQ --horizon 30"

This mirrors the discipline in scripts/filter_sweep.py: a factor is kept only
if the separation is positive and survives across buckets, never on one day.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))



OUTCOMES = Path("data/signal_outcomes.jsonl")
AUDIT = Path("data/gex_signal_audit.jsonl")
BARS_CACHE = Path(".cache")


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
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


def key(rec: dict) -> tuple:
    return (
        str(rec.get("symbol") or rec.get("symbol", "")).upper(),
        rec.get("signal_type") or rec.get("type"),
        str(rec.get("bar_ts")),
    )


def mean(values: list[float]) -> float | None:
    clean = [v for v in values if v is not None]
    return statistics.fmean(clean) if clean else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=None, help="Filter to one symbol")
    parser.add_argument("--horizon", type=int, default=0,
                        help="Only labels with this horizon (0 = any)")
    args = parser.parse_args()

    outcomes = load_jsonl(OUTCOMES)
    if args.horizon:
        outcomes = [o for o in outcomes if o.get("horizon_bars") == args.horizon]
    if args.symbol:
        outcomes = [o for o in outcomes if o.get("symbol") == args.symbol.upper()]

    if not outcomes:
        print(f"No outcome labels in {OUTCOMES}. Run watch live to collect them.")
        print("This is expected on a fresh checkout — no data yet is not a bug.")
        return 0

    # Latest label per identity (unresolved rows are rewritten as resolved).
    latest: dict[tuple, dict] = {}
    for rec in outcomes:
        latest[key(rec)] = rec
    labels = [r for r in latest.values() if r.get("resolved")]
    unresolved = [r for r in latest.values() if not r.get("resolved")]

    print(f"{'=' * 60}")
    print(f"  VOLUME-QUALITY SEPARATION — {len(labels)} resolved labels")
    print(f"  ({len(unresolved)} unresolved — not enough forward bars yet)")
    print(f"{'=' * 60}")

    # Reconstruct volume health per signal from the audit log's frozen bars is
    # not possible (the audit stores no bars), so the health flag is read from
    # the feature snapshot when present, else recomputed from the cache if the
    # session bars are available.
    features = {key(f): f for f in load_jsonl(AUDIT)}

    buckets: dict[str, list[float]] = defaultdict(list)
    mae_buckets: dict[str, list[float]] = defaultdict(list)
    for rec in labels:
        k = key(rec)
        feat = features.get(k) or {}
        ctx = feat.get("gex_context") or {}
        vh = (feat.get("volume_health") or ctx.get("volume_health")) or {}
        flag = "fading" if vh.get("fading") else "healthy" if vh else "unknown"
        ret = rec.get("return_bps")
        mae = rec.get("mae_atr")
        if ret is not None:
            buckets[flag].append(ret)
        if mae is not None:
            mae_buckets[flag].append(mae)

    print(f"\n  {'bucket':<10}{'n':>5}{'avg ret (bps)':>16}{'avg MAE (ATR)':>16}")
    for flag in ("healthy", "fading", "unknown"):
        rets = buckets.get(flag, [])
        maes = mae_buckets.get(flag, [])
        print(f"  {flag:<10}{len(rets):>5}"
              f"{(mean(rets) if rets else 0):>16.2f}"
              f"{(mean(maes) if maes else 0):>16.3f}")

    healthy = mean(buckets.get("healthy", []))
    fading = mean(buckets.get("fading", []))
    if healthy is not None and fading is not None:
        edge = healthy - fading
        print(f"\n  Separation (healthy − fading): {edge:+.2f} bps")
        if len(buckets.get("fading", [])) < 20:
            print("  ⚠ Fewer than 20 fading samples — directional only, not a verdict.")
        print("  Keep the flag only if this stays positive across sessions.")
    else:
        print("\n  ⚠ Not enough of both buckets to measure separation yet.")
    print(f"{'=' * 60}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
