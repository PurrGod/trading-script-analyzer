"""Fetch Databento OPRA 0DTE options data for ScalpMasterV4 backtesting.

Workflow (keeps free-credit cost minimal):
  1. Discover trading dates in [start, end] from local `data/gex_archive_<SYM>_*.jsonl`
     (so every downloaded session pairs with our GEXfocus archive/heatmap).
  2. For each date, fetch `OPRA.PILLAR` `definition` (`<SYM>.OPT`, parent) and
     filter to 0DTE contracts within ±`span` points of that session's spot
     range over the extended + regular session (07:30–16:00 ET), so strikes
     touched before the open are covered (~80–180 contracts, not ~12,000+).
  3. Estimate exact dollar cost via `metadata.get_cost` BEFORE downloading
     `statistics` (morning OI), `ohlcv-1m`, `cbbo-1m`, and optional `tcbbo`.
  4. When `--download` is passed, save `.dbn.zst` + clean `.parquet` files into
     `data/opra-<sym>/` (skipping dates already downloaded unless `--force`).

Usage:
    poetry run pip install databento
    # Put DATABENTO_API_KEY=... in .env (or export it)
    poetry run python scripts/databento_opra_fetch.py --start 2026-11-23 --end 2026-12-04
    poetry run python scripts/databento_opra_fetch.py --start 2026-11-23 --end 2026-12-04 --download
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ET = ZoneInfo("America/New_York")
OPRA_DATASET = "OPRA.PILLAR"
EQUITY_DATASET = "EQUS.MINI"

# ET minute-of-day window used for BOTH strike selection and the option-data
# fetch. Defaults to the extended-session open (07:30) through the 16:00 close:
# QQQ 0DTE options genuinely trade from 07:30 ET (verified in OPRA for all nine
# sessions 11-23..12-04), so the option bars start there. The underlying also
# trades from 04:00; widen --session-start if you want that earlier low included.
DEFAULT_SESSION_START = 7 * 60 + 30   # 07:30 ET
DEFAULT_SESSION_END = 16 * 60         # 16:00 ET


def archive_spot_bounds(symbol: str, day: date,
                        archive_dir: Path = ROOT / "data",
                        window: tuple[int, int] = (DEFAULT_SESSION_START,
                                                   DEFAULT_SESSION_END),
                        ) -> tuple[float, float] | None:
    """(min_spot, max_spot) over an ET minute-of-day window, or None.

    `window` defaults to the extended + regular session (07:30–16:00 ET). The
    archive also holds overnight frames; those are excluded because prints there
    don't reflect the option session and would needlessly widen the window.
    """
    path = archive_dir / f"gex_archive_{symbol.upper()}_{day.isoformat()}.jsonl"
    if not path.exists():
        return None
    lo, hi = float("inf"), float("-inf")
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        px, ts = row.get("price"), row.get("ts")
        if not isinstance(px, int | float) or px <= 0 or ts is None:
            continue
        if row.get("stale"):
            # GEXFocus repeats the prior close through the premarket (flagged
            # stale). Keeping it would widen the window to a price that never
            # trades, e.g. 11-23's 608.22 vs a real Webull premarket low of 626.73.
            continue
        try:
            et = datetime.fromisoformat(str(ts))
        except ValueError:
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=ET)
        et = et.astimezone(ET)
        minutes = et.hour * 60 + et.minute
        if not (window[0] <= minutes < window[1]):
            continue
        lo = min(lo, float(px))
        hi = max(hi, float(px))
    return (lo, hi) if lo <= hi else None


def webull_spot_bounds(symbol: str, day: date,
                       window: tuple[int, int] = (DEFAULT_SESSION_START,
                                                  DEFAULT_SESSION_END),
                       ) -> tuple[float, float] | None:
    """(min_bar_low, max_bar_high) over an ET window from Webull 1m PRE,RTH,ATH.

    The GEXFocus archive only holds stale carryover before the open, so this is
    the real premarket source: bars start at 04:00 and use wick extremes, which
    is intentionally more inclusive for strike selection. Returns None if
    Webull is unavailable or empty so the caller can fall back to the archive.
    """
    try:
        from src.data.webull import get_webull

        df = get_webull().get_range(symbol, day.isoformat(), day.isoformat(), "1m")
    except Exception:  # noqa: BLE001 - fall back to the archive on any Webull failure
        return None
    if df is None or df.empty or not {"low", "high"}.issubset(df.columns):
        return None
    mins = df.index.hour * 60 + df.index.minute
    sub = df[(mins >= window[0]) & (mins < window[1])]
    if sub.empty:
        return None
    return (float(sub["low"].min()), float(sub["high"].max()))


def resolve_bounds(symbol: str, day: date, window: tuple[int, int],
                   source: str) -> tuple[tuple[float, float] | None, str]:
    """(bounds, provenance). 'auto' prefers real Webull premarket, else archive."""
    if source in ("auto", "webull"):
        bounds = webull_spot_bounds(symbol, day, window)
        if bounds is not None:
            return bounds, "webull"
        if source == "webull":
            raise SystemExit(f"--bounds-source webull set but no Webull bars for {symbol} {day}")
    return archive_spot_bounds(symbol, day, window=window), "gex"


def archive_dates(symbol: str, start: date, end: date,
                  archive_dir: Path = ROOT / "data") -> list[date]:
    """Trading dates in [start, end] that have a local GEX archive."""
    sym = symbol.upper()
    out = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            p = archive_dir / f"gex_archive_{sym}_{cur.isoformat()}.jsonl"
            if p.exists():
                out.append(cur)
        cur += timedelta(days=1)
    return out


def filter_zero_dte_definitions(def_df: pd.DataFrame, trade_date: date,
                                spot_bounds: tuple[float, float] | None = None,
                                span: float = 20.0) -> pd.DataFrame:
    """Keep only 0DTE contracts (and within ±span of session spot if known)."""
    if def_df.empty:
        return def_df
    exp = pd.to_datetime(def_df["expiration"], utc=True).dt.date
    out = def_df[exp == trade_date].copy()
    if spot_bounds is not None and not out.empty:
        lo, hi = spot_bounds[0] - span, spot_bounds[1] + span
        strikes = pd.to_numeric(out["strike_price"], errors="coerce")
        out = out[(strikes >= lo) & (strikes <= hi)].copy()
    return out.drop_duplicates(subset=["raw_symbol"])


def dedupe_open_interest(stats_df: pd.DataFrame,
                         oi_stat_type: int = 9) -> pd.DataFrame:
    """Extract one start-of-day Open Interest row per option symbol.

    OPRA disseminates the same morning OI across ~20 venue publisher_ids; keep
    the latest record per symbol so OI is never multiplied across venues.
    """
    if stats_df.empty:
        return pd.DataFrame(columns=["symbol", "open_interest"])
    oi = stats_df[stats_df["stat_type"] == oi_stat_type].copy()
    if oi.empty:
        return pd.DataFrame(columns=["symbol", "open_interest"])
    sym_col = "symbol" if "symbol" in oi.columns else "instrument_id"
    oi = oi.sort_index().drop_duplicates(subset=[sym_col], keep="last")
    oi["open_interest"] = pd.to_numeric(oi["quantity"], errors="coerce").fillna(0).astype(int)
    return oi[[sym_col, "open_interest"]].rename(columns={sym_col: "symbol"}).reset_index(drop=True)


def _et_iso(d: date, hh: int, mm: int) -> str:
    return datetime.combine(d, time(hh, mm), tzinfo=ET).isoformat()


def _min_to_iso(d: date, minutes: int) -> str:
    return _et_iso(d, minutes // 60, minutes % 60)


def _load_key() -> str:
    """Env var wins, else the declared Settings field (Settings forbids extras,
    so DATABENTO_API_KEY must be a declared field to live in .env)."""
    key = os.environ.get("DATABENTO_API_KEY", "").strip()
    if not key:
        try:
            from src.config import settings

            key = (settings.databento_api_key or "").strip()
        except Exception:
            key = ""
    if not key:
        raise SystemExit(
            "DATABENTO_API_KEY is not set. Add DATABENTO_API_KEY=<your_key> to .env "
            "or export it in your shell.")
    return key


def _require_databento():
    try:
        import databento as db

        return db
    except ImportError as exc:
        raise SystemExit(
            "The `databento` package is not installed in this venv.\n"
            "Install it with:  poetry run pip install databento"
        ) from exc


def run(symbol: str, start: date, end: date, *, span: float, out_dir: Path,
        download: bool, with_tcbbo: bool, with_underlying: bool, force: bool,
        volume_schema: str = "ohlcv-1m",
        session_window: tuple[int, int] = (DEFAULT_SESSION_START,
                                           DEFAULT_SESSION_END),
        bounds_source: str = "auto",
        explicit_dates: list[date] | None = None) -> None:
    db = _require_databento()
    client = db.Historical(_load_key())

    # `--dates` fetches exactly those sessions (used by the replay "download
    # chain" button); otherwise only sessions that already have a local GEX
    # archive are fetched, so a download is always paired with ladder context.
    dates = explicit_dates or archive_dates(symbol, start, end)
    if not dates:
        raise SystemExit(f"No local gex_archive_{symbol}_*.jsonl files in {start}..{end} "
                         "(pass --dates YYYY-MM-DD to fetch an explicit session)")

    parent = "SPXW.OPT" if symbol.upper() in ("SPX", "SPXW") else f"{symbol.upper()}.OPT"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"Target: {symbol.upper()} ({parent}) · {len(dates)} sessions: "
          f"{dates[0]} → {dates[-1]} · span ±{span:.0f} pts · volume={volume_schema} · "
          f"session {session_window[0] // 60:02d}:{session_window[0] % 60:02d}-"
          f"{session_window[1] // 60:02d}:{session_window[1] % 60:02d} ET")
    print(f"Mode:   {'DOWNLOAD' if download else 'COST ESTIMATE ONLY (pass --download to fetch)'}")

    total_cost = 0.0
    if with_underlying:
        u_cost = float(client.metadata.get_cost(
            dataset=EQUITY_DATASET, symbols=symbol.upper(), schema="ohlcv-1m",
            start=dates[0].isoformat(), end=(dates[-1] + timedelta(days=1)).isoformat()))
        total_cost += u_cost
        print(f"Underlying {EQUITY_DATASET} ohlcv-1m ({symbol.upper()}): est ${u_cost:.4f}")
        if download:
            u_path = out_dir / f"{symbol.lower()}_underlying_ohlcv1m.parquet"
            if force or not u_path.exists():
                u_data = client.timeseries.get_range(
                    dataset=EQUITY_DATASET, symbols=symbol.upper(), schema="ohlcv-1m",
                    start=dates[0].isoformat(),
                    end=(dates[-1] + timedelta(days=1)).isoformat())
                u_data.to_df().to_parquet(u_path)
                print(f"  saved {u_path}")

    for d in dates:
        day_dir = out_dir / d.isoformat()
        day_dir.mkdir(parents=True, exist_ok=True)
        bounds, b_src = resolve_bounds(symbol, d, session_window, bounds_source)
        def_parq = day_dir / "definition_0dte.parquet"
        def_dbn = day_dir / "definition_all.dbn.zst"

        if def_dbn.exists() and not force:
            # Re-filter from the cached raw definition (free) so changing the
            # session window or span never re-downloads definitions.
            raw_def = db.DBNStore.from_file(str(def_dbn)).to_df()
            def_df = filter_zero_dte_definitions(raw_def, d, bounds, span)
            def_df.to_parquet(def_parq)
            def_cost = 0.0
        elif def_parq.exists() and not force:
            def_df = pd.read_parquet(def_parq)
            def_cost = 0.0
        else:
            def_cost = float(client.metadata.get_cost(
                dataset=OPRA_DATASET, symbols=parent, stype_in="parent",
                schema="definition", start=d.isoformat(),
                end=(d + timedelta(days=1)).isoformat()))
            total_cost += def_cost
            # The definition is needed even in dry-run to know the filtered 0DTE
            # raw_symbols before quoting ohlcv-1m/cbbo-1m; it is normally pennies,
            # so only refuse to auto-fetch if it is unexpectedly expensive.
            if not download and def_cost > 0.50:
                print(f"{d}: definition est ${def_cost:.4f} (too high to auto-inspect; "
                      "pass --download to pull)")
                continue
            def_store = client.timeseries.get_range(
                dataset=OPRA_DATASET, symbols=parent, stype_in="parent",
                schema="definition", start=d.isoformat(),
                end=(d + timedelta(days=1)).isoformat())
            def_store.to_file(str(def_dbn))
            def_df = filter_zero_dte_definitions(def_store.to_df(), d, bounds, span)
            def_df.to_parquet(def_parq)

        syms = def_df["raw_symbol"].dropna().unique().tolist()
        if not syms:
            print(f"{d}: 0 matching 0DTE contracts (spot bounds={bounds} via {b_src})")
            continue

        # Time windows (ET): morning OI 06:00-09:30; option bars/quotes over the
        # selected session window (extended + RTH by default, 07:30-16:00).
        oi_start, oi_end = _et_iso(d, 6, 0), _et_iso(d, 9, 30)
        sess_start = _min_to_iso(d, session_window[0])
        sess_end = _min_to_iso(d, session_window[1])

        jobs = [
            ("statistics", "statistics.dbn.zst", "open_interest.parquet",
             syms, "raw_symbol", oi_start, oi_end),
            (volume_schema, f"{volume_schema}.dbn.zst", f"{volume_schema}.parquet",
             syms, "raw_symbol", sess_start, sess_end),
            ("cbbo-1m", "cbbo-1m.dbn.zst", "cbbo-1m.parquet",
             syms, "raw_symbol", sess_start, sess_end),
        ]
        if with_tcbbo:
            jobs.append(("tcbbo", "tcbbo.dbn.zst", "tcbbo.parquet",
                         syms, "raw_symbol", sess_start, sess_end))

        day_cost = def_cost
        parts = []
        for schema, dbn_name, parq_name, q_syms, stype, s_ts, e_ts in jobs:
            c = float(client.metadata.get_cost(
                dataset=OPRA_DATASET, symbols=q_syms, stype_in=stype,
                schema=schema, start=s_ts, end=e_ts))
            day_cost += c
            parts.append(f"{schema}=${c:.4f}")
            if download and (force or not (day_dir / parq_name).exists()):
                store = client.timeseries.get_range(
                    dataset=OPRA_DATASET, symbols=q_syms, stype_in=stype,
                    schema=schema, start=s_ts, end=e_ts)
                store.to_file(str(day_dir / dbn_name))
                df = store.to_df()
                if schema == "statistics":
                    df = dedupe_open_interest(df, int(db.StatType.OPEN_INTEREST))
                df.to_parquet(day_dir / parq_name)

        total_cost += (day_cost - def_cost)
        b_txt = f"{bounds[0]:.1f}–{bounds[1]:.1f}" if bounds else "all"
        print(f"{d}: {len(syms):>3} 0DTE contracts (spot {b_txt} {b_src}) | "
              f"{' '.join(parts)} | day=${day_cost:.4f}")

    print(f"Estimated total: ${total_cost:.4f}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Fetch Databento OPRA 0DTE data")
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--start", default="2026-11-23")
    ap.add_argument("--end", default="2026-12-04")
    ap.add_argument("--span", type=float, default=20.0,
                    help="Strike window +/- points around session min/max spot")
    ap.add_argument("--out", default="", help="Output dir (default data/opra-<sym>)")
    ap.add_argument("--download", action="store_true",
                    help="Actually download (default only estimates cost)")
    ap.add_argument("--with-tcbbo", action="store_true",
                    help="Also pull trade+NBBO (tcbbo) for exact last>=ask checks")
    ap.add_argument("--with-underlying", action="store_true",
                    help="Also pull EQUS.MINI ohlcv-1m underlying bars")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dates", default="",
                    help="Comma-separated explicit sessions YYYY-MM-DD (overrides the "
                         "GEX-archive pairing; used by the replay download button)")
    ap.add_argument("--session-start", default="07:30", metavar="HH:MM",
                    help="ET start of the extended+regular session window used for "
                         "strike selection AND option-bar fetch (default 07:30, when "
                         "QQQ 0DTE options begin trading; underlying trades from 04:00)")
    ap.add_argument("--session-end", default="16:00", metavar="HH:MM",
                    help="ET end of the session window (default 16:00)")
    ap.add_argument("--bounds-source", default="auto",
                    choices=("auto", "webull", "gex"),
                    help="auto = real Webull premarket bars for the strike window, "
                         "falling back to the GEX archive (RTH, stale-excluded); "
                         "webull = require Webull; gex = archive only")
    ap.add_argument("--volume-schema", default="ohlcv-1m",
                    choices=("ohlcv-1m", "cmbp-1"),
                    help="ohlcv-1m = ready-made 1m bars (priced like raw trades, "
                         "$280/GB). cmbp-1 = consolidated NBBO + trades ($0.16/GB); "
                         "far cheaper and gives event-time quotes, but you aggregate "
                         "per-minute volume from trade records yourself.")
    a = ap.parse_args()
    out = Path(a.out) if a.out else (ROOT / "data" / f"opra-{a.symbol.lower()}")
    try:
        sh, sm = (int(x) for x in a.session_start.split(":"))
        eh, em = (int(x) for x in a.session_end.split(":"))
        window = (sh * 60 + sm, eh * 60 + em)
    except ValueError as exc:
        raise SystemExit("--session-start/--session-end must be HH:MM") from exc
    explicit = [date.fromisoformat(x.strip()) for x in a.dates.split(",") if x.strip()]
    try:
        run(a.symbol, date.fromisoformat(a.start), date.fromisoformat(a.end),
            span=a.span, out_dir=out, download=a.download,
            with_tcbbo=a.with_tcbbo, with_underlying=a.with_underlying, force=a.force,
            volume_schema=a.volume_schema, session_window=window,
            bounds_source=a.bounds_source,
            explicit_dates=explicit or None)
    except ValueError as exc:
        raise SystemExit(f"bad --dates: {exc}") from exc


if __name__ == "__main__":
    main()
