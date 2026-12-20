"""One-process GEX publisher for several tickers.

Uses the vendor's `ws/ndf-multi` endpoint: ONE websocket carrying up to eight
tickers. The vendor allows one multi socket per key (a second is closed with
1008), so gexpub is the single owner of it; `watch` keeps its per-ticker
`ws/ndf` sockets, which are a separate allowance. Single names (AAPL MSFT AMZN
GOOGL META NVDA TSLA) stream NDF/FEP/premiums here but have NULL GEX fields —
their gamma still comes from the REST ladder poll. MU and AMD are not streamable
by the vendor at all.

One shared HTTP client and one shared REST cooldown for every symbol. Writes
the same files `watch` does — `data/gex_live_<SYM>.json` and
`data/gex_archive_<SYM>_<date>.jsonl` (+ the weekly cache) — so the context
windows, `gexwin`, the scanner's NDF slopes and the replay ladder read them
unchanged. No signal feed.
"""

from __future__ import annotations

import asyncio

from src.logging_config import get_logger

logger = get_logger(__name__)


def parse_symbols(text: str) -> list[str]:
    """'qqq, spy nvda' -> ['QQQ', 'SPY', 'NVDA'] (order kept, deduped later)."""
    return [s.strip().upper() for s in
            str(text or "").replace(" ", ",").split(",") if s.strip()]


async def publish(symbols: list[str], *, interval: float = 1.0) -> None:
    """Publish GEX for `symbols` from a single process until cancelled."""
    from src.config import settings
    from src.data.gex_provider import build_provider

    # on_symbol=None: build the adapter regardless of one symbol's support; the
    # multi-symbol filter/cap happens inside start_many. multi_ws=True: gexpub
    # owns the ONE per-key multi socket regardless of the watch-oriented flag.
    provider = build_provider(settings, on_symbol=None, multi_ws=True)
    if provider.name != "gexfocus":
        print(f"gexpub needs the gexfocus provider (got '{provider.name}'). "
              "Set GEX_PROVIDER=gexfocus and GEXFOCUS_API_KEY in .env.")
        return

    started = await provider.start_many(symbols)
    if not started:
        print("No supported symbols to publish "
              "(supported: SPX NDX SPY QQQ AAPL MSFT AMZN GOOGL META NVDA TSLA).")
        return
    skipped = [s for s in symbols if s not in started]
    print(f"GEX publisher · {provider.name} · one multi socket · {', '.join(started)}"
          + (f"   (skipped: {', '.join(skipped)} — not streamable by the vendor)"
             if skipped else ""))
    print("→ data/gex_live_<SYM>.json + data/gex_archive_<SYM>_<date>.jsonl "
          "· Ctrl+C to stop")
    await asyncio.sleep(4)  # let each stream receive its first message

    from src.runner.watch import _publish_gex_loop

    tasks = [
        asyncio.create_task(_publish_gex_loop(s, provider, interval=interval),
                            name=f"gexpub_{s}")
        for s in started
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await provider.close()
        print("Stopped.")
