"""Closed-candle confirmation replay versus recorded legacy decisions.

Controlled comparison: one completed range-break close versus two, both using
next-minute OPEN entries. Legacy intrabar signals are actual recovered records,
not a fictional replay with future candle closes known at their opening time.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from pathlib import Path
import hashlib
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from scripts.backtest_recovered import finite, room_fit
from scripts.backtest_timing_exits import HORIZONS, fixed_hold, load_inputs, mean, stats
from scripts.repair_signal_data import archive_frames, file_hash, prior_frame
from src.engine.confirmed_breakout import confirmed_breakout
from src.engine.veto import MAGNET_MIN, OPPOSING_NEAR
from src.runner.watch import _confirmed_signal


def replay_day(symbol, day, bars, confirm=2):
    events, unavailable = [], Counter()
    last = {}
    for i in range(100, len(bars)):
        bar_time = bars.index[i]
        if bar_time.strftime("%Y-%m-%d") != day:
            continue
        w = bars.iloc[i-99:i+1]
        recent = w.index[-(20 + confirm):]
        if not (recent[1:] - recent[:-1] == pd.Timedelta(minutes=1)).all():
            continue
        decision = bar_time + pd.Timedelta(minutes=1)
        if confirm == 2:
            signal = _confirmed_signal(symbol, w, None, as_of=decision)
            if signal is None:
                continue
            pattern = signal.indicator_snapshot["confirmed_breakout"]
            direction = "CALL" if "CALL" in signal.signal_type.value else "PUT"
            level = pattern["level"]
        else:
            pattern = confirmed_breakout(w, confirm=confirm)
            if pattern is None:
                continue
            direction = "CALL" if pattern.direction == "up" else "PUT"
            level = pattern.level
        if i - last.get(direction, -999) < 3:
            continue
        last[direction] = i
        if decision.strftime("%Y-%m-%d") != day or not 930 <= decision.hour * 100 + decision.minute < 1600:
            continue
        if decision not in bars.index:
            unavailable["missing_next_open"] += 1
            continue
        entry = float(bars.loc[decision, "open"])
        events.append({"id": f"{symbol}|{direction}|{bar_time}|K{confirm}", "symbol": symbol,
                       "direction": direction, "confirm": confirm, "day": day,
                       "first_break": bar_time - pd.Timedelta(minutes=confirm-1),
                       "confirmation_bar": bar_time, "entry_time": decision,
                       "entry": entry, "level": level, "bars": bars})
    return events, dict(unavailable)


def event_outcome(event, horizon, *, entry=None):
    start = event["entry_time"]
    expected = pd.date_range(start, periods=horizon, freq="min")
    if expected[-1].normalize() != start.normalize() or expected[-1].hour >= 16:
        return None
    if not expected.isin(event["bars"].index).all():
        return None
    forward = event["bars"].loc[expected]
    price = event["entry"] if entry is None else entry
    direction = 1 if event["direction"] == "CALL" else -1
    return {"return_bps": direction * (float(forward.close.iloc[-1]) / price - 1) * 10000,
            "mfe_bps": direction * ((float(forward.high.max()) if direction > 0 else float(forward.low.min())) / price - 1) * 10000,
            "mae_bps": -direction * ((float(forward.low.min()) if direction > 0 else float(forward.high.max())) / price - 1) * 10000,
            "exit_time": str(expected[-1] + pd.Timedelta(minutes=1))}


def exploratory_room(event, archive):
    clock = event["entry_time"].tz_localize("America/New_York").tz_convert("UTC")
    frame = prior_frame(archive, clock)
    if frame is None or frame.get("ladder_stale") is True:
        return None, {"status": "missing_or_known_stale"}
    source = frame.get("ladder_as_of")
    if source is not None:
        try:
            source_clock = pd.Timestamp(source)
            if source_clock.tzinfo is None or not 0 <= (clock - source_clock).total_seconds() <= 120:
                return None, {"status": "invalid_future_or_stale_source_clock"}
        except (ValueError, TypeError):
            return None, {"status": "invalid_future_or_stale_source_clock"}
    ladder = [b for b in frame.get("ladder", []) if finite(b.get("strike")) and finite(b.get("total"))]
    if not ladder:
        return None, {"status": "empty_ladder"}
    direction = 1 if event["direction"] == "CALL" else -1
    end = event["entry"] + direction * OPPOSING_NEAR
    if min(b["strike"] for b in ladder) > min(end, event["entry"]) or max(b["strike"] for b in ladder) < max(end, event["entry"]):
        return None, {"status": "insufficient_strike_coverage"}
    allowed = not any(b["total"] >= MAGNET_MIN and 0 < direction * (b["strike"] - event["entry"]) <= OPPOSING_NEAR for b in ladder)
    return allowed, {"status": "observed_age_unverified" if source is None else "source_clock_recorded",
                     "archive_ts": frame["ts"], "ladder_as_of": frame.get("ladder_as_of")}


def compare_groups(groups):
    output = {}
    for name, events in groups.items():
        common = [e for e in events if event_outcome(e, 60) is not None]
        output[name] = {"signals": len(events), "per_horizon": {}, "common_60m": {}, "nonoverlap": {}}
        for h in HORIZONS:
            available = [(e, event_outcome(e, h)) for e in events]
            available = [(e, r) for e, r in available if r is not None]
            output[name]["per_horizon"][str(h)] = stats([r for _, r in available])
            output[name]["common_60m"][str(h)] = stats([event_outcome(e, h) for e in common])
            chosen, free = [], {}
            for e, result in sorted(available, key=lambda x: x[0]["entry_time"]):
                if e["symbol"] not in free or e["entry_time"] >= free[e["symbol"]]:
                    chosen.append(result)
                    free[e["symbol"]] = e["entry_time"] + pd.Timedelta(minutes=h)
            output[name]["nonoverlap"][str(h)] = stats(chosen)
        output[name]["by_day_30m"] = {day: stats([r for e in events if e["day"] == day
                                                   if (r := event_outcome(e, 30)) is not None])
                                           for day in sorted({e["day"] for e in events})}
    return output


def legacy_comparison(legacy, corrected):
    index = {(e["symbol"], e["direction"], e["confirmation_bar"]): e for e in corrected}
    output, counts, pairs = {}, Counter(), []
    by_class = defaultdict(list)
    for row in legacy:
        if "CONFIRMED" not in row["type"]:
            continue
        direction = "CALL" if "CALL" in row["type"] else "PUT"
        key = row["symbol"], direction, row["bar"]
        bars = row["bars"]
        if row["bar"] not in bars.index:
            counts["missing_original_bar"] += 1
            continue
        i = bars.index.get_loc(row["bar"])
        closed = _confirmed_signal(row["symbol"], bars.iloc[max(0, i-99):i+1], None,
                                   as_of=row["bar"] + pd.Timedelta(minutes=1))
        if closed is None or direction not in closed.signal_type.value:
            counts["pattern_failed_by_completed_close"] += 1
            by_class["failed_at_close"].append(row)
            continue
        counts["pattern_survived_completed_close"] += 1
        by_class["survived_close"].append(row)
        event = index.get(key)
        if event is None:
            counts["survived_but_not_selected_by_replay_policy"] += 1
            continue
        old_time = row["detected"].tz_convert("America/New_York").tz_localize(None)
        if old_time >= event["entry_time"]:
            counts["original_already_after_close"] += 1
            continue
        pairs.append((row, event))
    for h in HORIZONS:
        old, new = [], []
        for row, event in pairs:
            a, b = event_outcome(event, h, entry=row["entry"]), event_outcome(event, h)
            if a is not None and b is not None:
                old.append(a)
                new.append(b)
        output[str(h)] = {"legacy_entry_common_exit": stats(old), "closed_entry_common_exit": stats(new)}
    return {"classification": dict(counts), "paired_intrabar_survivors": len(pairs), "horizons": output,
            "original_outcomes_by_close_status": {name: {str(h): stats([
                outcome for r in rows if (outcome := fixed_hold(r, h)) is not None]) for h in HORIZONS}
                for name, rows in by_class.items()},
            "mean_wait_seconds": mean([(e["entry_time"] - r["detected"].tz_convert("America/New_York").tz_localize(None)).total_seconds() for r, e in pairs]),
            "mean_entry_deterioration_bps": mean([(1 if e["direction"] == "CALL" else -1) * (e["entry"] / r["entry"] - 1)*10000 for r, e in pairs])}


def controlled_pairs(one, two):
    first = {(e["symbol"], e["direction"], e["first_break"]): e for e in one}
    pairs = [(first[key], e) for e in two if (key := (e["symbol"], e["direction"], e["first_break"])) in first]
    result = {"n": len(pairs), "mean_entry_deterioration_bps": mean([
        (1 if b["direction"] == "CALL" else -1) * (b["entry"] / a["entry"] - 1)*10000 for a,b in pairs]), "horizons": {}}
    for h in HORIZONS:
        a_returns, b_returns = [], []
        for a, b in pairs:
            early, late = event_outcome(b, h, entry=a["entry"]), event_outcome(b, h)
            if early is not None and late is not None:
                a_returns.append(early)
                b_returns.append(late)
        result["horizons"][str(h)] = {"one_close_common_exit": stats(a_returns), "two_close_common_exit": stats(b_returns)}
    return result


def run(db, manifest, data, output):
    output.mkdir(parents=True, exist_ok=False)
    spec = {"excluded_dates": ["2026-11-05"], "entry": "next-minute open after completed close",
            "cooldown_bars": 3, "patterns": "same prior 20-bar range, K=1 vs K=2 completed closes",
            "horizons": HORIZONS, "scope": "raw triggers, not TAKE verdicts or full score replay",
            "room": {"positive_gamma_min": MAGNET_MIN, "distance_points": OPPOSING_NEAR,
                     "archive_match": "latest <= entry timestamp, <=15s; source age may be unknown"},
            "script_sha256": file_hash(Path(__file__)),
            "trigger_code_sha256": {p: file_hash(Path(p)) for p in
                                     ("src/runner/watch.py", "src/engine/confirmed_breakout.py")}}
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    metadata = json.loads(manifest.read_text())["price_and_archive_sources"]
    sources, days = {}, []
    for key, source in metadata.items():
        if not key.startswith("QQQ:") or key.endswith("2026-11-05"):
            continue
        day = key.split(":")[1]
        path = Path(source["path"])
        if str(path) not in sources:
            if file_hash(path) != source["sha256"]:
                raise RuntimeError(f"Changed price source: {path}")
            bars = pd.read_parquet(path).sort_index()
            if bars.index.tz is not None:
                bars.index = bars.index.tz_convert("America/New_York").tz_localize(None)
            if bars.index.has_duplicates:
                raise RuntimeError(f"Duplicate candles: {path}")
            sources[str(path)] = bars
        days.append((day, sources[str(path)]))
    events = {1: [], 2: []}
    for day, bars in days:
        archive = archive_frames(data / f"gex_archive_QQQ_{day}.jsonl")
        for confirm in events:
            found, _ = replay_day("QQQ", day, bars, confirm)
            for event in found:
                event["room"], event["room_provenance"] = exploratory_room(event, archive)
            events[confirm].extend(found)
    report = {"spec": spec, "source_manifest_sha256": file_hash(manifest), "directions": {}}
    details, legacy_details = [], []
    for direction in ("CALL", "PUT"):
        legacy = [r for r in load_inputs(db, manifest, direction=direction) if "CONFIRMED" in r["type"]]
        legacy_details.extend({k: str(v) if isinstance(v, pd.Timestamp) else v
                               for k, v in r.items() if k != "bars"} for r in legacy)
        one = [e for e in events[1] if e["direction"] == direction]
        two = [e for e in events[2] if e["direction"] == direction]
        groups = {"one_close": one, "two_close": two,
                  "two_close_room_pass": [e for e in two if e["room"] is True],
                  "two_close_room_blocked": [e for e in two if e["room"] is False],
                  "two_close_room_known": [e for e in two if e["room"] is not None]}
        legacy_horizons = {str(h): stats([result for r in legacy if (result := fixed_hold(r,h)) is not None]) for h in HORIZONS}
        report["directions"][direction] = {"recorded_legacy": legacy_horizons,
            "replay": compare_groups(groups), "legacy_same_pattern": legacy_comparison(legacy, two),
            "one_vs_two_same_pattern": controlled_pairs(one, two),
            "room_missing": sum(e["room"] is None for e in two)}
        for e in one + two:
            details.append({**{k: str(v) if isinstance(v,pd.Timestamp) else v for k,v in e.items() if k != "bars"},
                            "outcomes": {str(h):event_outcome(e,h) for h in HORIZONS}})
    report["legacy_inputs_sha256"] = hashlib.sha256(json.dumps(legacy_details, sort_keys=True).encode()).hexdigest()
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    (output / "report.md").write_text(markdown(report))
    with (output / "events.jsonl").open("w") as handle:
        for event in details:
            handle.write(json.dumps(event, allow_nan=False) + "\n")
    with (output / "legacy_inputs.jsonl").open("w") as handle:
        for row in legacy_details:
            handle.write(json.dumps(row, allow_nan=False) + "\n")
    print(markdown(report))
    print(f"Artifacts: {output}")
    return report


def markdown(report):
    def f(v): return "—" if v is None else f"{v:+.2f}"
    lines = ["# Completed-candle confirmation replay", "", "QQQ, November 5 excluded, calls and puts separately. Gross underlying bps. Raw detector triggers, NOT scored TAKE trades.", "",
             "Controlled models share the 20-bar range, 3-bar cooldown and next-minute open fill. K=1 enters after one completed break close; K=2 after two. Legacy intrabar results are actual recovered records and are not a like-for-like full-population control.", ""]
    for direction, result in report["directions"].items():
        lines += [f"## {direction}", "", "| Variant | 5m n / bps | 10m n / bps | 15m n / bps | 30m n / bps | 60m n / bps |", "|---|---:|---:|---:|---:|---:|"]
        collections = {"recorded_legacy": result["recorded_legacy"]}
        collections.update({k:v["per_horizon"] for k,v in result["replay"].items()})
        for name, horizons in collections.items():
            lines.append(f"| {name} | " + " | ".join(f"{horizons[str(h)]['n']} / {f(horizons[str(h)]['mean_bps'])}" for h in HORIZONS) + " |")
        lines += ["", "### Replay: identical complete-60m cohort across horizons", "", "| Variant | n | 5m | 10m | 15m | 30m | 60m |", "|---|---:|---:|---:|---:|---:|---:|"]
        for name,v in result["replay"].items():
            z=v["common_60m"]
            lines.append(f"| {name} | {z['60']['n']} | " + " | ".join(f(z[str(h)]["mean_bps"]) for h in HORIZONS) + " |")
        pairs = result["legacy_same_pattern"]
        lines += ["", f"Original-pattern classification: `{json.dumps(pairs['classification'], sort_keys=True)}`.",
                  f"Original intrabar survivors paired to corrected next-open entries: {pairs['paired_intrabar_survivors']}; mean extra wait {f(pairs['mean_wait_seconds'])} seconds; mean adverse entry change {f(pairs['mean_entry_deterioration_bps'])} bps.", "",
                  "| Common exit horizon | Paired n | Original entry | Corrected entry |", "|---|---:|---:|---:|"]
        for h,z in pairs["horizons"].items():
            lines.append(f"| {h}m | {z['closed_entry_common_exit']['n']} | {f(z['legacy_entry_common_exit']['mean_bps'])} | {f(z['closed_entry_common_exit']['mean_bps'])} |")
        lines += ["", "Original entries grouped by whether the pattern survived its completed close:", "",
                  "| Group | Original 30m n | Original 30m bps |", "|---|---:|---:|"]
        for name, values in pairs["original_outcomes_by_close_status"].items():
            z = values["30"]
            lines.append(f"| {name} | {z['n']} | {f(z['mean_bps'])} |")
        controlled = result["one_vs_two_same_pattern"]
        lines += ["", f"Controlled one/two-close surviving-pattern pairs: {controlled['n']}; mean adverse entry change from waiting: {f(controlled['mean_entry_deterioration_bps'])} bps.", "",
                  f"Room filter unavailable for {result['room_missing']} two-close replay events. Room comparisons use only known archived ladders; unknown vendor source age remains exploratory."]
    lines += ["", "## Limits", "", "- Closed-candle raw events can differ in number and timing from recorded legacy cards; population means alone cannot prove the fix improved returns.",
              "- Same-pattern pairs condition on surviving confirmation and exclude failed early attempts; use unpaired controlled event sets as well.",
              "- Next-open fills assume zero polling/transport delay. Actual live entries occur later and may differ. No option execution, IV, theta, fees or spread modeled.",
              "- No final candle close is supplied to a decision before that candle ends. Outcome highs/lows start at the modeled entry bar, after the decision.",
              "- Room snapshots are as-of observations, not certified fresh ladders. Never mix their exploratory results with original live-scored decisions.",
              "- Results are retrospective, overlapping and unvalidated out of sample. JSON includes nonoverlap horizon results and per-day 30m summaries. No score weights were changed."]
    return "\n".join(lines)+"\n"


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/trades.db"))
    parser.add_argument("--manifest", type=Path, default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path, required=True)
    args=parser.parse_args()
    run(args.db,args.manifest,args.data,args.output)
