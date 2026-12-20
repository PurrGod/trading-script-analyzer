"""How many forward-return labels exist, and are they ready to validate against?

Roadmap step #1 produces labels; this reports whether there are enough to run
step #4 (factor validation). It groups by signal type, verdict and score tier
and shows the mean forward return — the raw material a factor test consumes.

    make outcomes
    make outcomes ARGS="--symbol QQQ --min-n 20"
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OUTCOMES = Path("data/signal_outcomes.jsonl")
AUDIT = Path("data/gex_signal_audit.jsonl")

# Below this many resolved labels, factor validation is noise. Stated in the
# roadmap as "3-4 weeks of outcomes"; this is the per-bucket floor.
MIN_USEFUL = 40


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
    value = str(rec.get("bar_ts"))
    try:
        stamp = datetime.fromisoformat(value)
        # Audit bars are ET; persisted outcome identities are UTC.
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc if "signal_type" in rec
                                  else ZoneInfo("America/New_York"))
        value = stamp.astimezone(timezone.utc).isoformat()
    except ValueError:
        pass
    return (str(rec.get("symbol") or "").upper(),
            rec.get("signal_type") or rec.get("type"), value)


def fmt(value, spec=".2f"):
    return format(value, spec) if value is not None else "—"


def bucket_summary(labels: list[dict]) -> dict:
    rets = [r["return_bps"] for r in labels if r.get("return_bps") is not None]
    mfes = [r["mfe_atr"] for r in labels if r.get("mfe_atr") is not None]
    maes = [r["mae_atr"] for r in labels if r.get("mae_atr") is not None]
    wins = [r for r in rets if r > 0]
    return {
        "n": len(rets),
        "avg_ret": statistics.fmean(rets) if rets else None,
        "win_rate": (len(wins) / len(rets) * 100) if rets else None,
        "avg_mfe": statistics.fmean(mfes) if mfes else None,
        "avg_mae": statistics.fmean(maes) if maes else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--min-n", type=int, default=MIN_USEFUL)
    args = parser.parse_args()

    raw = load_jsonl(OUTCOMES)
    if args.symbol:
        raw = [r for r in raw if r.get("symbol") == args.symbol.upper()]

    if not raw:
        print(f"No labels in {OUTCOMES} yet.")
        print("Run `make watch SYMBOL=qqq` live; labels accumulate as bars close.")
        return 0

    # Latest label per identity.
    latest = {key(r): r for r in raw}
    resolved = [r for r in latest.values() if r.get("resolved")]
    unresolved = [r for r in latest.values() if not r.get("resolved")]
    excluded = [r for r in unresolved
                if (r.get("repair") or {}).get("decision_usable") is False]

    print(f"\n{'=' * 64}")
    print(f"  OUTCOME COLLECTION — {len(resolved)} resolved "
          f"({len(unresolved) - len(excluded)} incomplete, {len(excluded)} excluded)")
    print(f"  Floor for factor validation: {args.min_n} labels per bucket")
    print(f"{'=' * 64}")

    overall = bucket_summary(resolved)
    print(f"\n  OVERALL   n={overall['n']:<5} "
          f"avg ret {fmt(overall['avg_ret'])} bps   "
          f"WR {fmt(overall['win_rate'], '.1f')}%   "
          f"MFE {fmt(overall['avg_mfe'])}  MAE {fmt(overall['avg_mae'])} ATR")

    features = {key(f): f for f in load_jsonl(AUDIT)}

    def grouped(field: str, extract) -> None:
        groups: dict[str, list[dict]] = defaultdict(list)
        for rec in resolved:
            # Repaired labels carry the chosen original decision snapshot.
            # Do not replace it with a later audit restart (or an ET/UTC miss).
            feat = rec.get("features") or features.get(key(rec)) or {}
            group = extract(feat, rec) or "unknown"
            groups[str(group)].append(rec)
        if len(groups) <= 1 and "unknown" in groups:
            return
        print(f"\n  BY {field.upper()}")
        print(f"    {'bucket':<18}{'n':>5}{'avg ret':>11}{'WR%':>8}{'MFE':>8}{'MAE':>8}")
        for group in sorted(groups):
            s = bucket_summary(groups[group])
            ready = "✓" if s["n"] >= args.min_n else " "
            print(f"    {ready} {group:<16}{s['n']:>5}{fmt(s['avg_ret']):>11}"
                  f"{fmt(s['win_rate'], '.1f'):>8}{fmt(s['avg_mfe']):>8}"
                  f"{fmt(s['avg_mae']):>8}")

    grouped("signal type", lambda f, r: r.get("signal_type"))
    grouped("verdict", lambda f, r: f.get("verdict"))
    grouped("score tier", lambda f, r: f.get("tier"))
    grouped("gex regime", lambda f, r: (f.get("gex") or {}).get("gex_regime") or f.get("gex_regime"))
    grouped("gex shape", lambda f, r: (f.get("gex") or {}).get("gex_shape") or f.get("gex_shape"))

    print("\n  ✓ = enough labels to validate. Rows without it need more data.")
    print(f"{'=' * 64}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
