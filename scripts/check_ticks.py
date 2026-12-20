"""Tick side-semantics evidence + optional tick archiving.

Answers the one question that gates tick CVD: does the vendor hand back the
aggressor side (B=buy, A=sell) or the resting side? Run it across a live
session so the verdict rests on many prints, not one snapshot.

    make check-ticks SYMBOL=QQQ
    make check-ticks SYMBOL=QQQ ARGS="--archive --duration 30 --poll 20"

This does NOT enable CVD and does NOT change any provider setting. It only
records evidence and, with --archive, preserves the raw snapshots.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from src.data.tick_quality import archive_ticks, verify_side_semantics  # noqa: E402
from src.data.ticks import TickFeed  # noqa: E402
from src.data.webull import get_webull  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--duration", type=float, default=0,
                        help="Observation minutes; 0 = one snapshot")
    parser.add_argument("--poll", type=float, default=20,
                        help="Seconds between snapshots (minimum 15)")
    parser.add_argument("--archive", action="store_true",
                        help="Append raw tick snapshots to data/ticks/")
    parser.add_argument("--output", default="data/tick_quality.jsonl")
    args = parser.parse_args()
    if args.poll < 15 or args.duration < 0:
        parser.error("--poll must be >=15 seconds and --duration >=0")

    logging.getLogger("webull.core").disabled = True
    feed = TickFeed(get_webull())
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + args.duration * 60

    while True:
        try:
            ticks = feed.get_ticks(args.symbol)
            verification = verify_side_semantics(ticks)
            record = {
                "checked_at_utc": str(pd.Timestamp.now(tz="UTC")),
                "symbol": args.symbol.upper(),
                "at_request_cap": bool(ticks.attrs.get("at_request_cap")),
                **verification.as_dict(),
            }
            if args.archive:
                record["archive"] = archive_ticks(args.symbol, ticks)
            print(json.dumps(record))
            with output.open("a") as handle:
                handle.write(json.dumps(record, allow_nan=False) + "\n")
        except Exception as exc:
            # Error type only: SDK exception bodies may expose credentials.
            print(f"Tick check failed ({type(exc).__name__}); check auth/schema.")
        if time.monotonic() >= deadline:
            break
        time.sleep(min(args.poll, max(0, deadline - time.monotonic())))

    print(f"Evidence in {output}. No provider setting changed; no CVD enabled.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
