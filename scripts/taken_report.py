"""Taken vs skipped: did YOUR selection beat the mechanical signals?

The literature says the durable edge of a discretionary trader is in *which*
setups they act on. This joins the "took it" markers (`data/taken_signals.jsonl`)
with the outcome labels (`data/signal_outcomes.jsonl`) and reports the forward
performance of what you took versus what you skipped.

A positive "taken − skipped" gap means your judgement is adding value. A
negative one means the signals you passed on were the better trades. Either is
information; neither is a verdict on one day's data.

    make taken
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TAKEN = Path("data/taken_signals.jsonl")
OUTCOMES = Path("data/signal_outcomes.jsonl")


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def mean(xs):
    return statistics.fmean(xs) if xs else None


def fmt(v, spec="+.2f"):
    return format(v, spec) if v is not None else "—"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default=None)
    args = parser.parse_args()

    taken = load_jsonl(TAKEN)
    if not taken:
        print(f"No taken markers yet ({TAKEN}).")
        print("Press '✓ took it' on a signal card in the signals window.")
        return 0

    taken_keys = {r["key"] for r in taken if r.get("key")}
    outcomes: dict[str, dict] = {}
    for rec in load_jsonl(OUTCOMES):
        at = str(rec.get("bar_ts"))
        k = (f"{str(rec.get('symbol','')).upper()}|"
             f"{rec.get('signal_type')}|{at}")
        if rec.get("resolved"):
            outcomes[k] = rec

    if args.symbol:
        sym = args.symbol.upper()
        taken_keys = {k for k in taken_keys if k.startswith(sym)}
        outcomes = {k: v for k, v in outcomes.items() if k.startswith(sym)}

    tk = [outcomes[k]["return_bps"] for k in taken_keys if k in outcomes]
    sk = [v["return_bps"] for k, v in outcomes.items() if k not in taken_keys]

    print(f"\n{'=' * 60}")
    print(f"  TAKEN vs SKIPPED — {len(taken_keys)} taken, "
          f"{len(outcomes) - len(tk)} labelled skipped")
    print(f"{'=' * 60}")
    print(f"  {'group':<10}{'n':>5}{'avg ret (bps)':>16}{'win %':>8}")
    for label, rs in (("taken", tk), ("skipped", sk)):
        wr = (sum(1 for v in rs if v > 0) / len(rs) * 100) if rs else None
        print(f"  {label:<10}{len(rs):>5}{fmt(mean(rs)):>16}"
              f"{(fmt(wr, '.0f') if wr is not None else '—'):>8}")
    if tk and sk:
        gap = mean(tk) - mean(sk)
        print(f"\n  Selection edge (taken − skipped): {gap:+.2f} bps")
        if len(tk) < 20:
            print("  ⚠ <20 taken labels — directional only.")
        print("  Positive = your selection adds value; negative = the skips were better.")
    else:
        print("\n  Not enough labelled taken/skipped signals to compare yet.")
    print(f"{'=' * 60}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
