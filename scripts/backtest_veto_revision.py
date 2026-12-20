"""Isolate veto revision on frozen pre-change signals; no data or weights refit."""

import argparse
import json
import sys
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from scripts.backtest_pipeline import EXITS, execute_book
from scripts.repair_signal_data import file_hash
from src.engine.price_gamma import assess
from src.engine.scoring import score_signal
from src.engine.veto import final_action


def run(before, manifest, output):
    output.mkdir(parents=True, exist_ok=False)
    spec = {"population": "frozen source-clock Nov6/9 events, Nov5 excluded",
            "minimum_room_r": 1., "source": str(before),
            "entry_and_exit": "identical pre-change next-open prices/stops/targets and book",
            "weights": "unchanged; assert score parity on EVERY event",
            "code_sha256": {p: file_hash(Path(p)) for p in (
                "src/engine/veto.py", "src/engine/entry_geometry.py",
                "src/engine/price_gamma.py", "src/runner/watch.py")},
            "script_sha256": file_hash(Path(__file__))}
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    prices = json.loads(manifest.read_text())["price_and_archive_sources"]
    cache, events, changes = {}, [], []
    for line in (before / "signals.jsonl").open():
        old = json.loads(line)
        if not old["gamma_available"]:
            continue
        path = Path(prices["QQQ:"+old["day"]]["path"])
        if str(path) not in cache:
            assert file_hash(path) == prices["QQQ:"+old["day"]]["sha256"]
            cache[str(path)] = pd.read_parquet(path)
        ctx = deepcopy(old["ctx"])
        ctx.update(entry_stop=old["geometry"]["stop"], entry_require_gex=True,
                   entry_min_room_r=1., decision_policy="risk_v2",
                   entry_as_of=old["ctx"]["detected_at"])
        setup = old["decisions"]["weighted_price_gamma"]["headline"]
        ctx["setup_verdict"] = setup
        score = score_signal(old["type"], deepcopy(ctx), profile="baseline")
        assert score.total == ctx["score_baseline_profile"], old["id"]
        final = final_action(old["type"], ctx, setup_verdict=setup)
        candidate = assess(old["type"], ctx, price_breakdown=score.breakdown)
        e = deepcopy(old)
        e["entry_time"] = pd.Timestamp(e["entry_time"])
        e["bars"] = cache[str(path)]
        e["decisions"] = {
            "before_weighted_header": old["decisions"]["weighted_price_gamma"],
            "before_hidden_go": old["decisions"]["weighted_entry_go"],
            "after_weighted_final": {"take": final["verdict"] == "TAKE"},
            "before_candidate_3pt": old["decisions"]["directional_candidate"],
            "after_candidate_1R": {"take": candidate.verdict == "TAKE"},
        }
        events.append(e)
        changes.append({"id": old["id"], "setup_score_before": ctx["score_baseline_profile"],
                        "setup_score_after": score.total, "setup_verdict": setup,
                        "before_entry": old["decisions"]["weighted_price_gamma"]["entry"],
                        "after": final, "candidate_after": candidate.as_dict()})
    assert events, "No frozen comparable signals"
    policies = tuple(events[0]["decisions"])
    report = {"spec": spec, "before_signals_sha256": file_hash(before / "signals.jsonl"),
              "source_manifest_sha256": file_hash(manifest),
              "events": len(events), "scores_unchanged": True,
              "setup_TAKE": sum(x["setup_verdict"] == "TAKE" for x in changes),
              "final_TAKE": sum(x["after"]["verdict"] == "TAKE" for x in changes),
              "final_TAKE_with_nonGO": sum(x["after"]["verdict"] == "TAKE"
                                           and x["after"]["entry_decision"] != "GO"
                                           for x in changes), "results": {}}
    trades = []
    for scope, direction in (("combined", None), ("calls", "CALL"), ("puts", "PUT")):
        report["results"][scope] = {}
        for policy in policies:
            report["results"][scope][policy] = {}
            for style in EXITS:
                result, rows = execute_book(events, policy, style, direction)
                report["results"][scope][policy][style] = result
                trades.extend({"scope": scope, "policy": policy, "exit": style, **r} for r in rows)
    with (output / "decision_changes.jsonl").open("w") as handle:
        for x in changes:
            handle.write(json.dumps(x, allow_nan=False)+"\n")
    pd.DataFrame(trades).to_csv(output / "trades.csv", index=False)
    (output / "report.json").write_text(json.dumps(report, indent=2, default=str))
    lines = ["# Veto revision, fixed inputs", "",
             "QQQ Nov6/9; Nov5 excluded. Gross underlying bps, not option P&L.",
             ("Same frozen signals, setup scores, entry fills, stops, targets and "
              "one-position execution. No cutoff optimized."),
             f"{len(events)} events; every numeric setup score unchanged. "
             f"Setup TAKE={report['setup_TAKE']}; final TAKE={report['final_TAKE']}; "
             f"contradictory final TAKE/nonGO={report['final_TAKE_with_nonGO']}.", "",
             "| Policy | 10m n / bps | 30m n / bps | Stop+target n / bps |", "|---|---:|---:|---:|"]
    for policy, values in report["results"]["combined"].items():
        cells = []
        for style in ("fixed_10m", "fixed_30m", "structural_stop_target"):
            x = values[style]
            value = f"{x['mean_bps']:+.2f}" if x['n'] else "—"
            cells.append(f"{x['n']} / {value}")
        lines.append(f"| {policy} | " + " | ".join(cells)+" |")
    lines += ["", ("1R is a prespecified minimum room budget, NOT a validated optimal threshold. "
                   "Only two sessions; outcomes are retrospective and can be dominated "
                   "by a single move. Do not infer profitable live options execution.")]
    (output / "report.md").write_text("\n".join(lines)+"\n")
    print("\n".join(lines))
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--before", type=Path,
                   default=Path("data/backtests/full-pipeline-2026-11-09-v3"))
    p.add_argument("--manifest", type=Path,
                   default=Path("data/repairs/2026-11-09-applied/report.json"))
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    run(args.before, args.manifest, args.output)
