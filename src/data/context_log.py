"""Append-only context-state log for later price-impact analysis.

One JSONL row per material state change (new AI read, new material headline,
new move episode) plus a slow heartbeat, so the READ and headlines can later
be joined against price to study what alerted you and what actually moved.
The latest state is also cached as a single JSON file for quick inspection.

News/UI state only — no account, order or position data. Files land in data/
 alongside the other collection artifacts; nothing here feeds live decisions.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_ET = ZoneInfo("America/New_York")


def default_path() -> Path:
    # Session day in ET, not UTC: after 19:00 ET the UTC date is already
    # tomorrow, which split one session's log across two files.
    day = datetime.now(_ET).strftime("%Y-%m-%d")
    return Path("data") / f"context_state_{day}.jsonl"


def append_state(payload: dict[str, Any], *, path: Path | str | None = None) -> Path:
    """Append one state row and refresh the last-state cache. Never raises."""
    p = Path(path) if path is not None else default_path()
    row = dict(payload)
    row.setdefault("logged_at", datetime.now(UTC).isoformat())
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
        last = p.with_name("context_state_last.json")
        tmp = last.with_suffix(".tmp")
        tmp.write_text(json.dumps(row, default=str), encoding="utf-8")
        os.replace(tmp, last)
    except OSError:
        pass
    return p


def load_ai_reads(symbol: str | None = None, *, directory: Path | str = "data",
                  limit: int | None = 2000) -> list[dict[str, Any]]:
    """Restore past AI reads (oldest first) from the context-state logs.

    Lets a restarted window browse reads from earlier runs. Reads are
    de-duplicated by capture timestamp (heartbeat rows repeat the last read),
    filtered to the window's symbol when the row recorded one, and returned as
    ``{"captured_at", "text"}`` entries matching ``ContextRefresh.ai_history``.
    Per-file parsing is cached, and ``limit`` keeps only the most recent reads.
    """
    d = Path(directory)
    try:
        files = sorted(d.glob("context_state_*.jsonl"))
    except OSError:
        return []
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for p in files:
        for cap, text, row_sym in _file_reads(p):
            if cap in seen:
                continue
            if symbol and row_sym and row_sym.upper() != symbol.upper():
                continue
            seen.add(cap)
            out.append({"captured_at": cap, "text": text})
    out.sort(key=lambda r: r["captured_at"] or "")
    if limit is not None:
        out = out[-limit:]
    return out


# Parsed (captured_at, text, symbol) tuples per log file, keyed by
# (path, mtime, size). A day's log re-embeds every headline in each row, so it
# can be many MB; the cache keeps a window restart from re-parsing it.
_FILE_CACHE: dict[tuple, list[tuple]] = {}


def _file_reads(p: Path) -> list[tuple]:
    try:
        st = p.stat()
    except OSError:
        return []
    key = (str(p), st.st_mtime_ns, st.st_size)
    cached = _FILE_CACHE.get(key)
    if cached is not None:
        return cached
    rows: list[tuple] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                text = row.get("ai_text")
                cap = row.get("ai_captured_at")
                if text and cap:
                    rows.append((cap, text, row.get("symbol")))
    except OSError:
        return []
    if len(_FILE_CACHE) > 64:
        _FILE_CACHE.clear()
    _FILE_CACHE[key] = rows
    return rows
