"""Backfill GEXfocus history into the session archive the replay reads.

Two vendor history endpoints are combined per session:

* ``/trading/history/greeks/gex`` — the aggregate per-strike ladder (total, and
  the call/put split per strike), spot and net GEX, one snapshot per minute.
* ``/trading/history/ndf`` — per-minute NDF, FEP, the premium splits (net,
  call, put, and the 0DTE call/put) and delta exposure.

Both are merged per minute into ``data/gex_archive_<SYM>_<date>.jsonl`` so the
ladder history, replay and chat tools work for a session we did not collect
live. Call/put totals and the max-gamma strike are derived from the ladder.

What CANNOT be backfilled (no history endpoint returns them, so they stay
absent): ``flip`` / ``call_wall_gamma`` / ``put_wall_gamma`` — those exist only
in the live NDF websocket. The 0DTE/weekly per-expiry scopes also have no
history. Existing archive files are never overwritten unless --force is given.

Usage:
    poetry run python scripts/gex_backfill.py --symbols QQQ,SPY,NVDA --days 1 --force
    poetry run python scripts/gex_backfill.py --symbol SPX --days 5
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ET = ZoneInfo("America/New_York")

# Fields copied straight from a `/history/ndf` record onto the archive frame.
# `_frames_in` (src/data/ladder_history.py) reads exactly these names.
_NDF_FIELDS = ("ndf", "fep", "net_premium", "net_call_premium",
               "net_put_premium", "net_call_premium_0dte",
               "net_put_premium_0dte", "delta_exposure",
               "threshold_long", "threshold_short")


def _iso_ts(value) -> str | None:
    """Vendor timestamp (ISO string or epoch seconds/ms) -> ISO string."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 1e12:          # milliseconds
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, ET).isoformat()
    return str(value)


def build_frames(payload: dict) -> list[dict]:
    """Vendor gex-history payload -> archive frames (pure, for testing)."""
    frames = []
    for snap in payload.get("data") or []:
        ts = _iso_ts(snap.get("ts_iso") or snap.get("ts"))
        if not ts:
            continue
        ladder = []
        for b in snap.get("bars") or []:
            if not isinstance(b, dict):
                continue
            strike, total = b.get("strike"), b.get("total")
            if not isinstance(strike, int | float) or not isinstance(total, int | float):
                continue
            ladder.append({"strike": float(strike), "total": float(total),
                           "calls": b.get("calls"), "puts": b.get("puts")})
        if not ladder:
            continue
        calls = sum(b["calls"] for b in ladder if isinstance(b.get("calls"), int | float))
        puts = sum(b["puts"] for b in ladder if isinstance(b.get("puts"), int | float))
        best = max(ladder, key=lambda b: abs(b["total"]))
        frames.append({
            "ts": ts,
            "schema_version": 3,
            "price": snap.get("spot"),
            "net_gex": snap.get("net_exposure"),
            # Aggregate call/put totals and the max-|gamma| strike, derived from
            # the ladder (the stream sends these; history does not).
            "gex_calls": calls,
            "gex_puts": puts,
            # NOTE: NOT `max_gamma_strike`. That name is the NDF stream's field, and
            # mixing a ladder-derived value under it made the scrubber draw a WS
            # dot for minutes where no stream value ever arrived (2026-12-17).
            "lad_max_gamma_strike": best["strike"],
            "ladder": ladder,
            "regular_hours": True,
            "source": "gexfocus-history-backfill",
        })
    return frames


def _minute(ts) -> datetime:
    if isinstance(ts, int | float) and not isinstance(ts, bool):
        dt = datetime.fromtimestamp(float(ts), ET)
    else:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET).replace(second=0, microsecond=0)


def _atomic_write(path: Path, frames: list[dict]) -> None:
    """Write a full archive via temp file + os.replace (caller holds lock)."""
    import os
    import tempfile

    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for f in frames:
                fh.write(json.dumps(f) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def merge_flow(frames: list[dict], ndf_rows: list[dict], *,
               fill_only: bool = False) -> int:
    """Merge NDF/FEP/premium/delta history into frames by nearest minute.

    Pure. Returns how many frames got flow data. The gex and ndf series are both
    per-minute but their clocks can be a minute apart, so an exact minute match
    falls back to +/-1 minute.

    ``fill_only`` repairs frames that already have flow (the live 5 s frames):
    only missing values are written, so a repair pass never coarsens live data.
    """
    bucket: dict[str, dict] = {}
    for r in ndf_rows or []:
        try:
            k = _minute(r.get("ts")).strftime("%Y-%m-%dT%H:%M")
        except (TypeError, ValueError):
            continue
        bucket[k] = r                       # last record in the minute wins
    if not bucket:
        return 0
    merged = 0
    for f in frames:
        try:
            base = _minute(f.get("ts"))
        except (TypeError, ValueError):
            continue
        row = bucket.get(base.strftime("%Y-%m-%dT%H:%M"))
        if row is None:
            for d in (1, -1):
                k = (base + timedelta(minutes=d)).strftime("%Y-%m-%dT%H:%M")
                if k in bucket:
                    row = bucket[k]
                    break
        if row is None:
            continue
        for key in _NDF_FIELDS:
            if fill_only and f.get(key) is not None:
                continue
            f[key] = row.get(key)
        # The stream's `net_premium_0dte` is the sum of the two 0DTE legs.
        c0, p0 = row.get("net_call_premium_0dte"), row.get("net_put_premium_0dte")
        if not (fill_only and f.get("net_premium_0dte") is not None):
            f["net_premium_0dte"] = (c0 + p0) if isinstance(c0, int | float) and \
                isinstance(p0, int | float) else None
        if f.get("flow_as_of") is None:
            f["flow_as_of"] = row.get("ts")
        merged += 1
    return merged


def _sessions(client, base, key, symbol) -> list[str]:
    r = client.get(f"{base}/trading/history/greeks/gex/sessions",
                   params={"ticker": symbol.lower()}, headers={"x-api-key": key})
    r.raise_for_status()
    return [s["session_date"] for s in r.json().get("sessions", [])]


def _fetch_ndf(client, base, key, symbol, date) -> list[dict]:
    r = client.get(f"{base}/trading/history/ndf",
                   params={"ticker": symbol.lower(), "date": date, "every": 1,
                           "limit": 20000, "summary": "false"},
                   headers={"x-api-key": key})
    if r.status_code != 200:
        return []
    return r.json().get("data") or []


def _frame_minute(frame: dict) -> int | None:
    """Epoch-minute key for an archive frame (live frames carry an ISO clock)."""
    for key in ("time", "data_as_of", "written_at", "ladder_as_of", "ts"):
        v = frame.get(key)
        if v is None:
            continue
        if isinstance(v, int | float):
            return int(v) // 60
        try:
            return int(datetime.fromisoformat(
                str(v).replace("Z", "+00:00")).timestamp()) // 60
        except ValueError:
            continue
    return None


def _has_ladder(frame: dict) -> bool:
    return bool(frame.get("ladder"))


def _frame_ts(frame: dict) -> float | None:
    """Capture/vendor timestamp used to order frames chronologically."""
    for key in ("ts", "data_as_of", "ladder_as_of"):
        v = frame.get(key)
        if v is None:
            continue
        if isinstance(v, int | float) and not isinstance(v, bool):
            return float(v)
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ET)
        return dt.timestamp()
    return None


def backfill(symbols: list[str], days: int, out_dir: Path, *,
             force: bool = False, merge: bool = False,
             dates: list[str] | None = None) -> dict[str, dict[str, str]]:
    from src.config import settings
    from src.data.archive_io import archive_lock

    base = settings.gexfocus_base_url.rstrip("/")
    key = settings.gexfocus_api_key
    if not key:
        raise SystemExit("GEXFOCUS_API_KEY not set")
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, dict[str, str]] = {}
    with httpx.Client(timeout=30) as client:
        for raw in symbols:
            symbol = raw.strip().upper()
            per: dict[str, str] = {}
            if dates:
                # Explicit sessions (replay backfill): no session-list call needed.
                sessions = [d.strip() for d in dates if d and d.strip()]
            else:
                try:
                    sessions = _sessions(client, base, key, symbol)[:days]
                except httpx.HTTPError as exc:
                    result[symbol] = {"": f"session list failed: {str(exc)[:80]}"}
                    continue
            for date in sessions:
                path = out_dir / f"gex_archive_{symbol}_{date}.jsonl"
                if path.exists() and not force and not merge:
                    per[date] = f"kept existing ({path.stat().st_size} bytes)"
                    continue
                r = client.get(f"{base}/trading/history/greeks/gex",
                               params={"ticker": symbol.lower(), "date": date,
                                       "every": 1, "limit": 3000, "summary": "false"},
                               headers={"x-api-key": key})
                if r.status_code != 200:
                    per[date] = f"HTTP {r.status_code}"
                    continue
                frames = build_frames(r.json())
                ndf_rows = _fetch_ndf(client, base, key, symbol, date)
                merged = merge_flow(frames, ndf_rows)
                # Lock the whole read/repair/replace while the live watcher may
                # be appending to this file, and swap the result in atomically:
                # an unlocked truncate+rewrite lost appends and could corrupt
                # the archive if interrupted.
                with archive_lock(path.parent):
                    if merge and path.exists():
                        # Keep the live (5s) frames; add the vendor's minute frames
                        # ONLY where the archive has no ladder (e.g. minutes written
                        # while a publisher was mis-configured), so a session can be
                        # completed without dropping resolution.
                        existing = [json.loads(line) for line
                                    in path.read_text(encoding="utf-8").splitlines()
                                    if line.strip()]
                        # A frozen feed writes ladder frames marked stale=True. Those
                        # are NOT observations: if they were kept, their minutes would
                        # count as "already have a ladder" and the vendor history could
                        # never repair the gap (2026-12-17 outage). Drop them and let
                        # the history fill those minutes.
                        stale_rows = [f for f in existing if f.get("stale") is True]
                        existing = [f for f in existing if f.get("stale") is not True]
                        # Repair pass: frames added by an earlier backfill (or written
                        # live) may be missing the 0DTE premium legs, which would blank
                        # the FLOW 0C/0P lines for the whole session. Fill only gaps.
                        if ndf_rows:
                            merge_flow(existing, ndf_rows, fill_only=True)
                        have = {_frame_minute(f) for f in existing
                                if _has_ladder(f)} - {None}
                        add = [f for f in frames
                               if _frame_minute(f) is not None
                               and _frame_minute(f) not in have]
                        combined = sorted(
                            existing + add,
                            key=lambda f: (_frame_ts(f) is None,
                                           _frame_ts(f) or 0.0,
                                           _frame_minute(f) or 0))
                        _atomic_write(path, combined)
                        per[date] = (f"merged +{len(add)} (kept {len(existing)}, "
                                     f"dropped {len(stale_rows)} stale, flow {merged})")
                    else:
                        _atomic_write(path, frames)
                        per[date] = f"{len(frames)} frames, flow merged on {merged}"
            result[symbol] = per
    return result


def _parse_symbols(a) -> list[str]:
    text = a.symbols or a.symbol
    return [s.strip().upper() for s in text.replace(" ", ",").split(",") if s.strip()]


def main() -> None:
    ap = argparse.ArgumentParser(description="Backfill GEXfocus GEX + NDF history")
    ap.add_argument("--symbol", default="SPX", help="single ticker")
    ap.add_argument("--symbols", default="", help="comma list, e.g. QQQ,SPY,NVDA")
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--dates", default="",
                    help="comma list of explicit sessions, e.g. 2026-12-17 "
                         "(replay backfill; ignore --days)")
    ap.add_argument("--out", default=str(ROOT / "data"))
    ap.add_argument("--merge", action="store_true",
                    help="keep existing frames, add only minutes lacking a ladder")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing archive (needed for a partial live day)")
    a = ap.parse_args()
    symbols = _parse_symbols(a)
    if not symbols:
        raise SystemExit("no symbols given")
    dates = [d.strip() for d in a.dates.split(",") if d.strip()] if a.dates else None
    result = backfill(symbols, a.days, Path(a.out), force=a.force, merge=a.merge,
                      dates=dates)
    for sym, per in result.items():
        print(f"backfill {sym}:")
        for date, note in sorted(per.items()):
            print(f"  {date}: {note}")


if __name__ == "__main__":
    main()
