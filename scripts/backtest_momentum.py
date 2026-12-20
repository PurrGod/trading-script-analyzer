"""Offline momentum-v1 comparison. Gross underlying proxies, NOT option P&L.

Reads hash-verified repair price inputs and existing source-clock GEX history.
Never calls a market API or writes live state, outcomes, archives or old reports.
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

from scripts.backtest_pipeline import NoGamma, execute_book, exit_trade, geometry
from scripts.repair_signal_data import file_hash
from src.config import settings
from src.data.gex_history_replay import HistoryGexReplay
from src.engine.decision import decide
from src.engine.entry_geometry import finite
from src.runner.watch import _load_today

POLICIES = ("legacy_risk_v2", "momentum_price_only", "momentum_price_gamma")
EXITS = ("fixed_5m", "fixed_10m", "fixed_30m", "structural_stop")


def fill_decisions(signal, entry_time, fill):
    """Recheck new decisions at the modeled fill, not the earlier trigger close."""
    ctx = deepcopy(signal["ctx"])
    ctx.update(execution_reference_price=fill, entry_as_of=str(entry_time))
    anchor, atr = ctx.get("entry_extension_anchor"), ctx.get("entry_atr")
    if finite(anchor) and finite(atr) and atr > 0:
        ctx["entry_extension_atr"] = abs(fill-anchor)/atr
    price = decide(signal["type"], ctx, require_gex=False)
    gamma = decide(signal["type"], ctx, require_gex=True)
    return {"momentum_price_only": {"take": price["entry_decision"] == "GO", **price},
            "momentum_price_gamma": {"take": gamma["entry_decision"] == "GO", **gamma}}


def session_interval(trades):
    """Session-cluster bootstrap; overlapping alerts are not independent trials."""
    days = sorted({t["day"] for t in trades})
    if len(days) < 2:
        return None
    groups = [[t["return_bps"] for t in trades if t["day"] == day] for day in days]
    rng = np.random.default_rng(0)
    samples = [np.mean([v for i in rng.integers(0, len(days), len(days)) for v in groups[i]])
               for _ in range(2000)]
    return [float(v) for v in np.percentile(samples, [2.5, 97.5])]


def summarize(events):
    report = {}
    for policy in POLICIES:
        report[policy] = {}
        for style in EXITS:
            result, trades = execute_book(events, policy, style)
            result["session_cluster_mean_95pct"] = session_interval(trades)
            report[policy][style] = result
    return report


async def run(manifest, history_dir, output, *, symbols=("QQQ", "SPY"), days=()):
    output.mkdir(parents=True, exist_ok=False)
    sources = json.loads(manifest.read_text())["price_and_archive_sources"]
    events, coverage, loaded = [], {}, {}
    requested = {s.upper() for s in symbols}
    spec = {
        "policy": "momentum_v1", "validation": "retrospective_not_holdout",
        "symbols_requested": sorted(requested), "days_requested": list(days),
        "excluded_dates": ["2026-11-05"], "exits": EXITS,
        "entry": "next-minute open; zero transport delay; new gates rechecked at fill",
        "book": "one position per symbol across both directions; no overnight holds",
        "comparison": "new price-only and price+gamma share identical new price setups; "
                      "legacy also differs in trigger definitions, not just filters",
        "profile_and_sr": "advisory only; no purported marginal gate improvement",
        "gamma_floors": settings.entry_gamma_min_by_symbol,
        "room_r": settings.entry_min_room_r,
        "max_extension_atr": settings.entry_max_extension_atr,
        "manifest_sha256": file_hash(manifest),
        "code_sha256": {name: file_hash(Path(name)) for name in (
            "src/engine/decision.py", "src/engine/momentum_setups.py", "src/engine/location.py",
            "src/engine/entry_geometry.py", "src/runner/watch.py", __file__)},
    }
    for identity, source in sorted(sources.items()):
        symbol, separator, day = identity.partition(":")
        if not separator:
            continue  # the repair manifest also contains non-price archive metadata
        if symbol not in requested or day == "2026-11-05" or (days and day not in days):
            continue
        path = Path(source["path"])
        if str(path) not in loaded:
            if file_hash(path) != source["sha256"]:
                raise ValueError(f"Changed candle source: {path}")
            bars = pd.read_parquet(path).sort_index()
            if bars.index.tz is not None:
                bars.index = bars.index.tz_convert("America/New_York").tz_localize(None)
            if bars.index.has_duplicates:
                raise ValueError(f"Duplicate candle identities: {path}")
            loaded[str(path)] = bars
        bars = loaded[str(path)]
        start = pd.Timestamp(day) + pd.Timedelta(hours=9, minutes=30)
        end = pd.Timestamp(day) + pd.Timedelta(hours=16)
        expected = pd.date_range(start, periods=390, freq="min")
        if not expected.isin(bars.index).all():
            coverage[identity] = {"status": "incomplete_price_session"}
            continue
        info = coverage[identity] = Counter()
        frame = bars.loc[bars.index < end].tail(1200)
        # The supplied history bundle is QQQ-specific. Never borrow its ladders
        # for another ticker whose files are not explicitly available.
        prefix = "" if symbol == "QQQ" else f"{symbol}_"
        gp, fp = (history_dir/f"{prefix}gex_{day}.json",
                  history_dir/f"{prefix}ndf_{day}.json")
        for policy in ("risk_v2", "momentum_v1"):
            replay = HistoryGexReplay(symbol, gp, fp) if gp.exists() else NoGamma()
            _, signals, _, _ = await _load_today(
                symbol, day=day, replay_bars=frame, replay_gex_override=replay,
                decision_policy=policy)
            for signal in signals:
                ctx = signal["ctx"]
                if policy == "momentum_v1" and ctx.get("signal_stream") != "main":
                    info["research_events"] += 1
                    continue
                entry_time = pd.Timestamp(signal["bar_ts"]) + pd.Timedelta(minutes=1)
                if not start <= entry_time < end or entry_time not in bars.index:
                    info["outside_entry_session"] += 1
                    continue
                event = {
                    "id": f"{symbol}|{policy}|{signal['type']}|{signal['bar_ts']}",
                    "type": signal["type"], "symbol": symbol, "day": day,
                    "direction": "CALL" if signal["type"].startswith("CALL_") else "PUT",
                    "setup_kind": ctx.get("setup_kind"), "entry_time": entry_time,
                    "entry": float(bars.loc[entry_time, "open"]), "bars": bars, "ctx": ctx,
                    "decisions": {p: {"take": False} for p in POLICIES},
                }
                event["geometry"] = geometry(event)
                if event["geometry"] is None:
                    info["invalid_structure"] += 1
                    continue
                event["geometry"]["target"] = None  # all exits here are gamma-free
                if policy == "risk_v2":
                    event["decisions"]["legacy_risk_v2"] = {
                        "take": ctx.get("verdict") == "TAKE", "reason": ctx.get("entry_reason")}
                else:
                    event["decisions"].update(fill_decisions(signal, entry_time, event["entry"]))
                    for p in POLICIES[1:]:
                        info[f"{p}:{event['decisions'][p]['entry_decision']}"] += 1
                gamma = ctx.get("gex") or {}
                event["gamma_available"] = (gamma.get("_stale") is False
                                            and gamma.get("_ladder_stale") is False
                                            and bool(gamma.get("ladder")))
                info[policy] += 1
                events.append(event)
    report = {"spec": spec, "coverage": coverage, "symbols": {},
              "missing_price_symbols": sorted(requested-{e["symbol"] for e in events}),
              "limits": ["Gross underlying proxies, not executable option P&L or account returns.",
                         "No untouched holdout; no profitability claim; no fitted thresholds.",
                         "Source-clock history is not certified original publication latency.",
                         "Profile/SR are observed references, not validated gates."]}
    for symbol in sorted({e["symbol"] for e in events}):
        subset = [e for e in events if e["symbol"] == symbol]
        common = [e for e in subset if e["gamma_available"]]
        main = [e for e in subset if e["setup_kind"] in (
            "price_range_breakout", "price_pullback_continuation")]
        report["symbols"][symbol] = {
            "all_available": summarize(subset), "common_gamma": summarize(common),
            "gamma_sessions": sorted({e["day"] for e in common}),
            "setup_counts": dict(Counter(e["setup_kind"] for e in main)),
            "by_setup": {kind: summarize([e for e in main if e["setup_kind"] == kind])
                         for kind in sorted({e["setup_kind"] for e in main})},
            "by_direction": {direction: summarize([e for e in subset
                                                   if e["direction"] == direction])
                             for direction in ("CALL", "PUT")},
            "blocked_positive_30m_events_not_portfolio": sum(
                e["decisions"]["momentum_price_only"]["take"]
                and not e["decisions"]["momentum_price_gamma"]["take"]
                and exit_trade(e, "fixed_30m")["return_bps"] > 0 for e in main),
        }
    (output/"report.json").write_text(json.dumps(report, default=str, indent=2, allow_nan=False))
    with (output/"events.jsonl").open("w") as handle:
        for event in events:
            handle.write(json.dumps({k: v for k, v in event.items() if k != "bars"},
                                    default=str, allow_nan=False)+"\n")
    lines = ["# Momentum-v1 offline comparison", "",
             "Gross underlying bps only. Retrospective, unvalidated, NOT option P&L.", ""]
    for symbol, results in report["symbols"].items():
        lines += [f"## {symbol}", "",
                  "| Cohort / policy | 30m trades | Mean bps | Total bps proxy |",
                  "|---|---:|---:|---:|"]
        for cohort in ("all_available", "common_gamma"):
            for policy in POLICIES:
                row = results[cohort][policy]["fixed_30m"]
                mean = "—" if row["mean_bps"] is None else f"{row['mean_bps']:+.2f}"
                lines.append(f"| {cohort} / {policy} | {row['n']} | {mean} | "
                             f"{row['sum_bps_proxy']:+.2f} |")
    lines += ["", *report["limits"], "",
              "Missing price symbols: " + (", ".join(report["missing_price_symbols"]) or "none")]
    (output/"report.md").write_text("\n".join(lines)+"\n")
    print("\n".join(lines))
    return report


if __name__ == "__main__":
    import logging

    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path,
                        default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--history-dir", type=Path,
                        default=Path("data/backtests/pipeline-history-inputs-2026-11-09"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--symbols", nargs="+", default=["QQQ", "SPY"])
    parser.add_argument("--day", action="append", default=[])
    args = parser.parse_args()
    asyncio.run(run(args.manifest, args.history_dir, args.output,
                    symbols=args.symbols, days=args.day))
