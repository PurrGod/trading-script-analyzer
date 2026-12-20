"""Provider interfaces (the seams the scanner depends on) and small composites."""

from __future__ import annotations

from typing import Protocol

import pandas as pd

from src.scanner.models import Level


class PriceDataProvider(Protocol):
    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        """1-minute OHLC(V) bars, datetime index."""


class LevelsProvider(Protocol):
    async def levels(self, symbol: str, bars: pd.DataFrame) -> list[Level]:
        """Key levels for the symbol (GEX, OI, prior-day, user-defined)."""


class NdfDataProvider(Protocol):
    def series(self, symbol: str) -> pd.Series:
        """NDF samples indexed by UTC timestamp. Empty when the symbol has no NDF."""


class RoutedPriceProvider:
    """Default source for every symbol, with per-symbol overrides (e.g. SPX from iTick)."""

    def __init__(
        self, default: PriceDataProvider, routes: dict[str, PriceDataProvider] | None = None
    ):
        self.default = default
        self.routes = {k.upper(): v for k, v in (routes or {}).items()}

    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        provider = self.routes.get(symbol.upper(), self.default)
        return await provider.bars_1m(symbol)


class CompositeLevelsProvider:
    """Merges several level sources. Levels at the same price become one line.

    A failing source is skipped, so one bad feed cannot blank every level.
    """

    def __init__(self, providers: list[LevelsProvider]):
        self.providers = providers

    async def levels(self, symbol: str, bars: pd.DataFrame) -> list[Level]:
        merged: dict[str, Level] = {}
        for provider in self.providers:
            try:
                found = await provider.levels(symbol, bars)
            except Exception:  # noqa: BLE001 - isolate one source
                continue
            for lv in found:
                k = f"{lv.price:.2f}"
                if k in merged:
                    prev = merged[k]
                    if lv.name not in prev.name:
                        merged[k] = Level(f"{prev.name} / {lv.name}", prev.price, prev.kind)
                else:
                    merged[k] = lv
        return sorted(merged.values(), key=lambda lv: lv.price)
