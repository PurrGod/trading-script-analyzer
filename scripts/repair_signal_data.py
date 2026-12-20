"""Recover legacy decisions from the immutable audit, never from current GEX.

Dry run by default. --apply backs up SQLite and the outcome sidecar before
updating anything. Raw audit/archives/candle caches are always read-only.
--fetch-missing permits historical Webull reads into the repair bundle only.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

from src.data.outcome_collector import _record, build_outcome
from src.db.models import SignalOutcome
from src.engine.indicators import calc_atr

ET = "America/New_York"
VERSION = 1


def utc(value, naive_zone="UTC"):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("missing timestamp")
    return (stamp.tz_localize(naive_zone) if stamp.tzinfo is None else stamp).tz_convert("UTC")


def identity(symbol, kind, stamp, naive_zone="UTC"):
    return (symbol.upper(), kind, utc(stamp, naive_zone).tz_localize(None).strftime("%Y-%m-%d %H:%M:%S.%f"))


def read_audit(path):
    grouped = defaultdict(list)
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        try:
            r = json.loads(line)
            key = identity(r["symbol"], r["type"], r["bar_ts"], ET)
            generated = utc(r["generated_at"])
            lag = (generated - utc(r["bar_ts"], ET)).total_seconds()
            grouped[key].append((generated, line_no, lag, r))
        except (ValueError, KeyError, TypeError):
            continue
    selected = {}
    for key, candidates in grouped.items():
        timely = [x for x in candidates if 0 <= x[2] <= 120]
        # Prefer the earliest actual live detection, not the last restart.
        selected[key] = min(timely or candidates, key=lambda x: (x[0], x[1]))
    return selected


def archive_frames(path):
    frames = []
    if path.exists():
        with path.open() as handle:
            for line in handle:
                try:
                    r = json.loads(line)
                    frames.append((utc(r["ts"]), r))
                except (ValueError, KeyError, TypeError):
                    continue
    frames.sort(key=lambda x: x[0])
    return [t for t, _ in frames], [r for _, r in frames]


def prior_frame(frames, detected_at, max_gap=15):
    times, rows = frames
    i = bisect_right(times, detected_at) - 1
    if i < 0 or (detected_at - times[i]).total_seconds() > max_gap:
        return None
    return rows[i]


def recover_context(selected, frame=None):
    generated, line_no, lag, audit = selected
    ctx = dict(audit.get("features") or {})
    aliases = {"adjustment": "gex_score_adjustment", "breakdown": "score_breakdown"}
    fields = ("verdict", "score", "tier", "baseline_score", "regime", "regime_dwell",
              "regime_flips_30m", "scoring_profile", "entry_extension_atr", "bars_provider",
              "score_baseline_profile", "tier_baseline_profile", "verdict_baseline",
              "score_experimental_profile", "tier_experimental_profile", "verdict_experimental",
              "gex_score_eligible", "adjustment", "breakdown")
    for key in fields:
        if key in audit:
            ctx[aliases.get(key, key)] = audit[key]
    gex = dict(ctx.get("gex") or audit.get("vendor") or {})
    snap = audit.get("gex_context") or {}
    mapping = {"as_of": "_data_as_of", "price": "gex_spot", "net_gex": "gex_net",
               "regime": "gex_regime", "shape": "gex_shape", "flip": "gex_flip",
               "ndf": "ndf", "fep": "fep", "velocity": "gex_velocity", "ladder": "ladder"}
    for source, target in mapping.items():
        if source in snap:
            gex[target] = snap[source]
    if "gex_net" not in gex and gex.get("gex_net_raw") is not None:
        gex["gex_net"] = gex["gex_net_raw"] / 1e9
    original_fields = sorted(gex)
    reconstructed = []
    if frame:
        archive_map = {"price": "gex_spot", "net_gex": "gex_net", "regime": "gex_regime",
                       "shape_regime": "gex_shape", "flip": "gex_flip", "ndf": "ndf",
                       "fep": "fep", "velocity": "gex_velocity", "ladder": "ladder",
                       "threshold_long": "threshold_long", "threshold_short": "threshold_short"}
        for source, target in archive_map.items():
            # An explicit null/empty original value means unavailable, not missing.
            if target not in gex and source in frame:
                gex[target] = frame[source]
                reconstructed.append(target)
        # A nearby archive write is NOT proof of a fresh vendor observation.
        if "ladder" in reconstructed:
            gex["_ladder_as_of"] = frame.get("ladder_as_of")
            gex["_ladder_stale"] = frame.get("ladder_stale", True)
    if snap.get("structure") is not None:
        ctx["gex_structural"] = snap["structure"]
    ctx["gex"] = gex
    ctx["detected_at"] = generated.isoformat()
    ctx["entry_price"] = audit.get("price")
    # A nonzero original adjustment proves influence; zero does not prove eligibility false.
    if "gex_score_eligible" not in ctx:
        ctx["gex_score_eligible"] = True if audit.get("adjustment") not in (None, 0) else None
    usable = 0 <= lag <= 120 and audit.get("verdict") in ("TAKE", "CAUTION", "SKIP")
    ctx["repair"] = {
        "version": VERSION, "status": "original_audit" if usable else "late_detection_excluded",
        "decision_usable": usable, "audit_line": line_no, "detection_lag_seconds": lag,
        "full_context_original": bool(audit.get("features")),
        "gex_original_fields": original_fields, "gex_reconstructed_fields": reconstructed,
        "archive_ts": frame.get("ts") if frame else None,
        "archive_gap_seconds": (generated - utc(frame["ts"])).total_seconds() if frame else None,
        "archive_source_freshness": ("recorded" if frame and "ladder_as_of" in frame else "unknown"),
        "ab_verdicts": "historical outputs, not recalibrated or recomputed",
    }
    return ctx


def causal_atr(bars, stamp):
    """Reconstruct ATR from completed 5-minute candles only; never future bars."""
    prior = bars.loc[bars.index <= stamp]
    five = prior.resample("5min").agg({"high": "max", "low": "min", "close": "last"}).dropna()
    five = five.loc[five.index + pd.Timedelta(minutes=5) <= stamp + pd.Timedelta(minutes=1)]
    if len(five) < 14:
        return None
    value = float(calc_atr(five.high.values, five.low.values, five.close.values, 14)[-1])
    return value if math.isfinite(value) and value > 0 else None


def repaired_outcome(key, ctx, bars):
    meta = ctx["repair"]
    if not meta["decision_usable"]:
        meta["outcome_status"] = "excluded_decision"
        return None
    stamp = utc(key[2]).tz_convert(ET).tz_localize(None)
    if bars is None or stamp not in bars.index:
        meta["outcome_status"] = "missing_price_bars"
        return None
    gap = abs(float(bars.loc[stamp, "close"]) - float(ctx["entry_price"]))
    meta["entry_close_difference"] = round(gap, 6)
    low, high = float(bars.loc[stamp, "low"]), float(bars.loc[stamp, "high"])
    # Live entries can use a still-forming candle. Its final close need not
    # equal the recorded entry, but the entry should lie in its traded range.
    if not low - .05 <= float(ctx["entry_price"]) <= high + .05:
        meta["outcome_status"] = "entry_price_mismatch"
        return None
    detected = utc(ctx["detected_at"]).tz_convert(ET).tz_localize(None).floor("min")
    anchor = max(stamp, detected)
    if anchor not in bars.index:
        meta["outcome_status"] = "missing_detection_minute"
        return None
    meta["outcome_window_anchor"] = str(anchor)
    meta["outcome_window_definition"] = "next 30 complete minute bars after detection minute"
    atr = ctx.get("outcome_atr")
    if not (isinstance(atr, (int, float)) and math.isfinite(atr) and atr > 0):
        atr = (ctx.get("gex_structural") or {}).get("atr")
    if not (isinstance(atr, (int, float)) and math.isfinite(atr) and atr > 0):
        atr = causal_atr(bars, stamp)
        meta["atr_source"] = "reconstructed_completed_5m" if atr else "unavailable"
    else:
        meta["atr_source"] = "original_audit"
    row = build_outcome(symbol=key[0], signal_type=key[1], bar_ts=key[2],
                        entry_price=ctx["entry_price"], bars=bars,
                        entry_index=bars.index.get_loc(anchor), atr=atr, horizon=30)
    # Check the full forward interval for missing minutes (not just bar count).
    forward = bars.loc[bars.index > anchor]
    forward = forward.loc[forward.index.normalize() == stamp.normalize()]
    if 930 <= stamp.hour * 100 + stamp.minute < 1600:
        forward = forward.between_time("09:30", "15:59")
    expected = pd.date_range(anchor + pd.Timedelta(minutes=1), periods=30, freq="min")
    continuous = len(forward) >= 30 and forward.index[:30].equals(expected)
    row.resolved = bool(row.resolved and continuous)
    meta["outcome_status"] = "resolved_30m" if row.resolved else "incomplete_or_gapped_window"
    if atr is None:
        for name in ("mfe_atr", "mae_atr", "target_hit", "stop_hit", "bars_to_target", "bars_to_stop"):
            setattr(row, name, None)
    return row


def load_bars(symbol, days, cache_dir, bundle, fetch_missing=False):
    """Identify hashed caches by their actual key, never by price similarity."""
    candidates = defaultdict(list)
    dates = pd.date_range(min(days) - pd.Timedelta(days=10), max(days) + pd.Timedelta(days=2))
    for start in dates:
        for end in dates[dates >= start]:
            for prefix in ("", "webull_v1_"):
                name = f"{prefix}{symbol}_1m_{start:%Y-%m-%d}_{end:%Y-%m-%d}"
                path = cache_dir / (hashlib.md5(name.encode()).hexdigest() + ".parquet")
                if not path.exists():
                    continue
                bars = pd.read_parquet(path)
                if bars.index.tz is not None:
                    bars.index = bars.index.tz_convert(ET).tz_localize(None)
                for day in days:
                    subset = bars.loc[bars.index.normalize() == day]
                    if not subset.empty:
                        candidates[day].append((bool(prefix), len(subset.between_time("09:30", "15:59")),
                                                path.stat().st_mtime, str(path), bars))
    chosen = {}
    provenance = {}
    for day in days:
        found = sorted(candidates[day], key=lambda x: x[:3], reverse=True)
        if found:
            _, count, _, path, bars = found[0]
        else:
            count, path, bars = 0, None, None
        if fetch_missing and count < 390 and day.weekday() < 5:
            from src.data.webull import get_webull

            fresh = get_webull().get_range(symbol, f"{day:%Y-%m-%d}", f"{day:%Y-%m-%d}", "1m")
            if not fresh.empty:
                bars = fresh
                target = bundle / f"{symbol}_{day:%Y-%m-%d}_webull.parquet"
                fresh.to_parquet(target)
                path = str(target)
        if bars is not None:
            bars = bars.sort_index()
            bars = bars.loc[~bars.index.duplicated(keep=False)]
            chosen[day] = bars
        provenance[f"{symbol}:{day:%Y-%m-%d}"] = {
            "path": path, "sha256": file_hash(Path(path)) if path else None,
            "rth_bars": len(bars.loc[bars.index.normalize() == day].between_time("09:30", "15:59"))
            if bars is not None else 0,
        }
    return chosen, provenance


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upsert(connection, table, key, fields):
    where = "symbol=? AND signal_type=? AND bar_ts=?"
    exists = connection.execute(f"SELECT id FROM {table} WHERE {where}", key).fetchone()
    if exists:
        connection.execute(f"UPDATE {table} SET " + ",".join(f"{k}=?" for k in fields) + f" WHERE {where}",
                           (*fields.values(), *key))
    else:
        all_fields = dict(zip(("symbol", "signal_type", "bar_ts"), key))
        all_fields.update(fields)
        all_fields["created_at"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" ")
        connection.execute(f"INSERT INTO {table} (" + ",".join(all_fields) + ") VALUES ("
                           + ",".join("?" for _ in all_fields) + ")", tuple(all_fields.values()))


def feature_fields(ctx):
    g = ctx.get("gex") or {}
    out = {k: ctx.get(k) for k in ("verdict", "score", "tier")}
    for name in ("gex_net", "gex_regime", "gex_shape", "gex_flip", "ndf", "net_premium", "net_premium_0dte"):
        out[name] = g.get(name)
    out["velocity"] = g.get("gex_velocity")
    out["features"] = json.dumps(ctx, allow_nan=False)
    return out


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    audit_path = args.data / "gex_signal_audit.jsonl"
    selected = read_audit(audit_path)
    if not selected:
        raise RuntimeError("No recoverable audit identities; refusing repair")
    source = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    features = {tuple(r[k] for k in ("symbol", "signal_type", "bar_ts")): dict(r)
                for r in source.execute("SELECT * FROM signal_features")}
    outcomes = {tuple(r[k] for k in ("symbol", "signal_type", "bar_ts")): dict(r)
                for r in source.execute("SELECT * FROM signal_outcomes")}
    if args.apply:
        with sqlite3.connect(args.output / "trades.before.sqlite") as backup:
            source.backup(backup)
        sidecar = args.data / "signal_outcomes.jsonl"
        if sidecar.exists():
            shutil.copy2(sidecar, args.output / "signal_outcomes.before.jsonl")
    source.close()
    bar_sets, provenance, archives = {}, {}, {}
    for symbol in sorted({key[0] for key in selected}):
        days = sorted({utc(k[2]).tz_convert(ET).tz_localize(None).normalize()
                       for k in selected if k[0] == symbol})
        bar_sets[symbol], prov = load_bars(symbol, days, args.cache, args.output, args.fetch_missing)
        provenance.update(prov)
        for day in days:
            path = args.data / f"gex_archive_{symbol}_{day:%Y-%m-%d}.jsonl"
            archives[symbol, day] = archive_frames(path)
            if path.exists():
                provenance[str(path)] = {"sha256": file_hash(path)}
    plans = []
    counts = Counter()
    for key in sorted(set(selected) | set(features) | set(outcomes)):
        old = json.loads((features.get(key) or {}).get("features") or "{}")
        if old.get("snapshot_version") == 2:
            counts["protected_new_snapshot"] += 1
            continue
        if (old.get("repair") or {}).get("version") == VERSION:
            counts["protected_repaired_snapshot"] += 1
            continue
        if key in selected:
            day = utc(key[2]).tz_convert(ET).tz_localize(None).normalize()
            ctx = recover_context(selected[key], prior_frame(archives.get((key[0], day), ([], [])), selected[key][0]))
            outcome = repaired_outcome(key, ctx, bar_sets.get(key[0], {}).get(day))
        else:
            ctx = {"repair": {"version": VERSION, "status": "unrecoverable_no_original_audit",
                              "decision_usable": False, "outcome_status": "excluded_decision"}}
            outcome = None
        meta = ctx["repair"]
        counts[meta["status"]] += 1
        counts[meta["outcome_status"]] += 1
        counts["archive_reconstructed"] += bool(meta.get("gex_reconstructed_fields"))
        if outcome is not None:
            record = _record(outcome)
        else:
            # Quarantine old labels rather than leaving misleading resolved returns.
            record = {column.name: None for column in SignalOutcome.__table__.columns}
            record.update(symbol=key[0], signal_type=key[1], bar_ts=key[2],
                          entry_price=ctx.get("entry_price") or (outcomes.get(key) or {}).get("entry_price") or 0.,
                          horizon_bars=30, resolved=False, bars_available=0)
        record["repair"] = meta
        plans.append((key, ctx, record))
    with (args.output / "repaired_records.jsonl").open("w") as handle:
        for key, ctx, record in plans:
            handle.write(json.dumps({"identity": key, "features": ctx, "outcome": record}, allow_nan=False) + "\n")
    report = {"applied": False, "counts": dict(counts), "audit_sha256": file_hash(audit_path),
              "price_and_archive_sources": provenance, "records": len(plans),
              "warning": "Original verdicts preserved; reconstructed features are NOT original live inputs. Legacy A/B verdict logic was not corrected retrospectively."}
    if args.apply:
        connection = sqlite3.connect(args.db, timeout=30)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.row_factory = sqlite3.Row
            for table, expected in (("signal_features", features), ("signal_outcomes", outcomes)):
                current = {tuple(r[k] for k in ("symbol", "signal_type", "bar_ts")): dict(r)
                           for r in connection.execute(f"SELECT * FROM {table}")}
                if current != expected:
                    raise RuntimeError("Database changed during repair planning; stop watch and retry")
            for key, ctx, record in plans:
                upsert(connection, "signal_features", key, feature_fields(ctx))
                fields = {k: v for k, v in record.items()
                          if k not in ("id", "signal_id", "created_at", "written_at", "symbol", "signal_type", "bar_ts", "repair")}
                upsert(connection, "signal_outcomes", key, fields)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        # Export one canonical UTC identity per DB label. Appending corrections
        # would leave legacy ET/UTC and fractional-second spellings as separate
        # identities in older JSONL consumers. The original sidecar is backed up.
        export = sqlite3.connect(args.db)
        export.row_factory = sqlite3.Row
        target = args.data / "signal_outcomes.jsonl"
        temporary = args.output / "signal_outcomes.repaired.jsonl"
        with temporary.open("w") as handle:
            for row in export.execute("SELECT o.*, f.features FROM signal_outcomes o LEFT JOIN signal_features f ON f.symbol=o.symbol AND f.signal_type=o.signal_type AND f.bar_ts=o.bar_ts ORDER BY o.bar_ts"):
                value = dict(row)
                value["features"] = json.loads(value["features"] or "{}")
                value["repair"] = value["features"].get("repair")
                value["written_at"] = datetime.now(timezone.utc).isoformat()
                handle.write(json.dumps(value, allow_nan=False) + "\n")
        export.close()
        # Keep the exported repair artifact and atomically publish a copy.
        staging = target.with_suffix(".repair-tmp")
        shutil.copy2(temporary, staging)
        os.replace(staging, target)
        report["applied"] = True
    (args.output / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({"applied": report["applied"], "counts": counts, "bundle": str(args.output)}, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/trades.db"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--cache", type=Path, default=Path(".cache"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fetch-missing", action="store_true")
    parser.add_argument("--apply", action="store_true")
    run(parser.parse_args())
