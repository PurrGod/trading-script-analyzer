"""GEX provider interface and factory — swappable vendor integration.

Every provider normalizes its vendor payload into one shared context dict.
`watch` and `scoring` depend only on that dict, never on a specific vendor,
so switching sources is a config change:

    GEX_PROVIDER=gexfocus   # GEXfocus Trading API (REST + NDF WebSocket)
    GEX_PROVIDER=flashalpha # FlashAlpha SDK (quota-limited snapshots)
    GEX_PROVIDER=none       # disable vendor GEX entirely

Shared context contract (keys read downstream):
    _provider           str   vendor id ("gexfocus", "flashalpha", ...)
    _stale              bool  True when the snapshot must not influence scores
    _freshness_seconds  float age of the snapshot, or None when unknown
    _units              str   human label for the magnitude
    _scope              str   what the aggregate covers
    gex_net             float net exposure, vendor-normalized (bn)
    gex_regime          str   "positive" | "negative" | "neutral" | "unknown"
    gex_flip            float gamma flip level, or None when unavailable
    gex_flip_status     str   why the flip is missing/unverified
    gex_spot            float underlying price used by the vendor
    gex_call_wall       float or None
    gex_put_wall        float or None
    above_gamma_flip    bool or None
    near_call_wall      bool
    near_put_wall       bool
    _score_enabled      bool  whether this context may adjust scores
    _gex_points         int   structural adjustment magnitude (0-10)
    _flow_points        int   flow adjustment magnitude (0-10)

GEXfocus adds live flow fields (all optional, absent for other providers):
    ndf, fep, threshold_long, threshold_short, net_premium
    _flow_stale, _flow_as_of
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class GexProvider(ABC):
    """Interface every GEX vendor adapter implements."""

    name: str = "base"

    @abstractmethod
    async def start(self, symbol: str) -> None:
        """Begin any background work (polling, streaming). Must be idempotent."""

    async def start_many(self, symbols) -> list[str]:
        """Start several symbols in one provider. Default: start the first only.

        Multi-symbol in a single process is what keeps a per-key vendor
        concurrency cap happy (see `gexpub`). Providers that cannot stream more
        than one symbol honestly report the symbols they actually started.
        """
        syms = [s for s in symbols if s]
        if not syms:
            return []
        await self.start(syms[0])
        return [syms[0]]

    @abstractmethod
    async def close(self) -> None:
        """Cancel background work and release resources. Safe to call twice."""

    @abstractmethod
    def context(self, symbol: str, price: float | None = None) -> dict | None:
        """Return the normalized GEX context for `symbol`, or None if unavailable.

        Must never raise for a vendor/network failure: return the last known
        (stale-labelled) context, or None. Callers treat None as "no GEX".
        """

    @property
    def status(self) -> str:
        """Short human-readable connection state for the heartbeat line."""
        return ""


class NullGexProvider(GexProvider):
    """No-op provider used when GEX_PROVIDER=none or no key is configured."""

    name = "none"

    async def start(self, symbol: str) -> None:
        return None

    async def start_many(self, symbols) -> list[str]:
        return []

    async def close(self) -> None:
        return None

    def context(self, symbol: str, price: float | None = None) -> dict | None:
        return None

    @property
    def status(self) -> str:
        return "disabled"


class FlashAlphaAdapter(GexProvider):
    """Adapts the synchronous FlashAlpha SDK to the async provider interface.

    FlashAlpha calls are blocking, so `context` runs them in a worker thread.
    Quota behaviour is unchanged from the original integration.
    """

    name = "flashalpha"

    def __init__(self, api_key, *, refresh_seconds=900, max_age=120, daily_budget=5):
        from src.data.flashalpha import FlashAlphaProvider

        self._inner = FlashAlphaProvider(
            api_key,
            refresh_seconds=refresh_seconds,
            max_age=max_age,
            daily_budget=daily_budget,
        )

    async def start(self, symbol: str) -> None:
        return None

    async def close(self) -> None:
        return None

    def context(self, symbol: str, price: float | None = None) -> dict | None:
        # FlashAlpha's SDK is blocking; the caller invokes this via a worker
        # thread when it needs to avoid stalling the event loop.
        return self._inner.get_gex_context(symbol, price)

    @property
    def status(self) -> str:
        return "quota-limited snapshots"


class GexFocusAdapter(GexProvider):
    """Thin async wrapper over the existing GEXfocus provider.

    The GEXfocus provider is already async and owns its own REST polling and
    NDF WebSocket lifecycle, so this adapter only forwards.
    """

    name = "gexfocus"

    def __init__(self, api_key, **kwargs):
        from src.data.gexfocus import GexFocusProvider

        self._inner = GexFocusProvider(api_key, **kwargs)

    async def start(self, symbol: str) -> None:
        await self._inner.start(symbol)

    async def start_many(self, symbols) -> list[str]:
        return await self._inner.start_many(symbols)

    async def close(self) -> None:
        await self._inner.close()

    def context(self, symbol: str, price: float | None = None) -> dict | None:
        return self._inner.context(symbol, price)

    def weekly_snapshot(self, symbol):
        return self._inner.weekly_snapshot(symbol)

    @property
    def status(self) -> str:
        return self._inner.status


def build_provider(settings, *, on_symbol: str | None = None,
                   multi_ws: bool | None = None) -> GexProvider:
    """Construct the configured provider, or a no-op when unavailable.

    Args:
        settings: the application Settings instance.
        on_symbol: the symbol watch will trade; GEXfocus only serves a fixed set.
        multi_ws: override the settings flag. gexpub passes True (it is the ONE
            owner of the per-key multi socket); watch keeps the settings value
            (False) so its per-ticker sockets never fight gexpub's.

    Returns:
        A ready-to-`start()` provider. Never raises for missing keys: an
        unconfigured vendor yields NullGexProvider so watch keeps working.
    """
    choice = (getattr(settings, "gex_provider", "") or "").strip().lower()

    if choice in ("", "none", "off", "disabled"):
        return NullGexProvider()

    if choice == "gexfocus":
        from src.data.gexfocus import SUPPORTED

        if not settings.gexfocus_api_key:
            return NullGexProvider()
        if on_symbol and on_symbol.upper() not in SUPPORTED:
            return NullGexProvider()
        return GexFocusAdapter(
            settings.gexfocus_api_key,
            refresh_seconds=settings.gexfocus_refresh_seconds,
            max_age=settings.gexfocus_max_age_seconds,
            stream_max_age=settings.gexfocus_stream_max_age_seconds,
            score_enabled=settings.gexfocus_score_enabled,
            gex_points=settings.gexfocus_gex_points,
            flow_points=settings.gexfocus_flow_points,
            ladder_enabled=settings.gexfocus_ladder_enabled,
            structure_enabled=getattr(settings, "gexfocus_structure_enabled", True),
            velocity_points=settings.gexfocus_velocity_points,
            weekly_enabled=getattr(settings, "gexfocus_weekly_enabled", True),
            weekly_refresh_seconds=getattr(settings, "gexfocus_weekly_refresh_seconds", 180),
            multi_ws=(getattr(settings, "gexfocus_multi_ws", False)
                      if multi_ws is None else multi_ws),
        )

    if choice == "flashalpha":
        if not settings.flashalpha_api_key:
            return NullGexProvider()
        return FlashAlphaAdapter(
            settings.flashalpha_api_key,
            refresh_seconds=settings.flashalpha_refresh_seconds,
            max_age=settings.flashalpha_max_age_seconds,
            daily_budget=settings.flashalpha_daily_budget,
        )

    return NullGexProvider()
