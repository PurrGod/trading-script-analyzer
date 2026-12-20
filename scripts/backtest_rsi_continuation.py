"""Fixed RSI caps vs trend-conditioned extreme RSI; offline, no live changes."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from scripts.backtest_closed_confirmation import compare_groups, exploratory_room
from scripts.repair_signal_data import archive_frames, file_hash
from src.engine.signal_detector import SignalDetector
from src.engine.timeframe import add_htf_columns


def rsi_allowed(rsi, direction, trend, relaxed=False):
    if not np.isfinite(rsi):
        return False
    if direction == "CALL":
        return 52 <= rsi <= 72 or (relaxed and rsi > 72 and trend == "up")
    return 28 <= rsi <= 48 or (relaxed and rsi < 28 and trend == "down")


def replay(day, bars, archive):
    detector = SignalDetector()
    htf = add_htf_columns(bars)
    groups = {(d, rule): [] for d in ("CALL", "PUT") for rule in ("fixed", "trend_relaxed")}
    last = {}
    for i in range(100, len(bars)):
        t = bars.index[i]
        if t.strftime("%Y-%m-%d") != day:
            continue
        w = bars.iloc[i-99:i+1]
        if not (w.index[1:] - w.index[:-1] == pd.Timedelta(minutes=1)).all():
            continue
        ind = detector._compute_indicators(
            w.open.values, w.high.values, w.low.values, w.close.values, w.volume.values, w)
        if not ind["squeeze_release"][-1] or not ind["high_vol"][-1]:
            continue
        price, rsi = float(w.close.iloc[-1]), float(ind["rsi"][-1])
        entry_time = t + pd.Timedelta(minutes=1)
        trend = "flat"
        if entry_time in htf.index and bool(htf.loc[entry_time, "htf_5m_ready"]):
            trend = htf.loc[entry_time, "htf_5m_trend"]
        for direction in ("CALL", "PUT"):
            call = direction == "CALL"
            price_ok = (ind["green"][-1] and price > ind["ema_9"][-1]
                        and price > ind["bb_mid"][-1]) if call else (
                            ind["red"][-1] and price < ind["ema_9"][-1]
                            and price < ind["bb_mid"][-1])
            if not price_ok:
                continue
            for rule in ("fixed", "trend_relaxed"):
                key = direction, rule
                if not rsi_allowed(rsi, direction, trend, relaxed=rule == "trend_relaxed"):
                    continue
                if i - last.get(key, -999) < 3:
                    continue
                last[key] = i
                if (not 930 <= entry_time.hour*100+entry_time.minute < 1600
                        or entry_time not in bars.index):
                    continue
                event = {"id": f"QQQ|{direction}|{t}", "symbol": "QQQ", "direction": direction,
                         "day": day, "entry_time": entry_time,
                         "entry": float(bars.loc[entry_time, "open"]), "bars": bars,
                         "rsi": rsi, "trend_5m": trend, "rule": rule}
                event["room"], event["room_provenance"] = exploratory_room(event, archive)
                groups[key].append(event)
    return groups


def run(manifest, output):
    output.mkdir(parents=True, exist_ok=False)
    spec = {"excluded_dates": ["2026-11-05"], "symbol": "QQQ",
            "fixed": "CALL RSI14 52..72; PUT RSI14 28..48",
            "trend_relaxed": "also allow CALL>72 with closed 5m up trend, PUT<28 with closed 5m down trend",
            "unchanged": "100-bar indicator window, squeeze/volume/candle/EMA/BB, cooldown3, next-open fill, gamma-room gate, fixed horizons5/10/15/30/60",
            "script_sha256": file_hash(Path(__file__))}
    (output / "study_spec.json").write_text(json.dumps(spec, indent=2))
    sources = json.loads(manifest.read_text())["price_and_archive_sources"]
    cache, events = {}, {(d, r): [] for d in ("CALL", "PUT") for r in ("fixed", "trend_relaxed")}
    for name, source in sources.items():
        if not name.startswith("QQQ:") or name.endswith("2026-11-05"):
            continue
        day, path = name.split(":")[1], Path(source["path"])
        if str(path) not in cache:
            if file_hash(path) != source["sha256"]:
                raise RuntimeError(f"Changed price file: {path}")
            cache[str(path)] = pd.read_parquet(path).sort_index()
        archive = archive_frames(Path(f"data/gex_archive_QQQ_{day}.jsonl"))
        for key, values in replay(day, cache[str(path)], archive).items():
            events[key].extend(values)
    report = {"spec": spec, "source_manifest_sha256": file_hash(manifest), "directions": {}}
    exported = []
    for direction in ("CALL", "PUT"):
        baseline, relaxed = events[direction, "fixed"], events[direction, "trend_relaxed"]
        old_ids, new_ids = {e["id"] for e in baseline}, {e["id"] for e in relaxed}
        added = [e for e in relaxed if e["id"] not in old_ids]
        lost = [e for e in baseline if e["id"] not in new_ids]
        groups = {"fixed": baseline, "trend_relaxed": relaxed, "added_only": added,
                  "lost_to_cooldown": lost,
                  "fixed_room": [e for e in baseline if e["room"] is True],
                  "relaxed_room": [e for e in relaxed if e["room"] is True],
                  "added_room": [e for e in added if e["room"] is True]}
        report["directions"][direction] = compare_groups(groups)
        report.setdefault("added_room_coverage", {})[direction] = dict(
            Counter("unknown" if e["room"] is None else "clear" if e["room"] else "blocked"
                    for e in added))
        for key in ("fixed", "trend_relaxed"):
            exported.extend({k: str(v) if isinstance(v, pd.Timestamp) else v
                             for k, v in e.items() if k != "bars"} for e in events[direction, key])
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    with (output / "events.jsonl").open("w") as handle:
        for e in exported:
            handle.write(json.dumps(e) + "\n")
    lines = ["# RSI continuation test", "", "QQQ, November 5 excluded. Closed-bar triggers, next-open fills. Underlying bps, not option P&L.",
             "Fixed rules versus extremes allowed only with the completed 5m trend. All other conditions unchanged. Room-source ages remain exploratory.", ""]
    for direction, result in report["directions"].items():
        lines += [f"## {direction}", "", "| Variant | Signals | 5m n / bps | 10m n / bps | 15m n / bps | 30m n / bps | 60m n / bps |", "|---|---:|---:|---:|---:|---:|---:|"]
        for name, group in result.items():
            values = []
            for h in ("5", "10", "15", "30", "60"):
                x = group["per_horizon"][h]
                value = f"{x['mean_bps']:+.2f}" if x['n'] else "—"
                values.append(f"{x['n']} / {value}")
            lines.append(f"| {name} | {group['signals']} | " + " | ".join(values) + " |")
    lines += ["", "Small retrospective sample, not out-of-sample validation. New extremes can suppress a later signal through the SAME three-bar cooldown; losses are exported explicitly. No live thresholds changed."]
    (output / "report.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path("data/repairs/2026-11-09-applied/report.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.manifest, args.output)
