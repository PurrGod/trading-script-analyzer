"""Default live wiring: real providers, the same sources the dashboards use."""

from __future__ import annotations

from pathlib import Path

from src.scanner.engine import Scanner
from src.scanner.models import ScannerConfig
from src.scanner.providers import CompositeLevelsProvider, RoutedPriceProvider

DEFAULT_SYMBOLS = [
    "SPX",
    "QQQ",
    "SPY",
    "NVDA",
    "TSLA",
    "META",
    "AAPL",
    "MSFT",
    "AMZN",
    "GOOGL",
    "MU",
    "AMD",
]
LEVELS_FILE = Path("data") / "scanner_levels.json"
ITICK_SYMBOLS = ("SPX",)


def build_default_scanner(
    symbols=None,
    *,
    cfg: ScannerConfig | None = None,
    always_on: bool = False,
    stale_ok: bool = False,
    levels_file: Path = LEVELS_FILE,
) -> Scanner:
    from src.config import settings
    from src.scanner.live import (
        ArchivePriceProvider,
        FallbackPriceProvider,
        GexFileNdfProvider,
        ItickPriceProvider,
        StructureLevelsProvider,
        UserLevelsProvider,
        WebullPriceProvider,
    )

    cfg = cfg or ScannerConfig()
    routes = {}
    if settings.itick_api_key:
        itick = ItickPriceProvider(settings.itick_api_key, settings.itick_base_url)
        # iTick's free tier can answer "auth failed" (2026-12-17); without a
        # fallback that took SPX's levels/alerts down with it. The archive holds
        # the same vendor price every 5 s, so the panels keep working.
        archive = ArchivePriceProvider()
        routes = {s: FallbackPriceProvider(itick, archive) for s in ITICK_SYMBOLS}
    price = RoutedPriceProvider(WebullPriceProvider(), routes)

    # Sources: vendor GEX walls + max gamma + top gamma bars + OI walls (MCP), and
    # manual levels. Nothing else is watched.
    level_sources = [UserLevelsProvider(levels_file)]
    if settings.gexfocus_mcp_api_key:
        level_sources.insert(
            0,
            StructureLevelsProvider(
                settings.gexfocus_mcp_api_key,
                settings.gexfocus_mcp_url,
                top_n=cfg.gex_top_n,
                min_share=cfg.gex_min_share,
            ),
        )
    return Scanner(
        price=price,
        levels=CompositeLevelsProvider(level_sources),
        ndf=GexFileNdfProvider(),
        symbols=[s.upper() for s in (symbols or DEFAULT_SYMBOLS)],
        cfg=cfg,
        always_on=always_on,
        stale_ok=stale_ok,
    )
