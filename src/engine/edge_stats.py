"""Conditional edge statistics — data-derived WR/expectancy by context.

Loads `data/edge_stats.json` (built by scripts/build_edge_stats.py) and looks
up the historical win-rate and average P&L for a signal's specific context
(type, session, regime, level). This replaces hardcoded verdict assumptions
in the live feed with real, measured numbers.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Optional

STATS_PATH = "data/edge_stats.json"

# Fallback base rates (3.5-year, tight trail) if no stats file exists.
_FALLBACK_BY_TYPE = {
    "CALL_BREAKOUT": {"n": 12513, "wr": 46.7, "avg": 0.0318},
    "PUT_BREAKOUT": {"n": 12359, "wr": 47.8, "avg": 0.0367},
    "CALL_FADE": {"n": 1610, "wr": 48.1, "avg": 0.0296},
    "PUT_FADE": {"n": 1144, "wr": 48.6, "avg": 0.0737},
}
_FALLBACK_OVERALL = {"n": 27626, "wr": 47.4, "avg": 0.0356}


@dataclass(frozen=True)
class Edge:
    n: int
    wr: float
    avg: float  # average P&L per share per signal


def _edge(rec: dict) -> Optional[Edge]:
    if not rec or rec.get("n", 0) <= 0:
        return None
    return Edge(int(rec["n"]), float(rec["wr"]), float(rec["avg"]))


class EdgeStats:
    """Query the conditional edge table with graceful fallbacks."""

    def __init__(self, path: str = STATS_PATH, data: Optional[dict] = None):
        self._path = path
        self._d = data if data is not None else self._load(path)

    @staticmethod
    def _load(path: str) -> Optional[dict]:
        if not os.path.exists(path):
            return None
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return None

    @property
    def available(self) -> bool:
        return bool(self._d)

    @property
    def meta(self) -> dict:
        return (self._d or {}).get("meta", {})

    def overall(self) -> Edge:
        rec = self.meta.get("overall") or _FALLBACK_OVERALL
        return _edge(rec) or Edge(**_FALLBACK_OVERALL)

    def lookup(
        self,
        signal_type: Optional[str] = None,
        session: Optional[str] = None,
        regime: Optional[str] = None,
        at_level: Optional[bool] = None,
        min_n: int = 40,
    ) -> Optional[Edge]:
        """Return the most specific bucket with at least `min_n` samples."""
        if not self._d:
            # Fallback: type-level only
            rec = _FALLBACK_BY_TYPE.get(signal_type or "")
            return _edge(rec) if rec else None

        candidates: list[tuple[str, str]] = []
        if signal_type and session and regime:
            candidates.append(("by_type_session_regime", f"{signal_type}|{session}|{regime}"))
        if signal_type and regime:
            candidates.append(("by_type_regime", f"{signal_type}|{regime}"))
        if signal_type and session:
            candidates.append(("by_type_session", f"{signal_type}|{session}"))
        if signal_type and at_level is not None:
            candidates.append(("by_type_level", f"{signal_type}|{at_level}"))
        if session and regime:
            candidates.append(("by_session_regime", f"{session}|{regime}"))
        if signal_type:
            candidates.append(("by_type", signal_type))
        if session:
            candidates.append(("by_session", session))
        if regime:
            candidates.append(("by_regime", regime))
        if at_level is not None:
            candidates.append(("by_level", str(at_level)))

        fallback: Optional[Edge] = None
        for section, key in candidates:
            e = _edge(self._d.get(section, {}).get(key))
            if e is None:
                continue
            if e.n >= min_n:
                return e
            if fallback is None:
                fallback = e
        return fallback
