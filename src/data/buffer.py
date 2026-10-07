"""Rolling OHLCV buffer — maintains the last 100 bars per symbol in memory.

Provides O(1) append and fast conversion to pandas DataFrames for
indicator calculations.
"""

from collections import deque
from typing import Dict

import pandas as pd

from src.data.types import Bar
from src.logging_config import get_logger

logger = get_logger(__name__)

# Number of bars to retain per symbol (100 as spec'd for indicator warm-up)
BUFFER_SIZE = 100


class RollingOHLCVBuffer:
    """Fixed-size rolling window of OHLCV bars per symbol.

    Uses collections.deque with maxlen for O(1) append/pop.
    Thread-safe for single-threaded async usage.
    """

    def __init__(self):
        self._buffers: Dict[str, deque] = {}

    def append(self, bar: Bar) -> None:
        """Push a bar into the buffer for its symbol.

        Automatically creates a new deque for the symbol on first use.

        Args:
            bar: A Bar dataclass instance.
        """
        if bar.symbol not in self._buffers:
            self._buffers[bar.symbol] = deque(maxlen=BUFFER_SIZE)
        self._buffers[bar.symbol].append(bar)

    def is_ready(self, symbol: str) -> bool:
        """Check if a symbol has accumulated enough bars for indicator calculation.

        Args:
            symbol: Ticker symbol.

        Returns:
            True if the buffer has BUFFER_SIZE (100) bars for this symbol.
        """
        return len(self._buffers.get(symbol, [])) >= BUFFER_SIZE

    def to_dataframe(self, symbol: str) -> pd.DataFrame | None:
        """Convert the rolling buffer for a symbol into a pandas DataFrame.

        Args:
            symbol: Ticker symbol.

        Returns:
            DataFrame with columns [timestamp, open, high, low, close, volume],
            or None if the symbol has no data.
        """
        bars = self._buffers.get(symbol)
        if not bars:
            return None

        data = [
            {
                "timestamp": b.timestamp,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
            }
            for b in bars
        ]
        df = pd.DataFrame(data)
        df.set_index("timestamp", inplace=True)
        return df

    def get_latest(self, symbol: str) -> Bar | None:
        """Return the most recent bar for a symbol.

        Args:
            symbol: Ticker symbol.

        Returns:
            The latest Bar, or None if no data exists.
        """
        buf = self._buffers.get(symbol)
        return buf[-1] if buf else None

    def symbol_count(self) -> int:
        """Return the number of symbols tracked in the buffer."""
        return len(self._buffers)

    def clear(self, symbol: str | None = None) -> None:
        """Clear buffer data.

        Args:
            symbol: Specific symbol to clear. If None, clears all symbols.
        """
        if symbol:
            self._buffers.pop(symbol, None)
        else:
            self._buffers.clear()