"""Session ladder history for the GEX strike-ladder scrubber.

Reads the day's frame archive (``data/gex_archive_<SYM>_<DATE>.jsonl`` written
by ``watch``) and returns an evenly down-sampled series of RTH frames, so the
window can show how the strike ladder evolved through the session. This is a
local file read of already-collected data — no vendor call, no new collection.
"""

from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ARCHIVE = Path("data")
RTH_OPEN, RTH_CLOSE = 570, 960          # 09:30 / 16:00 in minutes
MIN_USABLE_FRAMES = 20


def _frames_in(path: Path) -> list[dict]:
    """RTH frames from one archive file: [{t, spot, ladder, net}], keep-all.

    Cached by (path, mtime_ns, size): the dashboard rebuilds the series every
    minute and sections poll other symbols on demand, while a 37 MB session
    archive took ~0.8 s to parse each time. A rewrite (live append or backfill
    merge) changes mtime/size and invalidates the entry.
    """
    try:
        stat = path.stat()
    except OSError:
        return []
    return list(_frames_cached(str(path), stat.st_mtime_ns, stat.st_size))


@lru_cache(maxsize=6)
def _frames_cached(path_str: str, mtime_ns: int, size: int) -> list[dict]:
    path = Path(path_str)
    out: list[dict] = []
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ladder = row.get("ladder") or []
                if not ladder:
                    continue
                # A frozen feed re-publishes the last snapshot as stale=True. It
                # is not an observation: plotting it drew a flat morning.
                if row.get("stale") is True:
                    continue
                try:
                    ts = datetime.fromisoformat(str(row.get("ts", "")))
                except (TypeError, ValueError):
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=ET)
                et = ts.astimezone(ET)
                minutes = et.hour * 60 + et.minute
                rh = row.get("regular_hours")
                if rh is False or not (RTH_OPEN <= minutes < RTH_CLOSE):
                    continue
                pairs = [[b["strike"], b["total"]] for b in ladder
                         if isinstance(b.get("strike"), int | float)
                         and isinstance(b.get("total"), int | float)]
                if not pairs:
                    continue
                # Carry the session scalars so the replay can drive the GEX
                # panel + chart levels at each frame (not just the ladder).
                out.append({"t": et.strftime("%H:%M"), "time": int(et.timestamp()),
                            "spot": row.get("price"),
                            "net": row.get("net_gex"), "flip": row.get("flip"),
                            "price": row.get("price"), "net_gex": row.get("net_gex"),
                            "ndf": row.get("ndf"), "gex_calls": row.get("gex_calls"),
                            "gex_puts": row.get("gex_puts"),
                            "call_wall_gamma": row.get("call_wall_gamma"),
                            "put_wall_gamma": row.get("put_wall_gamma"),
                            "max_gamma_strike": row.get("max_gamma_strike"),
                            "fep": row.get("fep"),
                            "threshold_long": row.get("threshold_long"),
                            "threshold_short": row.get("threshold_short"),
                            "net_call_premium": row.get("net_call_premium"),
                            "net_put_premium": row.get("net_put_premium"),
                            "net_premium_0dte": row.get("net_premium_0dte"),
                            "net_call_premium_0dte": row.get("net_call_premium_0dte"),
                            "net_put_premium_0dte": row.get("net_put_premium_0dte"),
                            "regime": row.get("regime"),
                            "ladder": pairs})
    except OSError:
        return []
    # A merge can append a vendor minute frame inside a live-minute bucket; the
    # scrubber and time sampler expect file order to be chronological.
    out.sort(key=lambda f: f["time"])
    return out


def _frame_time(frame: dict) -> float | None:
    """Epoch seconds for a frame: unix ``time`` or an ISO ``source_ts``/``ts``."""
    value = frame.get("time")
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    for key in ("source_ts", "ts"):
        stamp = frame.get(key)
        if not stamp:
            continue
        try:
            dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ET)
        return dt.timestamp()
    return None


def _downsample(frames: list[dict], limit: int) -> list[dict]:
    if limit <= 0:
        return []
    if len(frames) <= limit:
        return frames
    if limit == 1:
        return [frames[-1]]
    times = [_frame_time(f) for f in frames]
    if all(t is not None for t in times) and max(times) > min(times):
        if any(a > b for a, b in zip(times, times[1:])):
            order = sorted(range(len(frames)), key=lambda i: times[i])
            frames = [frames[i] for i in order]
            times = [times[i] for i in order]
        return _downsample_time(frames, times, limit)
    # No usable clock: uniform by row index, preserving both ends.
    step = len(frames) / limit
    picked = [frames[int(i * step)] for i in range(limit)]
    if picked[-1] is not frames[-1]:
        picked[-1] = frames[-1]
    return picked


def _downsample_time(frames: list[dict], times: list[float], limit: int) -> list[dict]:
    """Uniform in ET wall-clock time, first and last frames always kept.

    Index-based sampling over a mixed-cadence archive (vendor backfill at
    1 frame/min for the morning, live capture at 1 frame/5 s afterwards)
    clustered the early slots: with 240 slots, frame 0 at 09:30 was followed
    by 09:47 because indices 0..15 were fifteen backfill minutes. Sampling at
    evenly spaced target TIMES gives every slot its share of the session
    regardless of how many raw rows each minute contains.
    """
    t0, t_last = times[0], times[-1]
    n = len(frames)
    picked: list[int] = []
    span = t_last - t0
    for slot in range(limit):
        if slot == 0:
            idx = 0
        elif slot == limit - 1:
            idx = n - 1
        else:
            target = t0 + span * slot / (limit - 1)
            prev = picked[-1]
            # Leave enough frames for the remaining slots (including the last).
            lo = prev + 1
            hi = n - 1 - (limit - 1 - slot)
            if lo > hi:
                idx = hi
            else:
                j = bisect_left(times, target, lo, hi + 1)
                if j > hi:
                    j = hi
                elif j > lo and (target - times[j - 1]) <= (times[j] - target):
                    j -= 1
                idx = j
        picked.append(idx)
    return [frames[i] for i in picked]


def _empty(symbol: str, date: str | None = None, scope: str | None = None) -> dict:
    out = {"symbol": symbol.upper(), "date": date, "frames": [], "max_abs": 0.0,
           "strike_min": None, "strike_max": None}
    if scope:
        out["scope"] = scope
    return out


def build_ladder_history(symbol: str, *, limit: int = 240,
                         date: str | None = None) -> dict:
    """Down-sampled RTH ladder frames for a date (default: newest session).

    Falls back to an earlier date when the newest archive has too few RTH
    frames. Returns ``{date, frames, max_abs}`` or ``{date: None, frames: []}``.
    """
    symbol = symbol.upper()
    if date:
        path = ARCHIVE / f"gex_archive_{symbol}_{date}.jsonl"
        if not path.exists():
            return _empty(symbol, date)
        frames = _frames_in(path)
        if len(frames) < MIN_USABLE_FRAMES:
            return _empty(symbol, date)
        return _session_view(symbol, date, frames, limit)
    files = sorted(ARCHIVE.glob(f"gex_archive_{symbol}_*.jsonl"), reverse=True)
    for path in files[:3]:
        d = path.stem.rsplit("_", 1)[-1]
        frames = _frames_in(path)
        if len(frames) < MIN_USABLE_FRAMES:
            continue
        return _session_view(symbol, d, frames, limit)
    return _empty(symbol)


def _session_view(symbol: str, date: str, frames: list[dict], limit: int) -> dict:
    """Envelope shared by the archive and the expiry-map (0DTE/week) views."""
    max_abs = 0.0
    strikes: set[float] = set()
    for f in frames:
        for s, t in f["ladder"]:
            max_abs = max(max_abs, abs(t))
            strikes.add(s)
    return {
        "symbol": symbol,
        "date": date,
        "frames": _downsample(frames, limit),
        "max_abs": max_abs,
        "strike_min": min(strikes) if strikes else None,
        "strike_max": max(strikes) if strikes else None,
    }


def parse_expiry_scope(scope: str, day, exps: list[str]) -> list[int]:
    """Column indices in ``exps`` selected by ``scope`` for session date ``day``.

    Scope grammar (all evaluated against the listed expiries — never a silent
    fallback to another expiry):

    - ``0dte``             today's expiry (only when today is listed)
    - ``1dte`` / ``Ndte``  the Nth listed expiry AFTER today (1 = next one out)
    - ``dte:0,1,2``        several of those offsets combined
    - ``exp:YYYY-MM-DD,...`` explicit expiry dates
    - ``week``             every expiry on or before this week's Friday

    Returns a sorted list of unique indices; ``[]`` when nothing matches.
    """
    s = str(scope or "").strip().lower()
    if not s or s == "aggregate":
        return []
    if s == "week":
        friday = (day + timedelta(days=(4 - day.weekday()) % 7)).isoformat()
        return [i for i, e in enumerate(exps) if e <= friday]

    offsets: list[int] = []
    if s == "0dte":
        offsets = [0]
    elif s.endswith("dte") and s[:-3].isdigit():
        offsets = [int(s[:-3])]
    elif s.startswith("dte:"):
        try:
            offsets = sorted({int(x) for x in s[4:].split(",") if x.strip()})
        except ValueError:
            return []
        if any(o < 0 for o in offsets):
            return []
    elif s.startswith("exp:"):
        want = {x.strip() for x in s[4:].split(",") if x.strip()}
        return [i for i, e in enumerate(exps) if e in want]
    else:
        return []

    today = day.isoformat()
    after = [i for i, e in enumerate(exps) if e > today]
    cols: list[int] = []
    for off in offsets:
        if off == 0:
            if today in exps:
                cols.append(exps.index(today))
        elif off - 1 < len(after):
            cols.append(after[off - 1])
    return sorted(set(cols))


def build_expiry_history(db_path, symbol: str, *, scope: str = "0dte",
                         limit: int = 480, date: str | None = None) -> dict:
    """Expiry-scoped strike history from the stored expiry maps.

    The vendor has no history endpoint for the expiry matrix, so the locally
    collected ``expiry_maps`` rows ARE the history. One frame per distinct
    vendor snapshot, keyed by ``source_ts`` (never the relay write time).

    ``scope`` accepts any of the expiry-scope spellings parsed by
    :func:`parse_expiry_scope` (``0dte``, ``1dte``, ``dte:0,1``, ``week``,
    ``exp:YYYY-MM-DD,...``): the selected expiry columns are summed per strike.
    ``0dte`` stays strict — a front-column fallback would silently label another
    expiry 0DTE.
    """
    import sqlite3

    empty = {"symbol": symbol.upper(), "date": None, "frames": [], "max_abs": 0.0,
             "scope": scope, "strike_min": None, "strike_max": None,
             "expiries": [], "available_expiries": []}
    if not scope or scope == "aggregate" or not db_path:
        return empty
    try:
        conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        # No LIMIT 4000 here: that cap made any date older than the newest
        # ~4,000 snapshots unreadable (QQQ had 11k+ rows, so a Dec-10 request
        # returned empty). Timestamp filtering happens before JSON parsing,
        # and an unspecified date stops at the newest usable session.
        rows = conn.execute(
            "SELECT source_ts, normalized FROM expiry_maps WHERE symbol=? "
            "ORDER BY source_ts DESC", (symbol.upper(),)).fetchall()
        conn.close()
    except Exception:
        return empty

    def _frame_for(row, et):
        try:
            n = json.loads(row["normalized"])
        except (TypeError, ValueError):
            return None
        exps = n.get("expirations") or []
        strikes = n.get("strikes") or []
        matrix = n.get("matrix") or []
        if not exps or not strikes or not matrix:
            return None
        cols = parse_expiry_scope(scope, et.date(), exps)
        if not cols:
            return None
        pairs = []
        for i, strike in enumerate(strikes):
            if i >= len(matrix):
                break
            vals = [matrix[i][c] for c in cols
                    if c < len(matrix[i]) and isinstance(matrix[i][c], int | float)]
            if vals and isinstance(strike, int | float):
                pairs.append([float(strike), float(sum(vals))])
        if not pairs:
            return None
        frame = {"t": et.strftime("%H:%M"), "spot": n.get("spot"),
                 "ladder": pairs, "source_ts": et.isoformat(timespec="seconds")}
        return frame, [exps[c] for c in cols], list(exps)

    def _dedupe(frames_desc):
        # Rows arrive newest-first; reverse to chronological, then keep the
        # last snapshot of each minute (the vendor can publish twice/minute).
        by_minute: dict[str, dict] = {}
        for f in reversed(frames_desc):
            by_minute[f["t"]] = f
        return list(by_minute.values())

    def _parse_et(row):
        try:
            ts = datetime.fromisoformat(str(row["source_ts"]))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=ET)
        except (TypeError, ValueError):
            return None
        return ts.astimezone(ET)

    last_date = None

    if date:
        frames_desc: list[dict] = []
        meta = None
        last_date = None
        for row in rows:
            et = _parse_et(row)
            if et is None:
                continue
            day = et.date().isoformat()
            if last_date is None or day > last_date:
                last_date = day
            if day != date:
                continue
            minutes = et.hour * 60 + et.minute
            if not (RTH_OPEN <= minutes < RTH_CLOSE):
                continue
            built = _frame_for(row, et)
            if built is None:
                continue
            frame, selected, available = built
            frames_desc.append(frame)
            if meta is None:
                meta = (selected, available)
        frames = _dedupe(frames_desc)
        selected_exps, available_exps = meta or ([], [])
        if not frames:
            return {**empty, "date": last_date, "expiries": selected_exps,
                    "available_expiries": available_exps}
        if len(frames) < MIN_USABLE_FRAMES:
            return {**empty, "date": date, "expiries": selected_exps,
                    "available_expiries": available_exps}
        out = _session_view(symbol.upper(), date, frames, limit)
        out["scope"] = scope
        out["expiries"] = selected_exps
        out["available_expiries"] = available_exps
        return out

    # Unspecified date: scan newest-first and stop once the newest session
    # with >= MIN_USABLE_FRAMES distinct RTH minutes is complete.
    active_day = None
    active_frames: list[dict] = []
    active_meta = None
    fallback = None
    selected = None
    for row in rows:
        et = _parse_et(row)
        if et is None:
            continue
        day = et.date().isoformat()
        if last_date is None or day > last_date:
            last_date = day
        minutes = et.hour * 60 + et.minute
        if not (RTH_OPEN <= minutes < RTH_CLOSE):
            continue
        built = _frame_for(row, et)
        if built is None:
            continue
        frame, selected_exps, available_exps = built
        if active_day is not None and day != active_day:
            deduped = _dedupe(active_frames)
            if len(deduped) >= MIN_USABLE_FRAMES:
                selected = (active_day, deduped, active_meta)
                break
            if fallback is None and active_frames:
                fallback = (active_day, deduped, active_meta)
            active_day = day
            active_frames = []
            active_meta = None
        if active_day is None:
            active_day = day
        if active_meta is None:
            active_meta = (selected_exps, available_exps)
        active_frames.append(frame)
    if selected is None and active_day is not None:
        deduped = _dedupe(active_frames)
        if len(deduped) >= MIN_USABLE_FRAMES:
            selected = (active_day, deduped, active_meta)
        elif fallback is None and active_frames:
            fallback = (active_day, deduped, active_meta)
    if selected is None:
        if fallback is not None:
            day, frames, meta = fallback
            selected_exps, available_exps = meta or ([], [])
            return {**empty, "date": day, "expiries": selected_exps,
                    "available_expiries": available_exps}
        return {**empty, "date": last_date}
    day, frames, meta = selected
    selected_exps, available_exps = meta or ([], [])
    out = _session_view(symbol.upper(), day, frames, limit)
    out["scope"] = scope
    out["expiries"] = selected_exps
    out["available_expiries"] = available_exps
    return out
