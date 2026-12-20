"""Historical data fetcher with chunking, caching, and interval fallback.

Provides fetch_extended() for arbitrary date ranges and fetch_cached()
for disk-based Parquet caching. Handles yfinance's hard limits:

    1m   →  8-day chunks, max 30 days history
    5m   →  60-day limit
    15m  →  60-day limit
    30m  →  60-day limit
    1h   →  730-day limit
    1d   →  years

Cache is keyed by (symbol, interval, start, end) in .cache/.
"""

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from typing import Optional

import pandas as pd
import yfinance as yf

from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Per-interval limits and chunk sizes
# ---------------------------------------------------------------------------

INTERVAL_LIMITS = {
    "1m":  {"max_days": 30, "chunk_days": 7},
    "5m":  {"max_days": 60, "chunk_days": 60},
    "15m": {"max_days": 60, "chunk_days": 60},
    "30m": {"max_days": 60, "chunk_days": 60},
    "1h":  {"max_days": 730, "chunk_days": 730},
    "1d":  {"max_days": 9999, "chunk_days": 9999},
}

DEFAULT_CACHE_DIR = ".cache"
"""Directory for Parquet cache files (gitignored)."""

FALLBACK_INTERVALS = ["1m", "5m", "15m", "30m", "1h", "1d"]
"""Order in which intervals are tried on failure."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def fetch_extended(
    symbol: str,
    start: str,
    end: str,
    interval: str = "1m",
) -> pd.DataFrame:
    """Download OHLCV data for any date range, auto-chunking and auto-degrading.

    If the requested interval + range exceeds yfinance limits, tries longer
    intervals in order (1m → 5m → 15m → ... → 1d).

    Args:
        symbol: Ticker symbol (SPY, QQQ).
        start / end: YYYY-MM-DD date strings.
        interval: Preferred interval. Auto-degrades if range too long.

    Returns:
        DataFrame with columns [open, high, low, close, volume],
        DatetimeIndex (US/Eastern, timezone-naive).
    """
    sdate = pd.Timestamp(start).normalize()
    edate = pd.Timestamp(end).normalize() + timedelta(days=1) - timedelta(seconds=1)
    span_days = (edate - sdate).days

    from src.config import settings

    if settings.bars_provider == "webull":
        from src.data.webull import get_webull

        try:
            return await asyncio.to_thread(get_webull().get_range, symbol, start, end, interval)
        except Exception:
            logger.warning("webull_history_fallback", symbol=symbol)

    # --- Local Databento data takes priority (1-min only) ---
    if interval == "1m":
        try:
            from src.data.databento import available, load_range

            if available():
                local = load_range(symbol, start, end)
                if not local.empty:
                    # Only trust local data if it actually covers the requested
                    # end.  If the file is stale (e.g. it ends Friday and we are
                    # asked for today), fall through to a live/network source.
                    stale = (edate - local.index.max()).days >= 2
                    if not stale:
                        logger.info(
                            "using_local_databento",
                            symbol=symbol,
                            bars=len(local),
                            days=local.index.normalize().nunique(),
                        )
                        return local
                    logger.info(
                        "local_databento_stale",
                        last_bar=str(local.index.max()),
                        requested_end=str(edate.date()),
                    )
        except Exception:
            logger.debug("databento_load_failed", exc_info=True)

    # Try the requested interval first, then fall back
    intervals_to_try = [interval] + [i for i in FALLBACK_INTERVALS if i != interval]

    for intrvl in intervals_to_try:
        limits = INTERVAL_LIMITS.get(intrvl, INTERVAL_LIMITS["1d"])
        if span_days > limits["max_days"]:
            logger.debug(
                "interval_too_long",
                interval=intrvl,
                span_days=span_days,
                max_days=limits["max_days"],
            )
            continue

        chunk_days = limits["chunk_days"]

        if span_days <= chunk_days:
            df = await _download_single(symbol, sdate, edate, intrvl)
        else:
            df = await _download_chunked(symbol, sdate, edate, intrvl, chunk_days)

        if not df.empty:
            logger.info(
                "fetch_extended_ok",
                symbol=symbol,
                interval=intrvl,
                span_days=span_days,
                bars=len(df),
            )
            return df

    logger.warning("fetch_extended_no_data", symbol=symbol, start=start, end=end)
    return pd.DataFrame()


async def fetch_cached(
    symbol: str,
    start: str,
    end: str,
    interval: str = "1m",
    cache_dir: str = DEFAULT_CACHE_DIR,
    force_refresh: bool = False,
) -> pd.DataFrame:
    """Download OHLCV data with disk-based Parquet caching.

    Cache key = hash of (symbol, interval, start, end).
    On cache hit, returns instantly (no network). On miss, downloads
    and writes the cache file.

    Args:
        symbol: Ticker symbol.
        start / end: YYYY-MM-DD date strings.
        interval: Preferred interval.
        cache_dir: Directory for cache files (default: .cache/).
        force_refresh: If True, skip cache and re-download.

    Returns:
        DataFrame with columns [open, high, low, close, volume].
    """
    import hashlib

    key = f"{symbol}_{interval}_{start}_{end}"
    from src.config import settings

    if settings.bars_provider == "webull":
        key = f"webull_v1_{key}"
    cache_hash = hashlib.md5(key.encode()).hexdigest()
    cache_path = Path(cache_dir) / f"{cache_hash}.parquet"

    if not force_refresh and cache_path.exists():
        try:
            df = pd.read_parquet(cache_path)
            logger.debug(
                "cache_hit",
                symbol=symbol,
                interval=interval,
                bars=len(df),
                cache_key=cache_hash[:8],
            )
            return df
        except Exception:
            logger.warning("cache_read_error", path=str(cache_path))

    df = await fetch_extended(symbol, start, end, interval)

    if not df.empty and (settings.bars_provider != "webull"
                         or df.attrs.get("bars_provider") == "webull"):
        os.makedirs(cache_dir, exist_ok=True)
        df.to_parquet(cache_path, index=True)
        logger.debug(
            "cache_write",
            symbol=symbol,
            interval=interval,
            bars=len(df),
            cache_key=cache_hash[:8],
        )

    return df


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _download_single(
    symbol: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    interval: str,
) -> pd.DataFrame:
    """Download a single yfinance request — no chunking."""
    try:
        # yfinance's `end` is EXCLUSIVE, but our `end` is inclusive (it is the
        # last instant of the requested range). Add a day so the final day is
        # not silently dropped.
        end_exclusive = str((end + timedelta(days=1)).date())
        df = await asyncio.to_thread(
            lambda: yf.download(
                symbol,
                start=str(start.date()),
                end=end_exclusive,
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
        )
    except Exception as e:
        logger.debug("download_single_error", symbol=symbol, interval=interval, error=str(e))
        return pd.DataFrame()

    return _standardize_df(df)


async def _download_chunked(
    symbol: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
    interval: str,
    chunk_days: int,
) -> pd.DataFrame:
    """Download in ≤chunk_days windows and stitch together."""
    chunks = []
    chunk_start = start
    chunk_size = timedelta(days=chunk_days)

    while chunk_start < end:
        chunk_end = min(chunk_start + chunk_size, end)
        df = await _download_single(symbol, chunk_start, chunk_end, interval)
        if not df.empty:
            chunks.append(df)
            logger.debug(
                "chunk_downloaded",
                symbol=symbol,
                interval=interval,
                chunk_start=str(chunk_start.date()),
                chunk_end=str(chunk_end.date()),
                bars=len(df),
            )
        chunk_start = chunk_end + timedelta(minutes=1)

    if not chunks:
        return pd.DataFrame()

    full = pd.concat(chunks)
    full = full[~full.index.duplicated(keep="last")].sort_index()
    return full


def _standardize_df(df: pd.DataFrame) -> pd.DataFrame:
    """Flatten yfinance columns and ensure timezone-naive Eastern index."""
    if df.empty:
        return df

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    rename_map = {}
    for col in df.columns:
        low = str(col).lower()
        if low in ("open", "high", "low", "close", "volume"):
            rename_map[col] = low
    df = df.rename(columns=rename_map)

    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    df = df[keep]

    # Convert to US/Eastern (market hours) then drop tz so matplotlib works
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    df.index = df.index.tz_convert("US/Eastern").tz_localize(None)

    return df


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def available_intervals() -> list[str]:
    """Return the list of supported intervals."""
    return list(INTERVAL_LIMITS.keys())


def interval_limits(interval: str) -> dict:
    """Return {max_days, chunk_days} for an interval."""
    return dict(INTERVAL_LIMITS.get(interval, INTERVAL_LIMITS["1d"]))
