"""Live rule-based GEX alerts in the terminal.

Reads the shared state `watch` publishes (data/gex_live_{SYMBOL}.json), runs
the rules in src/engine/gex_alerts.py on every new frame, and prints:
  - an alert line whenever a rule fires
  - a status line every --status seconds, so you see the read continuously

Alerts are also appended to data/gex_alerts_{SYMBOL}.jsonl.

Usage:
    poetry run python scripts/gex_alerts.py
    poetry run python scripts/gex_alerts.py --symbol QQQ --status 60
    make alerts SYMBOL=qqq
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.engine.gex_alerts import GexAlerts  # noqa: E402

ET = ZoneInfo("America/New_York")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", "-s", default="QQQ")
    ap.add_argument("--poll", type=float, default=1.0, help="seconds between file reads")
    ap.add_argument("--status", type=float, default=60.0, help="seconds between status lines")
    args = ap.parse_args()

    sym = args.symbol.upper()
    state_path = Path("data") / f"gex_live_{sym}.json"
    log_path = Path("data") / f"gex_alerts_{sym}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    engine = GexAlerts()
    last_written = None
    next_status = 0.0
    print(f"gex alerts {sym}  watching {state_path}  (ctrl-c to stop)", flush=True)

    while True:
        now = time.time()
        frame = _read(state_path)
        if frame is not None and frame.get("written_at") != last_written:
            last_written = frame.get("written_at")
            try:
                alerts = engine.observe(frame, now)
            except (KeyError, ValueError, TypeError) as exc:
                print(f"{_clock(now)}  frame error: {exc}", flush=True)
                alerts = []
            for a in alerts:
                line = f"{_clock(a.t)}  {a.kind:<18} {a.message}"
                print(line, flush=True)
                with log_path.open("a") as fh:
                    fh.write(json.dumps({"t": a.t, "kind": a.kind, "message": a.message}) + "\n")
        if now >= next_status:
            next_status = now + args.status
            print(f"{_clock(now)}  status  {engine.summary()}", flush=True)
        time.sleep(args.poll)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t, ET).strftime("%H:%M:%S")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
