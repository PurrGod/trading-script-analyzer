"""In-memory providers for tests and offline replays (no network)."""

from __future__ import annotations

import pandas as pd

from src.scanner.models import Level


class MockPriceProvider:
    def __init__(self, bars: dict[str, pd.DataFrame]):
        self.bars = dict(bars)

    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        return self.bars[symbol].copy()


class MockLevelsProvider:
    def __init__(self, levels: dict[str, list[Level]]):
        self.table = dict(levels)

    async def levels(self, symbol: str, bars: pd.DataFrame) -> list[Level]:
        return list(self.table.get(symbol, []))


class MockNdfProvider:
    def __init__(self, series: dict[str, pd.Series]):
        self.table = dict(series)

    def series(self, symbol: str) -> pd.Series:
        return self.table.get(symbol, pd.Series(dtype=float))
