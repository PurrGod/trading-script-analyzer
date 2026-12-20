"""Read-only Webull/yfinance shadow validation; never changes provider settings.

One check: make check-bars SYMBOL=QQQ
Full session: make check-bars SYMBOL=QQQ ARGS="--duration 780 --poll 60"
Tick schema: make check-bars SYMBOL=QQQ ARGS="--ticks"
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

# Supports direct `python scripts/check_webull.py` from a fresh environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd
import yfinance as yf

from src.data.history import _standardize_df
from src.data.webull import get_webull


def compare_bars(wb, yahoo, *, now=None, date=None, tolerance=0.01):
    """Compare settled bars in the SAME timezone, on one ET trading date.

    Index contract for both inputs is ET-naive (normalizers enforce this).
    Never assume an after-close discrepancy is caused by a forming bar.
    """
    now = pd.Timestamp.now(tz="America/New_York") if now is None else pd.Timestamp(now)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.tz_convert("America/New_York").tz_localize(None)
    day = pd.Timestamp(date).normalize() if date else now.normalize()
    cutoff = now.floor("min") - pd.Timedelta(minutes=2)

    def select(frame):
        if frame.index.tz is not None:
            raise ValueError("Expected ET-naive normalized bars")
        return frame.loc[(frame.index.normalize() == day)
                         & (frame.index < cutoff)
                         & (frame.index.time >= pd.Timestamp("04:00").time())
                         & (frame.index.time < pd.Timestamp("20:00").time())]

    wb, yahoo = select(wb), select(yahoo)
    common = wb.index.intersection(yahoo.index)
    errors = (wb.loc[common, "close"] - yahoo.loc[common, "close"]).abs()
    pct = float((errors <= tolerance + 1e-9).mean() * 100) if len(common) else None
    missing_wb = yahoo.index.difference(wb.index)
    missing_yf = wb.index.difference(yahoo.index)
    summary = {
        "checked_at_et": str(now), "date": str(day.date()),
        "common_minutes": len(common), "webull_minutes": len(wb),
        "yfinance_minutes": len(yahoo), "close_within_1c_pct": pct,
        "missing_webull": [str(t) for t in missing_wb],
        "missing_yfinance": [str(t) for t in missing_yf],
        "max_close_difference": float(errors.max()) if len(common) else None,
        "webull_first_et": str(wb.index.min()) if len(wb) else None,
        "yfinance_first_et": str(yahoo.index.min()) if len(yahoo) else None,
        "price_gate_pass": pct is not None and pct >= 99,
        "coverage_gate_pass": bool(len(common)) and not len(missing_wb) and not len(missing_yf),
        "full_session_approved": False,
    }
    summary["sessions"] = {}
    for name, begin, end in (("PRE", "04:00", "09:30"), ("RTH", "09:30", "16:00"),
                             ("ATH", "16:00", "20:00")):
        stamps = common[(common.strftime("%H:%M") >= begin)
                        & (common.strftime("%H:%M") < end)]
        differences = errors.loc[stamps]
        summary["sessions"][name] = {
            "common_minutes": len(stamps),
            "close_within_1c_pct": (float((differences <= tolerance + 1e-9).mean() * 100)
                                    if len(stamps) else None),
            "max_close_difference": float(differences.max()) if len(stamps) else None,
            "volume_abs_difference": (float((wb.loc[stamps, "volume"]
                                             - yahoo.loc[stamps, "volume"]).abs().sum())
                                      if len(stamps) else None),
        }
    rows = []
    for stamp in wb.index.union(yahoo.index):
        row = {"minute_et": str(stamp)}
        for name, frame in (("webull", wb), ("yfinance", yahoo)):
            row[name] = ({k: float(v) for k, v in frame.loc[stamp].items()}
                         if stamp in frame.index else None)
        if stamp in common:
            row["close_diff"] = float(wb.at[stamp, "close"] - yahoo.at[stamp, "close"])
            row["volume_diff"] = float(wb.at[stamp, "volume"] - yahoo.at[stamp, "volume"])
        rows.append(row)
    return summary, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--date", help="ET date YYYY-MM-DD (default latest available session)")
    parser.add_argument("--duration", type=float, default=0, help="Observation minutes; 0 = once")
    parser.add_argument("--poll", type=float, default=60, help="Polling seconds (minimum 15)")
    parser.add_argument("--output", default="data/webull_validation.jsonl")
    parser.add_argument("--ticks", action="store_true", help="Inspect tick schema/side counts")
    parser.add_argument("--subminute", action="store_true",
                        help="Probe S5/S15 access only; never enable them in detector")
    args = parser.parse_args()
    if args.poll < 15 or args.duration < 0:
        parser.error("--poll must be >=15 seconds and --duration >=0")
    # Silence SDK and yfinance logs; never print SDK exceptions or auth payloads.
    logging.getLogger("webull.core").disabled = True
    provider = get_webull()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.duration * 60
    failed = False
    while True:
        try:
            if args.date:
                day = args.date
            else:
                recent = provider.get_bars_full_session(args.symbol)
                if recent.empty:
                    raise ValueError("No recent Webull bars")
                day = str(recent.index.max().date())
            wb = provider.get_range(args.symbol, day, day)
            raw = yf.download(args.symbol, period="5d", interval="1m", prepost=True,
                              auto_adjust=False, progress=False)
            yahoo = _standardize_df(raw)
            summary, rows = compare_bars(wb, yahoo, date=day)
            summary["symbol"] = args.symbol.upper()
            record = {"summary": summary, "bars": rows}
            if args.subminute:
                record["subminute"] = {}
                for timespan in ("S5", "S15"):
                    try:
                        payload = provider.request(
                            "get_batch_history_bar", [args.symbol.upper()], "US_STOCK", timespan,
                            count="20", trading_sessions="RTH", real_time_required=True,
                        )
                        block = payload["result"][0]
                        record["subminute"][timespan] = {
                            "count": len(block["result"]),
                            "newest_time": (block["result"][0]["time"]
                                            if block["result"] else None),
                        }
                    except Exception as exc:
                        record["subminute"][timespan] = {
                            "available": False, "http_status": getattr(exc, "http_status", None),
                        }
                print(json.dumps(record["subminute"]))
            if args.ticks:
                from src.data.ticks import TickFeed

                ticks = TickFeed(provider).get_ticks(args.symbol)
                record["ticks"] = {
                    "count": len(ticks), "fields": list(ticks.columns),
                    "raw_side_counts": ticks["raw_side"].value_counts().to_dict(),
                    "oldest_et": str(ticks.index.min()),
                    "newest_et": str(ticks.index.max()), **ticks.attrs,
                }
                print(json.dumps(record["ticks"]))
            print(json.dumps(summary))
            with output.open("a") as handle:
                handle.write(json.dumps(record, allow_nan=False) + "\n")
            failed = failed or not (summary["price_gate_pass"] and summary["coverage_gate_pass"])
        except Exception as exc:
            # Error type only: exception messages from SDK may expose credentials.
            print(f"Validation failed ({type(exc).__name__}); check auth/service/schema.")
            with output.open("a") as handle:
                handle.write(json.dumps({
                    "symbol": args.symbol.upper(),
                    "checked_at_utc": str(pd.Timestamp.now(tz="UTC")),
                    "error_type": type(exc).__name__,
                    "http_status": getattr(exc, "http_status", None),
                }) + "\n")
            failed = True
        if time.monotonic() >= deadline:
            break
        time.sleep(min(args.poll, max(0, deadline - time.monotonic())))
    print(f"Observations: {output}. No provider setting changed; full-session review required.")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
