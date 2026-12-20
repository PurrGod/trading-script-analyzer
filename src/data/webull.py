"""Optional Webull bars. No SDK import or authentication until first request.

All OHLCV comes from one provider. Output matches history._standardize_df:
ascending, timezone-naive America/New_York, lowercase float64 columns.
"""
from __future__ import annotations

import logging
import threading
import time
from functools import lru_cache

import numpy as np
import pandas as pd

OHLCV = ["open", "high", "low", "close", "volume"]
INTERVALS = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
             "1h": "M60", "1d": "D"}
SESSIONS = {"PRE", "RTH", "ATH", "OVN"}


class WebullError(RuntimeError):
    """Sanitized provider error: never includes SDK response text or credentials."""

    def __init__(self, message, *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


def validate_sessions(value: str) -> str:
    parts = value.split(",")
    if not parts or any(p not in SESSIONS for p in parts):
        raise ValueError("Sessions must be comma-separated PRE,RTH,ATH,OVN")
    return value


def normalize_bars(payload: dict, symbol: str, sessions: str) -> pd.DataFrame:
    """Validate the envelope and each complete OHLCV row, or fail closed."""
    try:
        blocks = [b for b in payload["result"] if b["symbol"].upper() == symbol.upper()]
        if len(blocks) != 1:
            raise ValueError("symbol")
        block = blocks[0]
        # Missing delay metadata is not proof of realtime permission.
        if str(block.get("delay_minutes")) != "0":
            raise ValueError("delay")
        rows = block["result"]
        if not isinstance(rows, list):
            raise ValueError("rows")
        if not rows:
            return pd.DataFrame(columns=OHLCV, index=pd.DatetimeIndex([]))
        raw = pd.DataFrame(rows)
        if "trading_session" in raw and not raw["trading_session"].isin(
            sessions.split(",")
        ).all():
            raise ValueError("session")
        timestamps = [pd.Timestamp(t) for t in raw["time"]]
        if any(t.tzinfo is None for t in timestamps):
            raise ValueError("naive timestamp")
        idx = pd.DatetimeIndex(pd.to_datetime(raw["time"], utc=True, errors="raise",
                                              format="ISO8601"))
        if idx.isna().any():
            raise ValueError("timestamp")
        df = raw[OHLCV].astype("float64")
        values = df.to_numpy()
        if not np.isfinite(values).all() or (df["volume"] < 0).any():
            raise ValueError("numbers")
        if (df[["open", "high", "low", "close"]] <= 0).any().any():
            raise ValueError("prices")
        if ((df["high"] < df[["open", "low", "close"]].max(axis=1)).any()
                or (df["low"] > df[["open", "high", "close"]].min(axis=1)).any()):
            raise ValueError("OHLC")
        df.index = idx.tz_convert("America/New_York").tz_localize(None)
        duplicates = df.loc[df.index.duplicated(keep=False)]
        if not duplicates.empty and (duplicates.groupby(level=0).nunique() > 1).any().any():
            raise ValueError("conflicting duplicate")
        df = df[~df.index.duplicated()].sort_index()
        df.attrs = {"bars_provider": "webull", "delay_minutes": 0,
                    "sessions": sessions, "adjustment": "vendor"}
        return df
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise WebullError("Invalid, delayed, or mismatched Webull bars") from None


class WebullBars:
    def __init__(self, app_key: str = "", app_secret: str = "", *, market_data=None):
        self._key = app_key
        self._secret = app_secret
        self._market_data = market_data
        self._option_data = None      # OptionMarketData (Webull OPRA)
        self._instrument = None       # Instrument (option contract lookup)
        self._lock = threading.RLock()
        self._last_request: dict[str, float] = {}
        self._cooldown = 0.0

    def available(self) -> bool:
        if self._market_data is not None:
            return True
        from importlib.util import find_spec

        return bool(self._key and self._secret and find_spec("webull"))

    def _connect(self):
        if self._market_data is None:
            if not self.available():
                raise WebullError("Webull credentials or optional SDK unavailable")
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient

            client = ApiClient(self._key, self._secret, "us", connect_timeout=5,
                               timeout=10, auto_retry=False,
                               token_check_duration_seconds=8,
                               token_check_interval_seconds=2)
            client.add_endpoint("us", "api.webull.com")
            # SDK defaults log authentication state to console AND a file.
            # Install a null logger first so DataClient doesn't enable them.
            client.set_stream_logger(log_level=logging.CRITICAL + 1)
            dc = DataClient(client)
            self._market_data = dc.market_data
            self._option_data = dc.option_market_data
            self._instrument = dc.instrument
        return self._market_data

    def request(self, method: str, *args, **kwargs) -> dict:
        """Serialized SDK requests, bounded retries, conservative endpoint pacing."""
        with self._lock:
            if time.monotonic() < self._cooldown:
                raise WebullError("Webull temporarily unavailable; retry later")
            status = None
            try:
                md = self._connect()
                if method in ("list_option_contracts", "get_option_contracts"):
                    md = self._instrument
                elif method.startswith("get_option"):
                    md = self._option_data
                for attempt in range(3):
                    wait = self._last_request.get(method, 0) + 0.25 - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                    self._last_request[method] = time.monotonic()
                    try:
                        response = getattr(md, method)(*args, **kwargs)
                        status = response.status_code
                    except Exception as exc:
                        status = getattr(exc, "http_status", None)
                        if status not in (429, 500, 502, 503, 504):
                            raise
                        response = None
                    if status == 200:
                        return response.json()
                    if status not in (429, 500, 502, 503, 504) or attempt == 2:
                        raise WebullError("Webull request unsuccessful")
                    # Do not retry a 429 before Retry-After (or 60s if absent).
                    headers = getattr(response, "headers", {})
                    retry = float(headers.get("Retry-After", 60 if status == 429 else 2**attempt))
                    if retry > 5:
                        self._cooldown = time.monotonic() + retry
                        raise WebullError("Webull request rate limited")
                    time.sleep(max(0, retry))
            except Exception:
                # Unsupported features/permissions must not prevent probing a
                # different feature immediately. Auth/service failures cool down.
                if status not in (400, 403, 404, 405, 417, 422):
                    self._cooldown = max(self._cooldown, time.monotonic() + 30)
                raise WebullError(
                    "Webull unavailable; check credentials, authorization or service",
                    http_status=status,
                ) from None
        raise WebullError("Webull request failed")

    def get_bars(self, symbol: str, interval: str = "1m", count: int = 500,
                 session: str = "RTH", *, start_time=None, end_time=None) -> pd.DataFrame:
        if interval not in INTERVALS:
            raise ValueError("Unvalidated Webull interval (sub-minute bars are not enabled)")
        if not 1 <= count <= 1200:
            raise ValueError("count must be between 1 and 1200")
        validate_sessions(session)
        payload = self.request(
            "get_batch_history_bar", [symbol.upper()], "US_STOCK", INTERVALS[interval],
            count=str(count), trading_sessions=session, real_time_required=True,
            start_time=start_time, end_time=end_time,
        )
        df = normalize_bars(payload, symbol, session)
        df.attrs["adjustment"] = "forward_adjusted" if interval == "1d" else "unadjusted"
        return df

    def get_bars_full_session(self, symbol: str, interval: str = "1m",
                              count: int = 500) -> pd.DataFrame:
        """Recent bars across premarket, regular AND after-hours; one request."""
        return self.get_bars(symbol, interval, count, "PRE,RTH,ATH")

    # ── option chain (Webull OPRA non-display subscription) ────────────────
    def option_contracts(self, symbol: str, *, option_type: str | None = None,
                         strike: float | None = None, start: str | None = None,
                         end: str | None = None) -> list[dict]:
        """Resolve option contracts for one underlying (returns the contract list).

        Uses `root_symbol` — the vendor rejects `underlying_symbols` with
        `x-signature is invalid`. Index options quote under a separate weekly
        root (SPX 0DTE is PM-settled **SPXW**; the plain `SPX` root returns
        nothing), so a non-`W` root that yields no rows is retried with a
        trailing `W`.
        """
        params: dict = {"category": "US_OPTION", "root_symbol": symbol.upper()}
        if option_type:
            params["option_type"] = option_type.upper()
        if strike is not None:
            params["strike_price_gte"] = float(strike)
            params["strike_price_lte"] = float(strike)
        if start:
            params["start_date"] = start
        if end:
            params["end_date"] = end

        def _rows(root: str) -> list[dict]:
            # The listing is PAGINATED at 200 rows/page (verified 2026-12-15:
            # SPXW 0DTE = 592 contracts over 3 pages). Returning only page 1
            # silently dropped strikes (e.g. SPXW 6930P) from the chain cache.
            params["root_symbol"] = root
            out: list[dict] = []
            seen: set = set()
            key = None
            for _ in range(50):                      # hard page cap
                if key:
                    params["pagination_key"] = key
                else:
                    params.pop("pagination_key", None)
                resp = self.request("list_option_contracts", **params)
                data = (resp.get("data") or []) if isinstance(resp, dict) else (resp or [])
                for row in data:
                    sym = row.get("symbol")
                    if sym not in seen:
                        seen.add(sym)
                        out.append(row)
                key = resp.get("pagination_key") if isinstance(resp, dict) else None
                if not key or not data:
                    break
            return out

        rows = _rows(symbol.upper())
        if not rows and not symbol.upper().endswith("W"):
            rows = _rows(symbol.upper() + "W")     # SPX -> SPXW, etc.
        return rows

    def option_bars(self, symbols, *, timespan: str = "M1", count: int = 390,
                    start: int | None = None, end: int | None = None) -> list[dict]:
        """1-minute OHLCV for option contracts (<=20 raw symbols).

        `start`/`end` are epoch **milliseconds** bounding the window — needed to
        recover a past session (Webull's default is "the last N bars"); omit
        them for the current session.

        Returns [{"symbol": ..., "result": [{time, open, high, low, close, volume}]}].
        """
        return self.request("get_option_history_bars", list(symbols), "US_OPTION",
                            timespan, count=str(count), real_time_required=True,
                            start_time=start, end_time=end) or []

    def option_snapshot(self, symbols) -> list[dict]:
        """Live last/bid/ask/volume/OI/greeks for option contracts (<=20 symbols)."""
        return self.request("get_option_snapshot", list(symbols), "US_OPTION") or []

    def get_range(self, symbol: str, start: str, end: str,
                  interval: str = "1m") -> pd.DataFrame:
        """Bounded backwards pagination; never label a recent 500-bar slice a range."""
        lower = pd.Timestamp(start).tz_localize("America/New_York")
        upper = (pd.Timestamp(end) + pd.Timedelta(days=1)).tz_localize("America/New_York")
        if upper <= lower:
            raise ValueError("end must not precede start")
        cursor = upper.value // 1_000_000 - 1
        chunks = []
        for _ in range(100):
            df = self.get_bars(symbol, interval, 1200, "PRE,RTH,ATH",
                               start_time=lower.value // 1_000_000, end_time=cursor)
            if df.empty:
                break
            earliest = df.index.min().tz_localize("America/New_York")
            latest = df.index.max().tz_localize("America/New_York")
            if latest.value // 1_000_000 > cursor:
                raise WebullError("Webull ignored pagination bounds")
            chunks.append(df)
            new_cursor = earliest.value // 1_000_000 - 1
            if new_cursor >= cursor:
                raise WebullError("Webull pagination did not advance")
            cursor = new_cursor
            if earliest <= lower or len(df) < 1200:
                break
        else:
            raise WebullError("Webull range exceeds pagination budget")
        if not chunks:
            raise WebullError("No Webull bars in requested range")
        result = pd.concat(chunks).sort_index()
        result = result[~result.index.duplicated(keep="first")]
        return result.loc[(result.index >= lower.tz_localize(None)) &
                          (result.index < upper.tz_localize(None))]


@lru_cache(maxsize=1)
def get_webull() -> WebullBars:
    from src.config import settings

    return WebullBars(settings.webull_api_key, settings.webull_api_secret_key)
