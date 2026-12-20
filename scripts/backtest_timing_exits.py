"""Detection-time horizon, strict breakout pairing and structural-exit study.

Reads repaired decisions and checksum-verified historical candles only. Never
changes live strategy, snapshots, labels, source candles or the audit log.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from scripts.backtest_recovered import PRICE_KEYS, finite, fresh, original, room_fit
from scripts.repair_signal_data import file_hash, utc

HORIZONS = (5, 10, 15, 30, 60)


def load_inputs(db, manifest, direction="CALL", excluded=("2026-11-05",)):
    sources = json.loads(manifest.read_text())["price_and_archive_sources"]
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    records = connection.execute("SELECT symbol,signal_type,bar_ts,features FROM signal_features").fetchall()
    connection.close()
    loaded, rows = {}, []
    for symbol, kind, stamp, raw in records:
        ctx = json.loads(raw)
        if not (ctx.get("repair") or {}).get("decision_usable") or direction not in kind:
            continue
        detected = utc(ctx["detected_at"])
        local = detected.tz_convert("America/New_York")
        day = local.strftime("%Y-%m-%d")
        if day in excluded or not (local.weekday() < 5 and 930 <= local.hour * 100 + local.minute < 1600):
            continue
        source = sources.get(f"{symbol}:{day}")
        if not source or not source.get("path"):
            continue
        path = Path(source["path"])
        if str(path) not in loaded:
            if file_hash(path) != source["sha256"]:
                raise RuntimeError(f"Price source changed since repair: {path}")
            bars = pd.read_parquet(path).sort_index()
            if bars.index.tz is not None:
                bars.index = bars.index.tz_convert("America/New_York").tz_localize(None)
            if bars.index.has_duplicates:
                raise RuntimeError(f"Duplicate candle identities: {path}")
            loaded[str(path)] = bars
        bars = loaded[str(path)]
        factors = ctx.get("score_breakdown") or {}
        score = sum(factors[k] for k in PRICE_KEYS) if all(finite(factors.get(k)) for k in PRICE_KEYS) else None
        rows.append({"id": f"{symbol}|{kind}|{stamp}", "symbol": symbol, "type": kind,
                     "bar": utc(stamp).tz_convert("America/New_York").tz_localize(None),
                     "detected": detected, "anchor": local.tz_localize(None).floor("min"),
                     "day": day, "entry": ctx["entry_price"], "ctx": ctx,
                     "price_score": score, "bars": bars, "source": str(path)})
    return sorted(rows, key=lambda r: (r["detected"], r["ctx"]["repair"]["audit_line"]))


def forward_bars(row, horizon):
    expected = pd.date_range(row["anchor"] + pd.Timedelta(minutes=1), periods=horizon, freq="min")
    if not len(expected) or expected[-1].normalize() != row["anchor"].normalize() or expected[-1].hour >= 16:
        return None
    if not expected.isin(row["bars"].index).all():
        return None
    return row["bars"].loc[expected]


def fixed_hold(row, horizon):
    bars = forward_bars(row, horizon)
    if bars is None:
        return None
    direction = 1 if "CALL" in row["type"] else -1
    entry = row["entry"]
    return {"return_bps": direction * (float(bars.close.iloc[-1]) / entry - 1) * 10000,
            "mfe_bps": direction * ((float(bars.high.max()) if direction > 0 else float(bars.low.min())) / entry - 1) * 10000,
            "mae_bps": -direction * ((float(bars.low.min()) if direction > 0 else float(bars.high.max())) / entry - 1) * 10000,
            "exit_time": str(bars.index[-1] + pd.Timedelta(minutes=1)),
            "exit_price": float(bars.close.iloc[-1])}


def mean(values):
    return float(np.mean(values)) if values else None


def stats(records):
    values = [r["return_bps"] for r in records]
    return {"n": len(values), "mean_bps": mean(values),
            "mean_win_bps": mean([v for v in values if v > 0]),
            "mean_loss_bps": mean([v for v in values if v < 0]),
            "median_bps": float(np.median(values)) if values else None,
            "win_pct": mean([100. if v > 0 else 0. for v in values]),
            "mean_mfe_bps": mean([r["mfe_bps"] for r in records if "mfe_bps" in r]),
            "mean_mae_bps": mean([r["mae_bps"] for r in records if "mae_bps" in r])}


def price_bplus(row):
    return finite(row["price_score"]) and row["price_score"] >= 50


def selections(rows):
    return {
        "all_calls": rows,
        "call_breakout": [r for r in rows if r["type"] == "CALL_BREAKOUT"],
        "call_confirmed": [r for r in rows if r["type"] == "CALL_BREAKOUT_CONFIRMED"],
        "call_fade": [r for r in rows if r["type"] == "CALL_FADE"],
        "price_Bplus": [r for r in rows if price_bplus(r)],
        "price_Bplus_room": [r for r in rows if price_bplus(r) and room_fit(r) is True],
    }


def strict_pairs(rows):
    """One-to-one matches on the first break bar of the confirmed range.

    The prior 20 bars were available before either entry. Recorded entry
    prices, not later revised closes, must be above that common boundary.
    No nearest-time pairing of unrelated triggers is allowed.
    """
    early = {r["bar"]: r for r in rows if r["type"] == "CALL_BREAKOUT"}
    used, pairs, failures = set(), [], Counter()
    for confirmed in [r for r in rows if r["type"] == "CALL_BREAKOUT_CONFIRMED"]:
        first = confirmed["bar"] - pd.Timedelta(minutes=1)
        a = early.get(first)
        if a is None:
            failures["no_early_signal_on_first_break_bar"] += 1
            continue
        if a["symbol"] != confirmed["symbol"] or a["day"] != confirmed["day"] or a["id"] in used:
            failures["different_session_or_already_used"] += 1
            continue
        delay = (confirmed["detected"] - a["detected"]).total_seconds()
        if not 0 < delay <= 300:
            failures["detection_order_or_delay"] += 1
            continue
        expected = pd.date_range(first - pd.Timedelta(minutes=20), periods=20, freq="min")
        bars = confirmed["bars"]
        if not expected.isin(bars.index).all():
            failures["missing_range_bars"] += 1
            continue
        level = float(bars.loc[expected, "high"].max())
        if not (a["entry"] > level and confirmed["entry"] > level):
            failures["recorded_entries_not_both_beyond_same_range"] += 1
            continue
        pairs.append({"early": a, "confirmed": confirmed, "level": level,
                      "delay_seconds": delay,
                      "entry_deterioration_bps": (confirmed["entry"] / a["entry"] - 1) * 10000})
        used.add(a["id"])
    return pairs, dict(failures)


def pair_results(pairs):
    output, detailed = {}, []
    for horizon in HORIZONS:
        early, confirmed, common_early, common_confirmed, differences = [], [], [], [], []
        for pair in pairs:
            a, b = pair["early"], pair["confirmed"]
            own_a, own_b = fixed_hold(a, horizon), fixed_hold(b, horizon)
            if own_a is not None and own_b is not None:
                early.append(own_a)
                confirmed.append(own_b)
            if own_b is None:
                continue
            same_exit_a = (own_b["exit_price"] / a["entry"] - 1) * 10000
            common_early.append({"return_bps": same_exit_a})
            common_confirmed.append(own_b)
            differences.append(own_b["return_bps"] - same_exit_a)
            detailed.append({"horizon": horizon, "early_id": a["id"], "confirmed_id": b["id"],
                             "early_entry": a["entry"], "confirmed_entry": b["entry"],
                             "level": pair["level"], "delay_seconds": pair["delay_seconds"],
                             "entry_deterioration_bps": pair["entry_deterioration_bps"],
                             "confirming_minute_complete_at_detection": b["detected"].tz_convert("America/New_York").tz_localize(None) >= b["bar"] + pd.Timedelta(minutes=1),
                             "common_exit": own_b["exit_time"], "common_exit_early_bps": same_exit_a,
                             "common_exit_confirmed_bps": own_b["return_bps"]})
        output[str(horizon)] = {"own_horizon_early": stats(early), "own_horizon_confirmed": stats(confirmed),
                                "common_exit_early": stats(common_early), "common_exit_confirmed": stats(common_confirmed),
                                "common_exit_confirmation_minus_early_bps": mean(differences)}
    return output, detailed


def structural_levels(row):
    """Last confirmed 2-left/2-right swing low; fallback prior 20-bar low.

    Stop uses completed pre-detection candles only. Target is the nearest
    original >=1bn positive gamma strike above entry. No hindsight level moves.
    """
    if "CALL" not in row["type"] or "BREAKOUT" not in row["type"]:
        return None, "not_call_breakout"
    bars = row["bars"]
    expected = pd.date_range(row["anchor"] - pd.Timedelta(minutes=20), periods=20, freq="min")
    if not expected.isin(bars.index).all():
        return None, "missing_preentry_structure"
    lows = bars.loc[expected, "low"].to_numpy(dtype=float)
    pivots = [i for i in range(2, len(lows) - 2)
              if lows[i] < min(lows[i-2:i]) and lows[i] <= min(lows[i+1:i+3])]
    index = pivots[-1] if pivots else int(np.argmin(lows))
    stop = float(lows[index])
    if stop >= row["entry"]:
        return None, "stop_not_below_entry"
    result = {"stop": stop, "stop_bar": str(expected[index]),
              "stop_method": "confirmed_swing_low" if pivots else "prior_20bar_low",
              "target": None, "reward_risk": None, "ladder_source_age": "unverified"}
    ctx = row["ctx"]
    gex = ctx.get("gex") or {}
    if not fresh(ctx) or not original(ctx, "ladder") or not gex.get("ladder"):
        result["target_unavailable"] = "no_original_usable_target_snapshot"
        return result, None
    targets = [b["strike"] for b in gex["ladder"]
               if finite(b.get("strike")) and finite(b.get("total"))
               and b["strike"] > row["entry"] and b["total"] >= 1e9]
    if not targets:
        result["target_unavailable"] = "no_positive_target_ahead"
        return result, None
    result.update(target=float(min(targets)),
                  reward_risk=float((min(targets) - row["entry"]) / (row["entry"] - stop)))
    return result, None


def simulate_exit(row, levels, *, with_target=True, horizon=60):
    bars = forward_bars(row, horizon)
    if bars is None:
        return None
    stop, target = levels["stop"], levels["target"] if with_target else None
    exit_price, reason, exit_bar = float(bars.close.iloc[-1]), "time", bars.index[-1]
    ambiguous = False
    for t, bar in bars.iterrows():
        # An opening gap through the stop fills at the worse opening price.
        if float(bar.open) <= stop:
            exit_price, reason, exit_bar = float(bar.open), "stop_gap", t
            break
        if target is not None and float(bar.open) >= target:
            # Conservative limit-fill assumption: no favorable gap improvement.
            exit_price, reason, exit_bar = target, "target_gap", t
            break
        hit_stop, hit_target = float(bar.low) <= stop, target is not None and float(bar.high) >= target
        if hit_stop:
            exit_price, reason, exit_bar = stop, "stop", t
            ambiguous = bool(hit_target)  # OHLC cannot establish which came first.
            break
        if hit_target:
            exit_price, reason, exit_bar = target, "target", t
            break
    return {"return_bps": (exit_price / row["entry"] - 1) * 10000,
            "exit_price": exit_price, "exit_bar": str(exit_bar), "reason": reason,
            "same_bar_ambiguous": ambiguous, "risk_bps": (row["entry"] - stop) / row["entry"] * 10000}


def study(rows):
    horizon_results, horizon_details = {}, []
    groups = selections(rows)
    for name, selected in groups.items():
        common = [r for r in selected if fixed_hold(r, 60) is not None]
        horizon_results[name] = {"parent_n": len(selected), "per_horizon": {}, "common_60m_cohort": {}}
        for horizon in HORIZONS:
            outcomes = []
            for r in selected:
                outcome = fixed_hold(r, horizon)
                if outcome is not None:
                    outcomes.append(outcome)
                    horizon_details.append({"id": r["id"], "selection": name, "horizon": horizon, **outcome})
            horizon_results[name]["per_horizon"][str(horizon)] = stats(outcomes)
            horizon_results[name]["common_60m_cohort"][str(horizon)] = stats([fixed_hold(r, horizon) for r in common])
    pairs, unmatched = strict_pairs(rows)
    paired, pair_details = pair_results(pairs)
    structural, exit_details = {}, []
    for name in ("all_calls", "price_Bplus", "price_Bplus_room"):
        selected = groups[name]
        fixed, stop_only, stop_target = [], [], []
        unavailable = Counter()
        all_stop_base, all_stop_outcomes = [], []
        nonoverlap = {"fixed": [], "stop_only": [], "stop_target": []}
        free_at = None
        days = defaultdict(lambda: {"fixed": [], "stop_only": [], "stop_target": []})
        for r in selected:
            levels, why = structural_levels(r)
            if why:
                unavailable[why] += 1
                continue
            base = fixed_hold(r, 60)
            if base is None:
                unavailable["incomplete_60m_price_window"] += 1
                continue
            stop = simulate_exit(r, levels, with_target=False)
            all_stop_base.append(base)
            all_stop_outcomes.append(stop)
            if levels["target"] is None:
                unavailable[levels["target_unavailable"]] += 1
                exit_details.append({"id": r["id"], "selection": name, **levels,
                                     "fixed_60m_bps": base["return_bps"], "stop_only": stop, "stop_target": None})
                continue
            target = simulate_exit(r, levels)
            fixed.append(base)
            stop_only.append(stop)
            stop_target.append(target)
            if free_at is None or r["detected"] >= free_at:
                nonoverlap["fixed"].append(base)
                nonoverlap["stop_only"].append(stop)
                nonoverlap["stop_target"].append(target)
                free_at = pd.Timestamp(base["exit_time"]).tz_localize("America/New_York").tz_convert("UTC")
            for key, outcome in (("fixed", base), ("stop_only", stop), ("stop_target", target)):
                days[r["day"]][key].append(outcome)
            exit_details.append({"id": r["id"], "selection": name, **levels,
                                 "fixed_60m_bps": base["return_bps"], "stop_only": stop, "stop_target": target})
        structural[name] = {"parent_n": len(selected), "unavailable": dict(unavailable),
                            "all_valid_stops_fixed_60m": stats(all_stop_base),
                            "all_valid_stops_stop_only": stats(all_stop_outcomes),
                            "fixed_60m_same_cohort": stats(fixed), "stop_only": stats(stop_only),
                            "stop_target": stats(stop_target),
                            "stop_target_reasons": dict(Counter(r["reason"] for r in stop_target)),
                            "ambiguous_bars_stop_first": sum(r["same_bar_ambiguous"] for r in stop_target),
                            "nonoverlap_common_60m_episodes": {k: stats(v) for k, v in nonoverlap.items()},
                            "by_day": {day: {k: stats(v) for k, v in outcomes.items()} for day, outcomes in days.items()}}
    return {"timely_signals": len(rows), "sessions": sorted({r["day"] for r in rows}),
            "by_type": dict(Counter(r["type"] for r in rows)), "horizons": horizon_results,
            "forming_entry_bars_at_detection": dict(Counter(r["type"] for r in rows
                if r["detected"].tz_convert("America/New_York").tz_localize(None) < r["bar"] + pd.Timedelta(minutes=1))),
            "pairing": {"pairs": len(pairs), "unmatched_confirmations": unmatched,
                        "mean_delay_seconds": mean([p["delay_seconds"] for p in pairs]),
                        "mean_entry_deterioration_bps": mean([p["entry_deterioration_bps"] for p in pairs]),
                        "outcomes": paired}, "structural": structural}, horizon_details, pair_details, exit_details


def markdown(report):
    def fmt(v):
        return f"{v:+.2f}" if v is not None else "—"
    lines = ["# Timing and structural-exit study", "",
             "Calls only; November 5 excluded; regular-hours detections. Gross underlying bps, not option P&L.",
             f"{report['timely_signals']} timely original decisions across {len(report['sessions'])} sessions; unlike the previous report, short-horizon tests can include entries too late for a full 30-minute outcome.", "",
             "## Holding horizons: available cohort at each horizon", "",
             "| Selection | 5m n / bps | 10m n / bps | 15m n / bps | 30m n / bps | 60m n / bps |",
             "|---|---:|---:|---:|---:|---:|"]
    for name, result in report["horizons"].items():
        lines.append("| " + name + " | " + " | ".join(f"{result['per_horizon'][str(h)]['n']} / {fmt(result['per_horizon'][str(h)]['mean_bps'])}" for h in HORIZONS) + " |")
    lines += ["", "## Holding horizons: SAME signals with a complete 60-minute window", "",
              "| Selection | n | 5m bps | 10m bps | 15m bps | 30m bps | 60m bps |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, result in report["horizons"].items():
        values = result["common_60m_cohort"]
        lines.append(f"| {name} | {values['60']['n']} | " + " | ".join(fmt(values[str(h)]["mean_bps"]) for h in HORIZONS) + " |")
    p = report["pairing"]
    lines += ["", "## Strict same-break pairs", "",
              "Early squeeze/RSI triggers and confirmed 20-bar range breaks are DIFFERENT detectors. Pair only when the early signal is on the confirmed pattern's first break bar, both recorded entries exceed the same prior 20-bar high, and detection order is valid. Each early signal can be used once.", "",
              f"Pairs: {p['pairs']}; mean detection delay: {fmt(p['mean_delay_seconds'])} seconds; mean confirmation entry deterioration: {fmt(p['mean_entry_deterioration_bps'])} bps.", "",
              "| Horizon | Paired own-horizon n | Early own horizon | Confirmed own horizon | Common-exit n | Early common exit | Confirmed common exit |", "|---|---:|---:|---:|---:|---:|---:|"]
    for h, x in p["outcomes"].items():
        lines.append(f"| {h}m | {x['own_horizon_early']['n']} | {fmt(x['own_horizon_early']['mean_bps'])} | {fmt(x['own_horizon_confirmed']['mean_bps'])} | {x['common_exit_early']['n']} | {fmt(x['common_exit_early']['mean_bps'])} | {fmt(x['common_exit_confirmed']['mean_bps'])} |")
    lines += ["", "## Structural exits: exactly the SAME eligible 60-minute cohort", "",
              "Stop: last confirmed 2-left/2-right swing low in the preceding 20 completed one-minute bars; fallback their minimum. Target: nearest original >=1bn positive GEX strike above entry. Frozen at entry. If both stop and target hit one bar, stop first; opening gaps through the stop fill at the worse open. No stop/target parameter sweep.", "",
              "| Selection | n | Fixed 60m bps | Stop only bps | Stop + target bps | Stop + target win % |", "|---|---:|---:|---:|---:|---:|"]
    for name, x in report["structural"].items():
        lines.append(f"| {name} | {x['stop_target']['n']} | {fmt(x['fixed_60m_same_cohort']['mean_bps'])} | {fmt(x['stop_only']['mean_bps'])} | {fmt(x['stop_target']['mean_bps'])} | {fmt(x['stop_target']['win_pct'])} |")
    lines += ["", "### Stop-only coverage, including signals with no gamma target ahead", "",
              "No target is invented. This comparison needs a valid price stop, but does not require a gamma target.", "",
              "| Selection | n | Fixed 60m bps | Stop-only bps |", "|---|---:|---:|---:|"]
    for name, x in report["structural"].items():
        base, stop = x["all_valid_stops_fixed_60m"], x["all_valid_stops_stop_only"]
        lines.append(f"| {name} | {base['n']} | {fmt(base['mean_bps'])} | {fmt(stop['mean_bps'])} |")
    lines += ["", "### Nonoverlapping common 60-minute episodes", "",
              "Same entry subset for every exit rule; wait until the fixed 60m endpoint before admitting another signal. No extra trades from earlier stop exits.", "",
              "| Selection | Episodes | Fixed bps | Stop-only bps | Stop+target bps |", "|---|---:|---:|---:|---:|"]
    for name, x in report["structural"].items():
        z = x["nonoverlap_common_60m_episodes"]
        lines.append(f"| {name} | {z['fixed']['n']} | {fmt(z['fixed']['mean_bps'])} | {fmt(z['stop_only']['mean_bps'])} | {fmt(z['stop_target']['mean_bps'])} |")
    lines += ["", "## Limits", "",
              f"- Confirmed signals whose confirming minute was still forming at detection: {report['forming_entry_bars_at_detection'].get('CALL_BREAKOUT_CONFIRMED', 0)}/{report['by_type'].get('CALL_BREAKOUT_CONFIRMED', 0)}. Historical 'confirmed' cards therefore do NOT uniformly represent two completed candle closes.",
              "- Read-only retrospective study; thresholds were fixed, no live strategy changed. No untouched holdout.",
              "- Forward bars begin AFTER the detection minute; no pre-detection high/low is used for outcome excursions. A 5m label is five full subsequent minute bars, not tick-exact elapsed time.",
              "- Entry is the recorded price; ignored detection-minute excursions/fills mean structural exits are a bar-based approximation, not a tick-accurate execution test.",
              "- Historical ladder source ages remain unknown; target/room results are exploratory. Missing targets are excluded, never replaced with invented levels.",
              "- Pairing conditions on confirmation having occurred and cannot measure all failed early attempts. A common endpoint isolates entry-price differences, not causal proof of signal superiority.",
              "- Signals overlap and are not independent trades. Broader-horizon samples differ; use the common-60m table for fair horizon comparisons.",
              "- JSON includes unmatched/missing counts and per-day exits; CSV/JSONL preserve individual observations. No theta/IV/spread/slippage costs (except explicit stop-gap logic)."]
    return "\n".join(lines) + "\n"


def run(db, manifest, output):
    output.mkdir(parents=True, exist_ok=False)
    spec = {"direction": "CALL", "excluded_dates": ["2026-11-05"], "horizons": HORIZONS,
            "pairing": "exact confirmed first-break bar; one-to-one; recorded entries above shared 20-bar range",
            "structural_stop": "last 2-left/2-right confirmed low among 20 completed bars; fallback minimum",
            "structural_target": "nearest original positive >=1bn strike above entry",
            "max_hold": 60, "ambiguous_bar": "stop_first", "script_sha256": file_hash(Path(__file__))}
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    rows = load_inputs(db, manifest)
    report, horizons, pairs, exits = study(rows)
    report["spec"] = spec
    report["source_manifest_sha256"] = file_hash(manifest)
    report["inputs_sha256"] = hashlib.sha256(json.dumps([{k: v for k, v in r.items()
        if k not in ("bars", "bar", "detected", "anchor")} for r in rows], sort_keys=True).encode()).hexdigest()
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    (output / "report.md").write_text(markdown(report))
    pd.DataFrame(horizons).to_csv(output / "horizons.csv", index=False)
    pd.DataFrame(pairs).to_csv(output / "paired_entries.csv", index=False)
    with (output / "structural_exits.jsonl").open("w") as handle:
        for result in exits:
            handle.write(json.dumps(result, allow_nan=False) + "\n")
    print(markdown(report))
    print(f"Artifacts: {output}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/trades.db"))
    parser.add_argument("--manifest", type=Path, default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.db, args.manifest, args.output)
