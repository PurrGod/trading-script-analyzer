"""Experimental Webull tick snapshots, NOT a complete consolidated trade tape.

The REST endpoint has no documented sequence ID/cursor. Never accumulate polling
snapshots into session CVD: identical prints may be legitimate and overlap may
hide lost trades. Preserve multiplicity and report snapshot coverage explicitly.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.data.webull import WebullError, get_webull, validate_sessions


def normalize_ticks(payload: dict, symbol: str, *, verified_side_map=None) -> pd.DataFrame:
    """Use the existing delta engine's B/A/N convention ONLY with verified mapping.

    Without an explicitly supplied mapping, every aggressor side is unknown.
    Raw vendor side is retained; B/S/G/L/N meanings are not defined by its schema.
    """
    mapping = verified_side_map or {}
    if not set(mapping.values()) <= {"B", "A", "N"}:
        raise ValueError("Mapped sides must use delta engine B/A/N convention")
    try:
        if payload["symbol"].upper() != symbol.upper():
            raise ValueError("symbol")
        rows = payload["result"]
        if not isinstance(rows, list):
            raise ValueError("rows")
        raw = pd.DataFrame(rows, columns=["time", "price", "volume", "side",
                                          "trading_session"])
        idx = pd.to_datetime(pd.to_numeric(raw["time"], errors="raise"), unit="ms", utc=True)
        df = pd.DataFrame({"price": pd.to_numeric(raw["price"], errors="raise"),
                           "size": pd.to_numeric(raw["volume"], errors="raise"),
                           "raw_side": raw["side"],
                           "side": raw["side"].map(mapping).fillna("N"),
                           "symbol": symbol.upper(),
                           "trading_session": raw["trading_session"]})
        if (idx.isna().any() or not np.isfinite(df[["price", "size"]]).all().all()
                or (df["price"] <= 0).any() or (df["size"] < 0).any()):
            raise ValueError("invalid tick")
        df.index = pd.DatetimeIndex(idx).tz_convert("America/New_York").tz_localize(None)
        df = df.sort_index(kind="stable")
        df.attrs = {"provider": "webull", "scope": "REST snapshot, not session tape",
                    "side_mapping_verified": bool(mapping), "tick_count": len(df),
                    "unknown_volume": float(df.loc[df["side"] == "N", "size"].sum())}
        return df
    except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
        raise WebullError("Invalid Webull tick response") from None


class TickFeed:
    def __init__(self, provider=None, *, verified_side_map=None):
        self.provider = provider if provider is not None else get_webull()
        self.verified_side_map = verified_side_map

    def get_ticks(self, symbol: str, count: int = 1000,
                  session: str = "PRE,RTH,ATH") -> pd.DataFrame:
        if not 1 <= count <= 1000:
            raise ValueError("Tick count must be 1..1000")
        validate_sessions(session)
        payload = self.provider.request("get_tick", symbol.upper(), "US_STOCK",
                                        count=str(count), trading_sessions=session)
        df = normalize_ticks(payload, symbol, verified_side_map=self.verified_side_map)
        if not df["trading_session"].isin(session.split(",")).all():
            raise WebullError("Tick session mismatch")
        df.attrs["at_request_cap"] = len(df) >= count
        return df

    def cvd(self, symbol: str, since, *, until=None) -> float:
        """Snapshot delta, refusing unverified sides or an uncovered start time.

        Even when this succeeds it is feed-specific, not proof of tape completeness.
        No result from this experimental API participates in signal scores.
        """
        if not self.verified_side_map:
            raise WebullError("Tick CVD disabled until vendor side semantics are verified")
        start = pd.Timestamp(since)
        finish = pd.Timestamp(until) if until is not None else pd.Timestamp.now(
            tz="America/New_York"
        )
        if start.tzinfo is None or finish.tzinfo is None:
            raise ValueError("CVD boundaries must have explicit timezones")
        start = start.tz_convert("America/New_York").tz_localize(None)
        finish = finish.tz_convert("America/New_York").tz_localize(None)
        if finish <= start:
            raise ValueError("until must follow since")
        df = self.get_ticks(symbol)
        if df.empty or df.index.min() > start:
            raise WebullError("REST snapshot does not cover requested CVD window")
        window = df.loc[(df.index >= start) & (df.index < finish)]
        if window.empty or (window["side"] == "N").any():
            raise WebullError("CVD window empty or contains unclassified trades")
        return float(window.loc[window["side"] == "B", "size"].sum()
                     - window.loc[window["side"] == "A", "size"].sum())

    def delta_window(self, symbol: str, minutes: float = 5) -> float:
        now = pd.Timestamp.now(tz="America/New_York")
        return self.cvd(symbol, now - pd.Timedelta(minutes=minutes), until=now)
