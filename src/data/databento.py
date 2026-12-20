"""Databento CSV loader — reads local OHLCV-1m exports.

Databento CSV format:
    ts_event,rtype,publisher_id,instrument_id,open,high,low,close,volume,symbol

This module loads those files, filters to regular trading hours (9:30-16:00 ET),
and returns the standard internal DataFrame:
    index: tz-naive US/Eastern DatetimeIndex
    columns: open, high, low, close, volume
"""

import glob
import os
from datetime import date
from typing import Optional

import pandas as pd

from src.logging_config import get_logger

logger = get_logger(__name__)

REGULAR_OPEN_MIN = 9 * 60 + 30   # 09:30 → 570
REGULAR_CLOSE_MIN = 16 * 60      # 16:00 → 960

DEFAULT_DATA_DIR = os.path.join("data", "equs-mini")


def find_csv(data_dir: str = DEFAULT_DATA_DIR) -> Optional[str]:
    """Find the OHLCV CSV in a Databento export directory."""
    for pat in ("*.ohlcv-*.csv", "*.csv"):
        matches = sorted(glob.glob(os.path.join(data_dir, pat)))
        # Skip metadata/condition json-derived files
        for m in matches:
            base = os.path.basename(m).lower()
            if "ohlcv" in base:
                return m
        if matches:
            return matches[0]
    return None


def date_bounds(path: str = DEFAULT_DATA_DIR) -> tuple[date | None, date | None]:
    """Cheaply return the (first, last) ET session date covered by a CSV.

    Reads only the header plus the first and last data lines instead of loading
    the whole export. Returns ``(None, None)`` when no readable CSV exists.
    Callers use this to avoid parsing a deep-history file that cannot contain
    the requested session (the live context was paying a 47 MB / 4 s reload
    every minute only to find the prior day was past the file's end date).
    """
    if os.path.isdir(path):
        found = find_csv(path)
        if not found:
            return None, None
        path = found
    if not os.path.exists(path):
        return None, None

    def _parse(line: bytes):
        try:
            value = line.decode("utf-8", "ignore").split(",", 1)[0].strip()
            stamp = pd.Timestamp(value)
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize("UTC")
            return stamp.tz_convert("America/New_York").date()
        except Exception:
            return None

    try:
        with open(path, "rb") as fh:
            fh.readline()  # header
            first_line = fh.readline()
            first = _parse(first_line)
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            chunk = 64 * 1024
            last_line = b""
            while size > 0:
                pos = max(0, size - chunk)
                fh.seek(pos)
                data = fh.read(size - pos)
                lines = [ln for ln in data.splitlines() if ln.strip()]
                if len(lines) >= 2 or pos == 0:
                    last_line = lines[-1] if lines else b""
                    break
                chunk *= 2
            last = _parse(last_line)
        if isinstance(first, date) and isinstance(last, date):
            return first, last
        return first or last, last or first
    except OSError:
        return None, None


def load_databento(
    path: str,
    symbol: str = "SPY",
    regular_hours: bool = True,
) -> pd.DataFrame:
    """Load a Databento OHLCV-1m CSV into the standard internal format.

    Args:
        path: Path to the CSV file (or a directory containing one).
        symbol: Ticker to filter to (the file may contain multiple).
        regular_hours: If True, keep only 09:30-16:00 ET bars.

    Returns:
        DataFrame indexed by tz-naive US/Eastern timestamps with columns
        open, high, low, close, volume. Empty if nothing found.
    """
    if os.path.isdir(path):
        found = find_csv(path)
        if not found:
            logger.warning("databento_csv_not_found", dir=path)
            return pd.DataFrame()
        path = found

    if not os.path.exists(path):
        logger.warning("databento_file_missing", path=path)
        return pd.DataFrame()

    df = pd.read_csv(path)
    required = {"ts_event", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Databento CSV missing columns: {missing}")

    if "symbol" in df.columns:
        df = df[df["symbol"] == symbol]

    if df.empty:
        # Expected for any symbol the local cache does not cover (e.g. QQQ in
        # a SPY-only file). Callers already fall back to live data, so this is
        # informational, not a warning worth printing on every run.
        logger.debug("databento_no_rows", symbol=symbol, path=path)
        return pd.DataFrame()

    ts = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert("US/Eastern")

    if regular_hours:
        minute = ts.dt.hour * 60 + ts.dt.minute
        mask = (minute >= REGULAR_OPEN_MIN) & (minute < REGULAR_CLOSE_MIN)
        df = df[mask]
        ts = ts[mask]

    out = pd.DataFrame({
        "open": df["open"].astype(float).values,
        "high": df["high"].astype(float).values,
        "low": df["low"].astype(float).values,
        "close": df["close"].astype(float).values,
        "volume": df["volume"].astype(float).values,
    })
    out.index = pd.DatetimeIndex(ts).tz_localize(None)
    out = out[~out.index.duplicated(keep="last")].sort_index()

    logger.info(
        "databento_loaded",
        symbol=symbol,
        bars=len(out),
        days=out.index.normalize().nunique(),
        start=str(out.index[0].date()) if len(out) else None,
        end=str(out.index[-1].date()) if len(out) else None,
    )
    return out


def load_range(
    symbol: str,
    start: str,
    end: str,
    data_dir: str = DEFAULT_DATA_DIR,
) -> pd.DataFrame:
    """Load a slice of local Databento data for a date range.

    Args:
        symbol: Ticker.
        start / end: YYYY-MM-DD strings (end inclusive).
        data_dir: Directory containing the CSV.

    Returns:
        DataFrame slice, or empty if unavailable.
    """
    df = load_databento(data_dir, symbol=symbol)
    if df.empty:
        return df
    s = pd.Timestamp(start)
    e = pd.Timestamp(end) + pd.Timedelta(days=1)
    return df.loc[(df.index >= s) & (df.index < e)]


def available(data_dir: str = DEFAULT_DATA_DIR) -> bool:
    """True if a local Databento CSV exists."""
    return find_csv(data_dir) is not None
