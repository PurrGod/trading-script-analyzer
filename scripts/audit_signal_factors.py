"""Read-only factor ablations and directional price/GEX candidate research.

Historical components remain immutable. Reconstructed HTF values are explicitly
counterfactual and use completed candles. No optimizer or new weights fitted.
"""

import argparse
import hashlib
import json
import sys
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.backtest_recovered import (
    PRICE_KEYS,
    cluster_interval,
    finite,
    fresh,
    load_rows,
    nonoverlapping,
    summarize,
)
from scripts.backtest_timing_exits import fixed_hold, load_inputs
from scripts.repair_signal_data import file_hash
from src.engine.price_gamma import assess
from src.engine.entry_geometry import structural_stop
from src.engine.timeframe import add_htf_columns


def summary(rows, *, score=None, threshold=50):
    selected = rows if score is None else [r for r in rows if score(r) >= threshold]
    out = summarize(selected)
    out["nonoverlap"] = summarize(nonoverlapping(selected))
    out["cluster_95pct_mean_bps"] = cluster_interval(selected, sorted({r["day"] for r in rows}))
    out["selected_ids"] = [r["id"] for r in selected]
    out["periods"] = {name: summarize([r for r in selected if (r["day"] < "2026-11-02") == early])
                      for name, early in (("before_Nov2", True), ("Nov2_onward", False))}
    return out


def ablations(rows):
    factors = {}
    for key in PRICE_KEYS:
        active = [r for r in rows if r["ctx"]["score_breakdown"][key] > 0]
        inactive = [r for r in rows if r["ctx"]["score_breakdown"][key] == 0]
        constant = len(active) in (0, len(rows))
        # If a factor is a constant offset, removing it and translating the
        # cutoff must select exactly the same signals; do not call it alpha.
        offset = rows[0]["ctx"]["score_breakdown"][key] if constant and rows else 0
        def without_factor(row, key=key):
            return row["price_score"] - row["ctx"]["score_breakdown"][key]

        factors[key] = {
            "active": summary(active), "inactive": summary(inactive),
            "constant_in_sample": constant,
            "removed_fixed_cutoff": summary(rows, score=without_factor),
            "removed_offset_adjusted_cutoff": summary(
                rows, score=without_factor, threshold=50-offset),
        }
    gex_keys = sorted({k for r in rows for k in r["ctx"].get("score_breakdown", {})
                       if k not in PRICE_KEYS})
    gex = {k: {"positive": summary([r for r in rows if r["ctx"]["score_breakdown"].get(k, 0) > 0]),
               "negative": summary([r for r in rows if r["ctx"]["score_breakdown"].get(k, 0) < 0]),
               "removed_from_original_score": summary(rows, score=lambda r: max(0, min(100,
                   sum(r["ctx"]["score_breakdown"].values())
                   - r["ctx"]["score_breakdown"].get(k, 0))))}
           for k in gex_keys}
    bands = {name: summary([r for r in rows if low <= r["price_score"] < high])
             for name, low, high in (("C", 0, 50), ("B", 50, 75), ("A", 75, 101))}
    return {"all": summary(rows), "price_Bplus": summary(rows, score=lambda r: r["price_score"]),
            "original_GEX_Bplus": summary(rows, score=lambda r: r["ctx"]["score"]),
            "price_factors": factors, "gex_factors": gex, "price_bands": bands}


def run(db, manifest, output):
    output.mkdir(parents=True, exist_ok=False)
    (output / "study_spec.json").write_text(json.dumps({
        "primary": "RTH; November 5 excluded; original 30-bar repaired labels",
        "sensitivity": "repeat factor analysis including November 5",
        "ablations": ("remove each original component; fixed cutoff 50; "
                      "adjusted cutoff for constants"),
        "candidate": ("shadow price_gamma.assess; no fitted weights; "
                      "source-age-unknown ladders exploratory only"),
        "HTF": "reconstruct 5m/15m labels from complete historical candles, not original context",
    }, indent=2))
    all_rows, skipped = load_rows(db)
    def rth(row):
        local = row["detected"].tz_convert("America/New_York")
        return 930 <= local.hour*100 + local.minute < 1600

    all_rows = [r for r in all_rows if rth(r)]
    rows = [r for r in all_rows if r["day"] != "2026-11-05"]
    inputs = {r["id"]: r for direction in ("CALL", "PUT")
              for r in load_inputs(db, manifest, direction=direction)}
    htf_cache, candidates, decisions = {}, {}, []
    for direction in ("CALL", "PUT"):
        population = [r for r in rows if direction in r["type"]]
        buckets = {name: [] for name in ("baseline_TAKE", "experimental_TAKE",
                                        "candidate_original_features",
                                        "candidate_reconstructed_HTF", "candidate_verified_only",
                                        "baseline_matched_context", "experimental_matched_context",
                                        "candidate_matched_context", "price_Bplus_original",
                                        "price_Bplus_reconstructed_HTF")}
        htf_ready = 0
        matched_n = 0
        for r in population:
            frame_row = inputs.get(r["id"])
            if frame_row is None:
                continue
            ctx = deepcopy(r["ctx"])
            stop = structural_stop(frame_row["bars"], r["type"], as_of=r["detected"])
            ctx["entry_stop"] = stop["stop"] if stop else None
            if not fresh(ctx):
                (ctx.setdefault("gex", {}))["_stale"] = True
            if not fresh(ctx, flow=True):
                (ctx.setdefault("gex", {}))["_flow_stale"] = True
            original_candidate = assess(r["type"], ctx, allow_unverified_ladder=True)
            key = frame_row["source"]
            if key not in htf_cache:
                htf_cache[key] = add_htf_columns(frame_row["bars"])
            htf = htf_cache[key]
            clock = r["detected"].tz_convert("America/New_York").tz_localize(None).floor("min")
            if clock in htf.index:
                current = htf.loc[clock]
                for name in ("htf_5m_trend", "htf_15m_trend"):
                    ctx[name] = current[name]
                for name in ("htf_5m_ready", "htf_15m_ready"):
                    ctx[name] = bool(current[name])
                htf_ready += ctx["htf_15m_ready"]
            factors = dict(ctx["score_breakdown"])
            aligned = (ctx.get("htf_15m_ready") is True
                       and ctx.get("htf_15m_trend") == ("up" if direction == "CALL" else "down"))
            factors["htf_aligned"] = 15 if aligned else 0
            exploratory = assess(
                r["type"], ctx, price_breakdown=factors, allow_unverified_ladder=True)
            strict = assess(r["type"], ctx, price_breakdown=factors)
            g = ctx.get("gex") or {}
            matched = (fresh(ctx) and bool(g.get("ladder")) and finite(g.get("gex_spot"))
                       and finite(ctx.get("entry_extension_atr"))
                       and all(ctx.get(k) in ("TAKE", "CAUTION", "SKIP")
                               for k in ("verdict_baseline", "verdict_experimental")))
            matched_n += matched
            masks = {"baseline_TAKE": ctx.get("verdict_baseline") == "TAKE",
                     "price_Bplus_original": r["price_score"] >= 50,
                     "price_Bplus_reconstructed_HTF": (
                         r["price_score"] - r["ctx"]["score_breakdown"]["htf_aligned"]
                         + factors["htf_aligned"] >= 50),
                     "experimental_TAKE": ctx.get("verdict_experimental") == "TAKE",
                     "candidate_original_features": original_candidate.verdict == "TAKE",
                     "candidate_reconstructed_HTF": exploratory.verdict == "TAKE",
                     "candidate_verified_only": strict.verdict == "TAKE",
                     "baseline_matched_context": matched and ctx.get("verdict_baseline") == "TAKE",
                     "experimental_matched_context": (
                         matched and ctx.get("verdict_experimental") == "TAKE"),
                     "candidate_matched_context": matched and exploratory.verdict == "TAKE"}
            for name, take in masks.items():
                if take:
                    buckets[name].append((r, frame_row))
            decisions.append({"id": r["id"], "direction": direction, "day": r["day"],
                              "original_candidate": original_candidate.as_dict(),
                              "candidate_reconstructed_HTF": exploratory.as_dict(),
                              "verified_only_candidate": strict.as_dict(),
                              "htf_15m_ready_reconstructed": ctx.get("htf_15m_ready"),
                              "htf_15m_trend_reconstructed": ctx.get("htf_15m_trend")})
        candidates[direction] = {"n": len(population), "matched_context_n": int(matched_n),
                                 "reconstructed_htf_ready": htf_ready, "variants": {}}
        for name, chosen in buckets.items():
            candidates[direction]["variants"][name] = {"30m": summary([r for r, _ in chosen]),
                "10m": stats_for_horizon(chosen, 10), "60m": stats_for_horizon(chosen, 60)}
    report = {"source_manifest_sha256": file_hash(manifest),
              "code_sha256": {p: file_hash(Path(p)) for p in
                               ("scripts/audit_signal_factors.py", "src/engine/price_gamma.py",
                                "src/engine/timeframe.py")},
              "input_sha256": hashlib.sha256(
                  json.dumps(all_rows, default=str, sort_keys=True).encode()).hexdigest(),
              "excluded": skipped,
              "primary": {d: ablations([r for r in rows if d in r["type"]])
                          for d in ("CALL", "PUT")},
              "including_Nov5": {d: ablations([r for r in all_rows if d in r["type"]])
                                 for d in ("CALL", "PUT")},
              "candidate": candidates,
              "implementation_findings": [
                  ("15m SMA50 could not warm from a 490/500-minute input; "
                   "live history enlarged and enrichment moved before trim"),
                  ("Corrected HTF trends are context-only by default (HTF_SCORE_ENABLED=false); "
                   "restoring the 15-point bonus did not improve historical ranking"),
                  ("HTF resampling included the opening minute of the next interval; "
                   "now left-closed/right-labeled, complete groups only"),
                  ("ATR5 was left-labeled and backfilled; now completed intervals "
                   "and no future backfill"),
                  ("Every legacy signal earned volume points; new snapshots explicitly measure "
                   "high volume, including confirmed setups"),
                  ("Momentum can force baseline TAKE regardless of weighted total; "
                   "score and verdict are not equivalent"),
                  ("Legacy GEX scoring contains pit-as-support and directional magnet assumptions; "
                   "shadow candidate does not use them"),
                  ("at_level is directional confluence (CALL near demand, PUT near supply), "
                   "not an overhead-resistance flag; no blanket at_level veto added"),
                  ("Historical ladders lack source clocks; strict candidate cannot be "
                   "historically validated on those rows"),
              ]}
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    (output / "report.md").write_text(markdown(report))
    with (output / "candidate_decisions.jsonl").open("w") as handle:
        for decision in decisions:
            handle.write(json.dumps(decision) + "\n")
    print(markdown(report))
    print(f"Artifacts: {output}")
    return report


def stats_for_horizon(chosen, horizon):
    from scripts.backtest_timing_exits import stats

    return stats([outcome for _, row in chosen
                  if (outcome := fixed_hold(row, horizon)) is not None])


def markdown(report):
    def f(x): return "—" if x is None else f"{x:+.2f}"
    lines = [
        "# Price-factor / live gamma audit", "",
        ("QQQ RTH, November 5 excluded. Gross underlying bps, not option P&L. "
         "Retrospective diagnostics, not an untouched validation set."), "",
        "## Original factor separation", "",
        ("| Factor | Calls active n / mean | Calls inactive n / mean | "
         "Puts active n / mean | Puts inactive n / mean |"),
        "|---|---:|---:|---:|---:|",
    ]
    for key in PRICE_KEYS:
        cells = []
        for d in ("CALL", "PUT"):
            factor = report["primary"][d]["price_factors"][key]
            cells.extend(f"{factor[k]['n']} / {f(factor[k]['mean_bps'])}"
                         for k in ("active", "inactive"))
        lines.append(f"| {key} | " + " | ".join(cells) + " |")
    lines += ["", "## Single price-factor removals at the unchanged score-50 cutoff", "",
              ("These change trade counts; they are diagnostics, not evidence the removed factor "
               "caused returns. Constant offsets are separately translated to demonstrate "
               "identical ranking."), "",
              "| Removed factor | Calls n / mean | Puts n / mean |", "|---|---:|---:|"]
    for key in PRICE_KEYS:
        a, b = (report["primary"][d]["price_factors"][key]["removed_fixed_cutoff"]
                for d in ("CALL", "PUT"))
        lines.append(f"| {key} | {a['n']} / {f(a['mean_bps'])} | {b['n']} / {f(b['mean_bps'])} |")
    lines += ["", "## Directional price/GEX candidate (shadow only)", "",
              ("Calls have no generic score cutoff; puts retain a fixed 40-point informative-score "
               "floor (old 50 minus constant volume credit). Remove outside-value-area credit for "
               "both, call session credit and constant volume. Remaining point values unchanged. "
               "Price direction comes from regime/momentum or a ready 5m trend. Wait on extension "
               ">=1.5ATR. Reject positive >=1bn gamma within 3 points in trade direction. "
               "NDF is advisory, no gamma-sign directional veto."), "",
              ("Historical momentum was not recovered. HTF reconstruction uses complete candles "
               "and is counterfactual, not original feature data. Original frozen ladders without "
               "source clocks are exploratory only; verified-only results expose that coverage "
               "gap."), "",
              ]
    for d, candidate in report["candidate"].items():
        lines += [("| Direction / selection | 10m n / bps | 30m n / bps | 60m n / bps | "
                   "Nonoverlap 30m n / bps |"),
                  "|---|---:|---:|---:|---:|"]
        for name, values in candidate["variants"].items():
            n = values["30m"]["nonoverlap"]
            cells = [f"{values[h]['n']} / {f(values[h]['mean_bps'])}"
                     for h in ("10m", "30m", "60m")]
            lines.append(f"| {d} / {name} | " + " | ".join(cells)
                         + f" | {n['n']} / {f(n['mean_bps'])} |")
        lines.append(f"\n{d}: matched-context parent n={candidate['matched_context_n']}; "
                     "matched rows have both original verdicts and the required "
                     "GEX/extension inputs.\n")
    lines += ["", "## Mechanical findings", ""]
    lines += [f"- {x}" for x in report["implementation_findings"]]
    lines += [
        "", "## Limits", "",
        ("- Factor association is not causation. Signals overlap, directions and market "
         "sessions are confounded."),
        ("- Scores are weighted votes, not calibrated probabilities. "
         "A constant bonus cannot improve ranking."),
        ("- Candidate rules were designed after examining this dataset; "
         "their results are in-sample and not deployable proof."),
        ("- Baseline/experimental verdicts are recorded historical outputs. Candidate entries "
         "and outcomes are the same recovered signals, not a full causal re-detection "
         "with repaired indicators."),
        ("- Missing RSI/volume/momentum context cannot be recovered by inventing zeros. "
         "No weights optimized and no headline verdict switched."),
        ("- JSON includes session-cluster intervals, time-split sensitivity, "
         "GEX component removals and November 5 sensitivity."),
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/trades.db"))
    parser.add_argument("--manifest", type=Path,
                        default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.db, args.manifest, args.output)
