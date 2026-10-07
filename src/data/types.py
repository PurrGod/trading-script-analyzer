"""Bar dataclass — the fundamental unit of market data in the pipeline."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Bar:
    """A single OHLCV bar for one symbol at one timestamp.

    Immutable (frozen) and memory-efficient (slots).  Hashable for use in
    sets and dicts.
    """

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int

    @property
    def range(self) -> float:
        """High - Low range of the bar."""
        return self.high - self.low

    @property
    def is_green(self) -> bool:
        """True if close > open (bullish bar)."""
        return self.close > self.open

    @property
    def is_red(self) -> bool:
        """True if close < open (bearish bar)."""
        return self.close < self.open