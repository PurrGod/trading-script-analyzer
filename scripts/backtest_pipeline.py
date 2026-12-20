"""End-to-end corrected signal policies, shared entries/exits and a single book.

All inputs are offline; source-clock GEX comparison is restricted to sessions
actually available from the vendor. No legacy write times are called fresh.
"""

import argparse
import asyncio
import json
import sys
from collections import Counter
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from scripts.backtest_timing_exits import stats
from scripts.repair_signal_data import file_hash
from src.config import settings
from src.data.gex_history_replay import HistoryGexReplay
from src.engine.entry_geometry import structural_stop
from src.engine.price_gamma import assess
from src.engine.scoring import score_signal
from src.engine.veto import final_action
from src.runner.watch import _load_today, explain_setup

POLICIES = ("price_only", "weighted_price_gamma", "directional_candidate")
EXITS = ("fixed_5m", "fixed_10m", "fixed_15m", "fixed_30m", "fixed_60m",
         "structural_stop", "structural_stop_target")


class NoGamma:
    def at(self, *args, **kwargs):
        return None


def decisions(kind, context):
    price = deepcopy(context)
    for key in ("gex", "gex_structural", "early_pull", "exhaustion", "exhaustion_hint"):
        price.pop(key, None)
    price.update(gex_score_eligible=False, scoring_profile="baseline")
    price_score = score_signal(kind, price, profile="baseline")
    price.update(score=price_score.total, tier=price_score.tier)
    price["verdict"] = explain_setup(kind, price)[0]
    price_final = final_action(kind, price, setup_verdict=price["verdict"], require_gex=False)
    price_action, price_reason = price_final["entry_decision"], price_final["reason"]
    weighted = deepcopy(context)
    baseline_score = score_signal(kind, deepcopy(context), profile="baseline")
    weighted.update(score=context["score_baseline_profile"],
                    tier=context["tier_baseline_profile"],
                    verdict=context.get("setup_verdict_baseline", context["verdict_baseline"]),
                    scoring_profile="baseline")
    weighted_final = final_action(kind, weighted, setup_verdict=weighted["verdict"])
    weighted_action, weighted_reason = weighted_final["entry_decision"], weighted_final["reason"]
    shadow = assess(kind, context, price_breakdown=baseline_score.breakdown, symbol="QQQ")
    backbone = assess(kind, price, price_breakdown=baseline_score.breakdown,
                      symbol="QQQ", require_gamma=False)
    return {
        "price_only": {"take": price_final["verdict"] == "TAKE",
                       "setup_headline": price["verdict"],
                       "headline": price_final["verdict"], "entry": price_action,
                       "reason": price_reason, "score": price_score.total},
        "weighted_price_gamma": {
            "take": weighted_final["verdict"] == "TAKE",
            "setup_headline": weighted["verdict"],
            "headline": weighted_final["verdict"], "entry": weighted_action,
            "reason": weighted_reason, "score": weighted["score"]},
        "weighted_entry_go": {
            "take": weighted["verdict"] == "TAKE" and weighted_action == "GO",
            "headline": weighted_final["verdict"], "entry": weighted_action,
            "reason": weighted_reason, "score": weighted["score"]},
        "candidate_price_backbone": {
            "take": backbone.verdict == "TAKE", "headline": backbone.verdict,
            "entry": "GO" if backbone.verdict == "TAKE" else "WAIT",
            "reason": ",".join(backbone.reasons), "score": backbone.price_points},
        "directional_candidate": {"take": shadow.verdict == "TAKE",
                                  "headline": shadow.verdict,
                                  "entry": "GO" if shadow.verdict == "TAKE" else "WAIT",
                                  "reason": ",".join(shadow.reasons),
                                  "score": shadow.price_points},
    }


def geometry(event):
    """One frozen structural stop and optional gamma target for every policy."""
    start = event["entry_time"]
    stop_data = structural_stop(event["bars"], event["type"], as_of=start)
    if stop_data is None:
        return None
    call = event["direction"] == "CALL"
    stop = stop_data["stop"]
    sign = 1 if call else -1
    if sign * (event["entry"] - stop) <= 0:
        return None
    ladder = (event["ctx"].get("gex") or {}).get("ladder") or []
    targets = [float(b["strike"]) for b in ladder
               if isinstance(b.get("strike"), int | float)
               and isinstance(b.get("total"), int | float)
               and b["total"] >= 1e9 and sign * (b["strike"]-event["entry"]) > 0]
    target = min(targets, key=lambda x: sign*(x-event["entry"])) if targets else None
    return {"stop": stop, "target": target,
            "method": stop_data["method"]}


def exit_trade(event, style):
    horizon = int(style.split("_")[1][:-1]) if style.startswith("fixed") else 60
    structural = style.startswith("structural")
    start = event["entry_time"]
    close = start.normalize() + pd.Timedelta(hours=16)
    end = min(start + pd.Timedelta(minutes=horizon), close)
    expected = pd.date_range(start, end-pd.Timedelta(minutes=1), freq="min")
    if not len(expected) or not expected.isin(event["bars"].index).all():
        raise ValueError("Cannot execute through missing price bars")
    bars = event["bars"].loc[expected]
    sign = 1 if event["direction"] == "CALL" else -1
    stop = event["geometry"]["stop"]
    target = event["geometry"]["target"] if style == "structural_stop_target" else None
    price, exit_at = float(bars.close.iloc[-1]), end
    reason = ("session_close"
              if end == close and end < start+pd.Timedelta(minutes=horizon) else "time")
    ambiguous = False
    if structural:
        for t, bar in bars.iterrows():
            gap_stop = sign * (float(bar.open)-stop) <= 0
            gap_target = target is not None and sign * (float(bar.open)-target) >= 0
            hit_stop = float(bar.low) <= stop if sign > 0 else float(bar.high) >= stop
            hit_target = target is not None and (
                float(bar.high) >= target if sign > 0 else float(bar.low) <= target)
            if gap_stop:
                price, reason = float(bar.open), "stop_gap"
            elif gap_target:
                price, reason = target, "target_gap"
            elif hit_stop:
                price, reason = stop, "stop"
                ambiguous = bool(hit_target)
            elif hit_target:
                price, reason = target, "target"
            else:
                continue
            # Intrabar order is unknown: reserve the book until the minute ends.
            exit_at = t + pd.Timedelta(minutes=1)
            break
    return {"return_bps": sign*(price/event["entry"]-1)*10000,
            "exit_time": exit_at, "exit_price": price, "reason": reason,
            "ambiguous_stop_first": ambiguous, "target_available": target is not None}


def execute_book(events, policy, style, direction=None):
    selected, trades = [], []
    free_at = None
    for event in sorted(events, key=lambda e: (e["entry_time"], e["type"])):
        if direction is not None and event["direction"] != direction:
            continue
        if not event["decisions"][policy]["take"]:
            continue
        selected.append(event)
        if free_at is not None and event["entry_time"] < free_at:
            continue
        outcome = exit_trade(event, style)
        trades.append({"id": event["id"], "direction": event["direction"],
                       "day": event["day"], "type": event["type"],
                       "entry_time": event["entry_time"], "entry_price": event["entry"],
                       "stop": event["geometry"]["stop"],
                       "target": event["geometry"]["target"], **outcome})
        free_at = outcome["exit_time"]
    result = stats(trades)
    equity = np.cumsum([t["return_bps"] for t in trades])
    peaks = np.maximum.accumulate(np.r_[0., equity])
    result.update(signals_eligible=len(selected),
                  sum_bps_proxy=float(equity[-1]) if len(equity) else 0.,
                  max_drawdown_bps_proxy=float(np.max(peaks-np.r_[0., equity])),
                  exit_reasons=dict(Counter(t["reason"] for t in trades)),
                  ambiguous_bars=sum(t["ambiguous_stop_first"] for t in trades),
                  days={d: stats([t for t in trades if t["day"] == d])
                        for d in sorted({e["day"] for e in events})})
    return result, trades


async def run(manifest, history_dir, output):
    output.mkdir(parents=True, exist_ok=False)
    spec = {
        "symbol": "QQQ", "excluded_dates": ["2026-11-05"],
        "policies": POLICIES, "exits": EXITS,
        "entry": "next-minute open after closed-bar signal; no transport delay",
        "actionable": "risk_v2 final TAKE iff ENTRY GO; raw setup kept secondary",
        "entry_risk": "valid pre-entry swing/extreme stop required for ALL exit styles",
        "book": "one QQQ position across both directions; ordinary before confirmed on ties",
        "cutoff": "all positions close by 16:00 ET; no overnight",
        "structural": ("fixed pre-entry 2-left/2-right pivot or20bar extreme; "
                       "optional >=1bn positive gamma target; stop first on "
                       "ambiguous bars; worse gap fills"),
        "comparison": ("primary: identical source-clock GEX-available events; "
                       "broader price-only secondary"),
        "source_limits": ("vendor history exposes Nov5/6/9; "
                          "excluded Nov5 leaves TWO strict sessions"),
        "weights": "current baseline settings; no weights fitted",
        "htf_score_enabled": settings.htf_score_enabled,
        "code_sha256": {p: file_hash(Path(p)) for p in (
            "src/runner/watch.py", "src/engine/scoring.py", "src/engine/veto.py",
            "src/engine/price_gamma.py", "src/engine/timeframe.py",
            "src/data/gex_history_replay.py")},
        "script_sha256": file_hash(Path(__file__)),
    }
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    sources = json.loads(manifest.read_text())["price_and_archive_sources"]
    source_cache, events, coverage = {}, [], {}
    provider_options = dict(
        max_age=settings.gexfocus_max_age_seconds,
        stream_max_age=settings.gexfocus_stream_max_age_seconds,
        score_enabled=settings.gexfocus_score_enabled, gex_points=settings.gexfocus_gex_points,
        flow_points=settings.gexfocus_flow_points, ladder_enabled=settings.gexfocus_ladder_enabled,
        structure_enabled=settings.gexfocus_structure_enabled,
        velocity_points=settings.gexfocus_velocity_points)
    spec["gex_settings"] = provider_options
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    for name, source in sources.items():
        if not name.startswith("QQQ:") or name.endswith("2026-11-05"):
            continue
        day, path = name.split(":")[1], Path(source["path"])
        if str(path) not in source_cache:
            if file_hash(path) != source["sha256"]:
                raise RuntimeError(f"Changed candle source: {path}")
            source_cache[str(path)] = pd.read_parquet(path).sort_index()
        bars = source_cache[str(path)]
        end = pd.Timestamp(day) + pd.Timedelta(hours=16)
        expected = pd.date_range(pd.Timestamp(day)+pd.Timedelta(hours=9, minutes=30),
                                 periods=390, freq="min")
        if not expected.isin(bars.index).all():
            raise ValueError(f"Incomplete RTH session: {day}")
        gex_path, ndf_path = history_dir/f"gex_{day}.json", history_dir/f"ndf_{day}.json"
        replay = (HistoryGexReplay("QQQ", gex_path, ndf_path, **provider_options)
                  if gex_path.exists() else NoGamma())
        frame = bars.loc[bars.index < end].tail(1200)
        _, signals, _, _ = await _load_today(
            "QQQ", day=day, replay_bars=frame, replay_gex_override=replay)
        info = coverage[day] = Counter(raw_signals=len(signals))
        for signal in signals:
            start = pd.Timestamp(signal["bar_ts"]) + pd.Timedelta(minutes=1)
            if not 930 <= start.hour*100+start.minute < 1600 or start not in bars.index:
                info["outside_entry_session"] += 1
                continue
            ctx = signal["ctx"]
            gex = ctx.get("gex") or {}
            available = (gex.get("_stale") is False and gex.get("_ladder_stale") is False
                         and bool(gex.get("ladder")))
            event = {"id": f"QQQ|{signal['type']}|{signal['bar_ts']}",
                     "type": signal["type"], "day": day,
                     "direction": "CALL" if "CALL" in signal["type"] else "PUT",
                     "entry_time": start, "entry": float(bars.loc[start, "open"]),
                     "ctx": ctx, "bars": bars, "gamma_available": available}
            event["geometry"] = geometry(event)
            if event["geometry"] is None:
                info["invalid_initial_structure"] += 1
                continue
            event["decisions"] = decisions(signal["type"], ctx)
            info["valid_events"] += 1
            info["gamma_available"] += available
            info["flow_available"] += gex.get("_flow_stale") is False
            events.append(event)
    common = [e for e in events if e["gamma_available"]]
    if not common:
        raise ValueError("No source-clock GEX overlap; empty books are not performance evidence")
    report = {"spec": spec, "coverage": {d: dict(c) for d,c in coverage.items()},
              "common_gamma_days": sorted({e["day"] for e in common}),
              "common_gamma_events": len(common), "all_price_events": len(events),
              "source_manifest_sha256": file_hash(manifest),
              "history_sha256": {p.name: file_hash(p) for p in history_dir.glob("*.json")},
              "primary": {}, "broad_price_only": {}, "hidden_entry_gate": {},
              "decision_diagnostics": {}, "candidate_price_backbone": {}}
    export = []
    for scope, direction in (("combined", None), ("calls", "CALL"), ("puts", "PUT")):
        report["primary"][scope] = {}
        for policy in POLICIES:
            report["primary"][scope][policy] = {}
            for style in EXITS:
                result, trades = execute_book(common, policy, style, direction)
                report["primary"][scope][policy][style] = result
                export.extend({"scope": scope, "policy": policy, "exit_style": style, **t}
                              for t in trades)
    for style in EXITS[:-1]:
        report["broad_price_only"][style] = execute_book(events, "price_only", style)[0]
    for style in EXITS:
        report["hidden_entry_gate"][style] = execute_book(common, "weighted_entry_go", style)[0]
        report["candidate_price_backbone"][style] = execute_book(
            common, "candidate_price_backbone", style)[0]
    for policy in (*POLICIES, "weighted_entry_go", "candidate_price_backbone"):
        report["decision_diagnostics"][policy] = {
            "setup_headlines": dict(Counter(
                e["decisions"][policy].get("setup_headline", e["decisions"][policy]["headline"])
                for e in common)),
            "headlines": dict(Counter(e["decisions"][policy]["headline"] for e in common)),
            "entries": dict(Counter(e["decisions"][policy]["entry"] for e in common)),
            "take_but_entry_not_go": sum(
                e["decisions"][policy]["headline"] == "TAKE"
                and e["decisions"][policy]["entry"] != "GO" for e in common),
            "reasons": dict(Counter(e["decisions"][policy]["reason"] for e in common)),
        }
    (output / "report.json").write_text(json.dumps(report, indent=2, default=str, allow_nan=False))
    (output / "report.md").write_text(markdown(report))
    pd.DataFrame(export).to_csv(output / "trades.csv", index=False)
    with (output / "signals.jsonl").open("w") as handle:
        for e in events:
            handle.write(json.dumps({k:v for k,v in e.items() if k != "bars"},
                                    default=str, allow_nan=False)+"\n")
    print(markdown(report))
    return report


def markdown(report):
    def f(value): return "—" if value is None else f"{value:+.2f}"
    lines = ["# Corrected pipeline / single-position backtest", "",
             "Gross underlying bps, NOT option P&L or account returns. QQQ; November 5 excluded.",
             f"Primary common GEX days: {', '.join(report['common_gamma_days'])}; "
             f"{report['common_gamma_events']} valid shared events.",
             "Primary policies see identical price/GEX data, triggers, entries and exit rules. "
             "Price-only entry scoring discards gamma/flow. Headline TAKE requires ENTRY GO. "
             "Raw setup quality is secondary, not a competing action. "
             "The shared structural-target exit uses GEX for ALL entry policies; fixed/stop-only "
             "rows are the fully gamma-free price controls.", ""]
    for scope, policies in report["primary"].items():
        lines += [f"## {scope}", "",
                  ("| Exit | Price-only n / mean bps | Weighted price+GEX n / mean | "
                   "Directional candidate n / mean |"),
                  "|---|---:|---:|---:|"]
        for style in EXITS:
            cells = [f"{policies[p][style]['n']} / {f(policies[p][style]['mean_bps'])}"
                     for p in POLICIES]
            lines.append(f"| {style} | "+" | ".join(cells)+" |")
    lines += ["", "## Broader price-only benchmark (NOT a gamma comparison)", "",
              "| Exit | Trades | Mean bps |", "|---|---:|---:|"]
    for style,x in report["broad_price_only"].items():
        lines.append(f"| {style} | {x['n']} | {f(x['mean_bps'])} |")
    diagnostic = report["decision_diagnostics"]["weighted_price_gamma"]
    lines += ["", "## Candidate price-backbone ablation", "",
              "Same candidate price direction/score/extension rules, with and without gamma. "
              "This isolates gamma gating from the candidate's faster price-direction logic.", "",
              "| Exit | Candidate price only n / mean | Candidate + gamma n / mean |",
              "|---|---:|---:|"]
    for style, a in report["candidate_price_backbone"].items():
        b = report["primary"]["combined"]["directional_candidate"][style]
        lines.append(f"| {style} | {a['n']} / {f(a['mean_bps'])} | "
                     f"{b['n']} / {f(b['mean_bps'])} |")
    lines += ["", "## Headline / entry-gate integration", "",
              f"Weighted setup TAKE: {diagnostic['setup_headlines'].get('TAKE', 0)}; "
              f"final TAKE: {diagnostic['headlines'].get('TAKE', 0)}; "
              f"TAKE but ENTRY not GO: {diagnostic['take_but_entry_not_go']}; "
              f"ENTRY GO trades at30m: {report['hidden_entry_gate']['fixed_30m']['n']}.",
              "Risk-v2 cards display the recorded final action and its entry reason. "
              "Legacy snapshots are labeled setup-only and are never reclassified."]
    lines += ["", "## Limits", "",
              ("- Only TWO nonexcluded vendor-history sessions are currently available. "
               "No claim of out-of-sample validation or profitability."),
              ("- Historical source clocks are used as-of; original publication latency/"
               "inventory methodology is not independently certified."),
              ("- Missing live stream gamma flip / aggregate gex_total fields are NOT invented. "
               "GEX maps are minute snapshots; NDF is subsampled every10 records. "
               "Derived velocity/drift need not equal the original live stream."),
              ("- Next-open fills assume zero polling/transport delay. "
               "No option spreads, theta, IV, fees or execution model."),
              ("- Ordinary live squeeze signals can fire intrabar. This is a closed-bar replay; "
               "minute OHLC cannot reproduce every historical intrabar signal."),
              ("- Structural target is optional; absent targets fall back to the same stop/time "
               "exit. Initial structural risk must be valid for all styles. "
               "EOD truncation is explicit in each trade."),
              ("- Intrabar stop/target ambiguity is stop-first; opening stop gaps fill at the "
               "worse open. Positions remain reserved to bar end on intrabar exits."),
              ("- Calls/puts tables are separate diagnostic books. The combined table enforces "
               "ONE QQQ position across both directions. "
               "No overlapping positions or overnight holds."),
              ("- No weights/thresholds optimized and no headline policy promoted. Per-trade "
               "drawdown/summed bps are unleveraged proxy statistics, not account returns.")]
    return "\n".join(lines)+"\n"


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path,
                        default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--history-dir", type=Path,
                        default=Path("data/backtests/pipeline-history-inputs-2026-11-09"))
    parser.add_argument("--output", type=Path, required=True)
    args=parser.parse_args()
    asyncio.run(run(args.manifest,args.history_dir,args.output))
