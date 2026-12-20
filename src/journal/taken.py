"""Traded-signal markers — "I pressed the button on this one."

The literature says a discretionary trader's edge is in their *selection*:
which setups they actually take versus skip. The mechanical signals are only
half the story; the other half is what the human did with them. This records
the human half.

One lightweight line per taken signal, keyed to the same identity the audit log
and the outcome labels use, so a report can join: taken vs skipped, and how each
group actually performed forward.

Deliberately NOT the full trade journal (`src/journal/store.py`). Pressing the
button must be instant and must not demand an exit price you don't have yet —
it just marks "I acted here." The CSV journal remains for full trade records.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_FILE = "data/taken_signals.jsonl"


def taken_path(file: str | None = None) -> Path:
    return Path(file or os.environ.get("TAKEN_FILE", DEFAULT_FILE))


def signal_key(rec: dict) -> str:
    """Stable identity shared with the audit log and outcome labels."""
    return (f"{str(rec.get('symbol', '')).upper()}|"
            f"{rec.get('type') or rec.get('signal_type')}|"
            f"{rec.get('bar_ts')}")


def record_taken(rec: dict, *, note: str = "", file: str | None = None) -> dict:
    """Append a 'taken' marker for this signal. Returns the record written."""
    record = {
        "taken_at": datetime.now(timezone.utc).isoformat(),
        "key": signal_key(rec),
        "symbol": str(rec.get("symbol", "")).upper(),
        "signal_type": rec.get("type") or rec.get("signal_type"),
        "bar_ts": str(rec.get("bar_ts")),
        "price": rec.get("price"),
        "verdict": rec.get("verdict"),
        "tier": rec.get("tier"),
        "score": rec.get("score"),
        "scoring_profile": rec.get("scoring_profile", "baseline"),
        "note": note,
    }
    path = taken_path(file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, allow_nan=False, default=str) + "\n")
    return record


def load_taken(file: str | None = None) -> dict[str, dict]:
    """Return {key: record}. Last write wins for a repeated press."""
    path = taken_path(file)
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("key"):
                    out[rec["key"]] = rec
    except OSError:
        pass
    return out


def is_taken(rec: dict, *, taken: dict[str, dict] | None = None,
             file: str | None = None) -> bool:
    taken = taken if taken is not None else load_taken(file)
    return signal_key(rec) in taken
