"""Read-only, fixed-outcome ablations of recovered live signal snapshots.

This is signal-selection research, not option P&L or a portfolio simulation.
No weights/thresholds are fitted. Unknown inputs are excluded, not passed.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from src.engine.scoring import DEFAULT_WEIGHTS, EXTENSION_STRONG_ATR
from src.engine.veto import MAGNET_MIN, OPPOSING_NEAR

PRICE_KEYS = tuple(DEFAULT_WEIGHTS)
SPLIT = "2026-11-02"


def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def timestamp(v):
    try:
        t = pd.Timestamp(v)
        if pd.isna(t) or t.tzinfo is None:
            return None
        return t.tz_convert("UTC")
    except (TypeError, ValueError):
        return None


def original(ctx, *names):
    reconstructed = ctx.get("repair", {}).get("gex_reconstructed_fields", [])
    return not any(name in reconstructed for name in names)


def fresh(ctx, flow=False):
    g = ctx.get("gex") or {}
    flag, field, max_age = ("_flow_stale", "_flow_as_of", 30) if flow else ("_stale", "_data_as_of", 120)
    t, detected = timestamp(g.get(field)), timestamp(ctx.get("detected_at"))
    return (g.get(flag) is False and t is not None and detected is not None
            and 0 <= (detected - t).total_seconds() <= max_age and original(ctx, field))


def gamma_fit(row):
    ctx = row["ctx"]
    g = ctx.get("gex") or {}
    if not fresh(ctx) or not original(ctx, "gex_regime"):
        return None
    regime = g.get("gex_regime")
    if regime not in ("positive", "negative"):
        return None
    return regime == ("positive" if "FADE" in row["type"] else "negative")


def flow_fit(row):
    ctx = row["ctx"]
    ndf = (ctx.get("gex") or {}).get("ndf")
    if not fresh(ctx, flow=True) or not original(ctx, "ndf") or not finite(ndf):
        return None
    # This tests the cumulative session sign, NOT recent NDF change or CVD.
    return ndf > 0 if "CALL" in row["type"] else ndf < 0


def room_fit(row):
    ctx, kind = row["ctx"], row["type"]
    g = ctx.get("gex") or {}
    ladder, spot = g.get("ladder"), g.get("gex_spot")
    if not fresh(ctx) or not original(ctx, "ladder", "gex_spot") or not finite(spot) or not ladder:
        return None
    if "BREAKOUT" not in kind:
        return None  # obstacle gate is specified for continuation, not fades
    # Positive gamma is an opposing shelf both above a CALL and below a PUT.
    # A negative pit is not incorrectly treated as support for a PUT.
    direction = 1 if "CALL" in kind else -1
    return not any(
        finite(b.get("strike")) and finite(b.get("total"))
        and b["total"] >= MAGNET_MIN
        and 0 < direction * (b["strike"] - spot) <= OPPOSING_NEAR
        for b in ladder
    )


def not_extended(row):
    if "FADE" in row["type"]:
        return True
    value = row["ctx"].get("entry_extension_atr")
    return value < EXTENSION_STRONG_ATR if finite(value) else None


def price_aligned(row):
    if "BREAKOUT" not in row["type"]:
        return None
    regime = row["ctx"].get("regime")
    if regime not in ("trending_up", "trending_down", "choppy", "transitioning"):
        return None
    return regime == ("trending_up" if "CALL" in row["type"] else "trending_down")


def both_profiles(row):
    c = row["ctx"]
    return c.get("verdict_baseline") in ("TAKE", "CAUTION", "SKIP") and c.get("verdict_experimental") in ("TAKE", "CAUTION", "SKIP")


@dataclass
class Variant:
    name: str
    rule: str
    parent: object
    gate: object
    exploratory: bool = False


def variants():
    all_rows = lambda r: True
    price = lambda r: r["price_score"] >= 50
    # Declare every dependency explicitly: a failing earlier gate must not
    # hide a missing later field and change the comparison cohort.
    def require(*gates):
        def evaluate(r):
            values = [gate(r) for gate in gates]
            return None if any(v is None for v in values) else all(values)
        return evaluate
    return [
        Variant("all_signals", "All resolved, timely recovered signals", all_rows, all_rows),
        Variant("price_score_Bplus", "Sum of original 8 price factors >=50", all_rows, price),
        Variant("original_adjusted_Bplus", "Original live GEX-adjusted total score >=50", all_rows,
                lambda r: r["ctx"].get("score") >= 50 if finite(r["ctx"].get("score")) else None),
        Variant("price_plus_gamma", "Price B+ AND aggregate negative gamma for breakouts / positive for fades", price, gamma_fit),
        Variant("price_plus_room", "Price B+ breakout with no >=1bn positive shelf within 3 points in trade direction", price, room_fit, True),
        Variant("price_plus_ndf", "Price B+ AND fresh original session NDF sign agrees", price, flow_fit),
        Variant("price_plus_extension", "Price B+ AND breakout extension <1.5 ATR (fades exempt)", price, not_extended),
        Variant("price_gamma_room", "Price B+ AND gamma fit AND room", price, require(gamma_fit, room_fit), True),
        Variant("price_gamma_room_ndf", "Price B+ AND gamma fit AND room AND NDF agrees", price, require(gamma_fit, room_fit, flow_fit), True),
        Variant("price_gamma_extension", "Price B+ AND gamma fit AND not extended", price, require(gamma_fit, not_extended)),
        Variant("breakout_price_alignment", "Breakout with original directional price regime aligned", all_rows, price_aligned),
        Variant("aligned_breakout_plus_gamma", "Price-regime aligned breakout AND negative gamma", lambda r: price_aligned(r) is True, gamma_fit),
        Variant("recorded_baseline_TAKE", "Recorded baseline TAKE, restricted to rows with BOTH historical verdicts", both_profiles,
                lambda r: r["ctx"].get("verdict_baseline") == "TAKE"),
        Variant("recorded_experimental_TAKE", "Recorded experimental TAKE, SAME historical-verdict cohort", both_profiles,
                lambda r: r["ctx"].get("verdict_experimental") == "TAKE"),
    ]


def load_rows(db):
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    records = connection.execute("""
        SELECT f.symbol,f.signal_type,f.bar_ts,f.features,o.return_bps,o.bars_available,
               o.horizon_bars,o.mfe_atr,o.mae_atr,o.exit_price,o.entry_price
        FROM signal_features f JOIN signal_outcomes o
        ON o.symbol=f.symbol AND o.signal_type=f.signal_type AND o.bar_ts=f.bar_ts
        WHERE o.resolved=1
    """).fetchall()
    connection.close()
    rows, excluded = [], Counter()
    for rec in records:
        ctx = json.loads(rec["features"])
        meta = ctx.get("repair") or {}
        if not meta.get("decision_usable") or meta.get("outcome_status") != "resolved_30m":
            excluded["not_verified_recovered"] += 1
            continue
        if rec["bars_available"] != 30 or rec["horizon_bars"] != 30 or not finite(rec["return_bps"]):
            excluded["invalid_horizon"] += 1
            continue
        factors = ctx.get("score_breakdown") or {}
        if not all(finite(factors.get(k)) for k in PRICE_KEYS):
            excluded["missing_original_price_factors"] += 1
            continue
        # All recovered profiles are baseline; do not mix an experimental
        # component weighting into the price-only reconstruction.
        if ctx.get("scoring_profile", "baseline") != "baseline":
            excluded["nonbaseline_factor_weights"] += 1
            continue
        detected = timestamp(ctx.get("detected_at"))
        if detected is None:
            excluded["missing_detection_clock"] += 1
            continue
        day = detected.tz_convert("America/New_York").strftime("%Y-%m-%d")
        rows.append({"id": f"{rec['symbol']}|{rec['signal_type']}|{rec['bar_ts']}",
                     "symbol": rec["symbol"], "type": rec["signal_type"], "ctx": ctx,
                     "day": day, "detected": detected,
                     "end": pd.Timestamp(meta["outcome_window_anchor"]).tz_localize("America/New_York").tz_convert("UTC") + pd.Timedelta(minutes=31),
                     "return_bps": rec["return_bps"], "mfe_atr": rec["mfe_atr"], "mae_atr": rec["mae_atr"],
                     "price_score": max(0, min(100, sum(factors[k] for k in PRICE_KEYS)))})
    return sorted(rows, key=lambda r: (r["detected"], r["ctx"]["repair"]["audit_line"])), dict(excluded)


def nonoverlapping(rows):
    selected, free_at = [], {}
    for r in sorted(rows, key=lambda r: (r["detected"], r["ctx"]["repair"]["audit_line"])):
        if r["symbol"] not in free_at or r["detected"] >= free_at[r["symbol"]]:
            selected.append(r)
            free_at[r["symbol"]] = r["end"]
    return selected


def summarize(rows):
    values = np.asarray([r["return_bps"] for r in rows], dtype=float)
    days = defaultdict(list)
    for r in rows:
        days[r["day"]].append(r["return_bps"])
    positive = values[values > 0]
    negative = values[values < 0]
    mfe = [r["mfe_atr"] for r in rows if finite(r.get("mfe_atr"))]
    mae = [r["mae_atr"] for r in rows if finite(r.get("mae_atr"))]
    return {"n": len(rows), "days": len(days),
            "mean_bps": float(values.mean()) if len(values) else None,
            "median_bps": float(np.median(values)) if len(values) else None,
            "win_pct": float((values > 0).mean() * 100) if len(values) else None,
            "profit_factor_proxy": float(positive.sum() / -negative.sum()) if len(negative) else None,
            "mean_mfe_atr": float(np.mean(mfe)) if mfe else None,
            "mean_mae_atr": float(np.mean(mae)) if mae else None,
            "equal_session_mean_bps": float(np.mean([np.mean(v) for v in days.values()])) if days else None,
            "positive_sessions": int(sum(np.mean(v) > 0 for v in days.values()))}


def cluster_interval(rows, sessions, *, seed=20261109, draws=4000):
    """Bootstrap whole sessions, not correlated overlapping signal rows."""
    if not rows or len({r["day"] for r in rows}) < 2:
        return None
    totals, counts = [], []
    for day in sessions:
        values = [r["return_bps"] for r in rows if r["day"] == day]
        totals.append(sum(values))
        counts.append(len(values))
    choices = np.random.default_rng(seed).integers(0, len(sessions), size=(draws, len(sessions)))
    den = np.array(counts)[choices].sum(axis=1)
    num = np.array(totals)[choices].sum(axis=1)
    means = num[den > 0] / den[den > 0]
    return [float(x) for x in np.quantile(means, [.025, .975])]


def evaluate(rows, variant, sessions):
    parent = [r for r in rows if variant.parent(r)]
    kept, rejected, missing = [], [], []
    for row in parent:
        value = variant.gate(row)
        (missing if value is None else kept if value else rejected).append(row)
    common = kept + rejected
    result = {"name": variant.name, "rule": variant.rule, "exploratory": variant.exploratory,
              "parent_n": len(parent), "missing_n": len(missing), "eligible_n": len(common),
              "selected": summarize(kept), "common_parent": summarize(common),
              "rejected": summarize(rejected), "nonoverlap": summarize(nonoverlapping(kept)),
              "cluster_95pct_mean_bps": cluster_interval(kept, sessions),
              "periods": {"before_Nov2": summarize([r for r in kept if r["day"] < SPLIT]),
                          "Nov2_onward": summarize([r for r in kept if r["day"] >= SPLIT])},
              "by_day": {day: summarize([r for r in kept if r["day"] == day]) for day in sessions}}
    result["lift_vs_common_parent_bps"] = (result["selected"]["mean_bps"] - result["common_parent"]["mean_bps"]
                                            if kept else None)
    result["by_type"] = {t: summarize([r for r in kept if r["type"] == t]) for t in sorted({r["type"] for r in rows})}
    sensitivity = {day: summarize([r for r in kept if r["day"] != day])["mean_bps"]
                   for day in sessions}
    result["leave_one_session_out_mean_bps"] = sensitivity
    return result, {r["id"]: status for group, status in ((kept, "selected"), (rejected, "rejected"), (missing, "unavailable")) for r in group}


def paired_profiles(rows):
    common = [r for r in rows if both_profiles(r)]
    a = [r for r in common if r["ctx"]["verdict_baseline"] == "TAKE"]
    b = [r for r in common if r["ctx"]["verdict_experimental"] == "TAKE"]
    groups = {"both_take": [], "baseline_only": [], "experimental_only": [], "neither_take": []}
    for r in common:
        x, y = r in a, r in b
        groups["both_take" if x and y else "baseline_only" if x else "experimental_only" if y else "neither_take"].append(r)
    return {name: summarize(group) for name, group in groups.items()}


def markdown(report):
    def number(v, digits=2):
        return f"{v:+.{digits}f}" if v is not None else "—"
    lines = ["# Recovered-signal variant comparison", "",
             f"Filters: direction={report['filters']['direction'] or 'ALL'}; excluded dates={', '.join(report['filters']['exclude_dates']) or 'none'}.", "",
             f"{report['population']['n']} regular-hours resolved signals across {report['population']['days']} sessions. Gross underlying bps; NOT option P&L.", "",
             f"All recovered resolved signals: {report['all_session_population']['n']}; {report['extended_hours_population']['n']} extended-hours signals are retained in the CSV/JSON diagnostics but excluded from the primary 0DTE comparison.", "",
             "## Fixed rules and coverage", "",
             "No thresholds fitted. Price B+ = 8 recorded price factors summed, >=50. Gamma = aggregate sign matched to setup. NDF = fresh original cumulative-session sign, not CVD or recent flow. Room = no positive >=1bn shelf within 3 QQQ points in entry direction.", "",
             "Missing inputs are excluded. Lift compares selected signals with their parent on the SAME available-data cohort, not with a different date range. Level variants (*) are exploratory: original ladder snapshots lack separate source clocks.", "",
             "| Variant | Available / parent | Taken | Mean bps | Win % | Lift bps | Session-cluster 95% CI | Nonoverlap n / mean |",
             "|---|---:|---:|---:|---:|---:|---|---|"]
    for r in report["variants"]:
        s, n = r["selected"], r["nonoverlap"]
        ci = r["cluster_95pct_mean_bps"]
        interval = f"[{number(ci[0])}, {number(ci[1])}]" if ci else "—"
        lines.append(f"| {r['name']}{'*' if r['exploratory'] else ''} | {r['eligible_n']}/{r['parent_n']} | {s['n']} | {number(s['mean_bps'])} | {number(s['win_pct'],1)} | {number(r['lift_vs_common_parent_bps'])} | {interval} | {n['n']} / {number(n['mean_bps'])} |")
    lines += ["", "## Chronological sensitivity (NOT untouched out-of-sample)", "",
              "| Variant | Before Nov 2 n / mean bps | Nov 2 onward n / mean bps |", "|---|---:|---:|"]
    for r in report["variants"]:
        a, b = r["periods"]["before_Nov2"], r["periods"]["Nov2_onward"]
        lines.append(f"| {r['name']} | {a['n']} / {number(a['mean_bps'])} | {b['n']} / {number(b['mean_bps'])} |")
    lines += ["", "## Baseline / experimental disagreement", "", "Both original verdicts must exist on the same signal. These preserve historical verdict-calculation limitations; they are not a replay of today's fixed code.", "",
              "| Group | n | Mean bps | Win % |", "|---|---:|---:|---:|"]
    for name, s in report["profile_disagreement"].items():
        lines.append(f"| {name} | {s['n']} | {number(s['mean_bps'])} | {number(s['win_pct'],1)} |")
    lines += ["", "## Leave-one-session-out sensitivity", "",
              "Descriptive stress test only: the range of mean returns when omitting each session in turn.", "",
              "| Variant | Worst omitted-session mean bps | Best omitted-session mean bps |",
              "|---|---:|---:|"]
    for r in report["variants"]:
        values = [x for x in r["leave_one_session_out_mean_bps"].values() if x is not None]
        lines.append(f"| {r['name']} | {number(min(values)) if values else '—'} | {number(max(values)) if values else '—'} |")
    lines += ["", "## Limits", "",
              "- All observations are already seen. No result here is certified out of sample.",
              "- Overlapping signals are correlated. Confidence intervals resample sessions; nonoverlap admits one selected position per symbol until its fixed outcome window ends. Neither is an executable portfolio simulation.",
              "- Entry is the original recorded price. Outcome is 30 full minute bars after detection minute, not a stop/target strategy. Spreads, theta, IV and fills are not modeled.",
              "- Full momentum/VWAP/volume-health contexts were not recovered. Price-only SCORE can be reconstructed; the complete old price-only signaller cannot.",
              "- Original frozen ladders are kept separate from archive-reconstructed fields; unavailable/future/stale flow inputs cannot pass the gates.",
              "- Several variants are compared; selecting the apparent winner introduces selection bias. No live rules were changed."]
    return "\n".join(lines) + "\n"


def filter_rows(rows, *, direction=None, exclude_dates=()):
    return [r for r in rows if (direction is None or direction in r["type"])
            and r["day"] not in exclude_dates]


def run(db, output, *, direction=None, exclude_dates=()):
    output.mkdir(parents=True, exist_ok=False)
    specs = variants()
    # Freeze the comparison specification before computing outcome statistics.
    (output / "variant_spec.json").write_text(json.dumps({
        "direction": direction, "exclude_dates": list(exclude_dates),
        "split": SPLIT, "score_threshold": 50, "opposing_near_points": OPPOSING_NEAR,
        "wall_min": MAGNET_MIN, "extension_atr": EXTENSION_STRONG_ATR,
        "variants": [{"name": v.name, "rule": v.rule, "exploratory": v.exploratory} for v in specs],
    }, indent=2))
    all_rows, excluded = load_rows(db)
    all_rows = filter_rows(all_rows, direction=direction, exclude_dates=exclude_dates)
    if not all_rows:
        raise RuntimeError("No verified recovered data")
    if {r["symbol"] for r in all_rows} != {"QQQ"}:
        raise RuntimeError("Point-based room rule requires a single-symbol cohort")
    def rth(row):
        t = row["detected"].tz_convert("America/New_York")
        return t.weekday() < 5 and 930 <= t.hour * 100 + t.minute < 1600
    rows = [r for r in all_rows if rth(r)]
    extended = [r for r in all_rows if not rth(r)]
    sessions = sorted({r["day"] for r in rows})
    evaluations = [evaluate(rows, v, sessions) for v in specs]
    report = {"filters": {"direction": direction, "exclude_dates": list(exclude_dates)},
              "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "population": summarize(rows), "all_session_population": summarize(all_rows),
              "extended_hours_population": summarize(extended),
              "extended_hours_variants": [evaluate(extended, v, sorted({r['day'] for r in extended}))[0] for v in specs],
              "sessions": sessions, "excluded": excluded,
              "variants": [r for r, _ in evaluations], "profile_disagreement": paired_profiles(rows),
              "input_sha256": hashlib.sha256(json.dumps([
                  {k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in row.items()}
                  for row in all_rows], sort_keys=True).encode()).hexdigest()}
    (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    (output / "report.md").write_text(markdown(report))
    decisions = []
    for row in all_rows:
        entry = {"id": row["id"], "day": row["day"], "signal_type": row["type"],
                 "price_score": row["price_score"], "original_score": row["ctx"].get("score"),
                 "return_bps": row["return_bps"], "primary_regular_hours": rth(row)}
        entry.update({v.name: evaluation[1].get(row["id"], "outside_parent" if rth(row) else "outside_regular_hours")
                      for v, evaluation in zip(specs, evaluations)})
        decisions.append(entry)
    pd.DataFrame(decisions).to_csv(output / "signal_decisions.csv", index=False)
    print(markdown(report))
    print(f"Full per-day/per-type results and per-signal decisions: {output}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/trades.db"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--direction", choices=("CALL", "PUT"))
    parser.add_argument("--exclude-date", action="append", default=[])
    args = parser.parse_args()
    run(args.db, args.output, direction=args.direction, exclude_dates=args.exclude_date)
