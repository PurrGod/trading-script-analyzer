"""Quota-limited FlashAlpha GEX snapshots; never used to decide a verdict.

GEX and levels cost two requests per refresh. The local UTC-day budget is
shared across symbols and process restarts. It cannot account for calls made
outside this application. No credentials or provider error bodies are logged.
"""

import math
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from flashalpha import FlashAlpha

from src.logging_config import get_logger

logger = get_logger(__name__)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _timestamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # The documented as_of field can be an ET wall-clock string. Do not
        # guess its timezone; only trust explicitly offset-aware timestamps.
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def snapshot_context(snapshot, price=None, *, now=None, max_age=120):
    """Recompute age and proximity without pretending a cached fetch is fresh."""
    now = now or datetime.now(UTC)
    ctx = dict(snapshot)
    stamp = _timestamp(ctx.get("_data_as_of"))
    age = (now - stamp).total_seconds() if stamp else None
    ctx["_freshness_seconds"] = max(0, age) if age is not None else None
    ctx["_stale"] = age is None or age > max_age or age < -60
    price = _number(price) if price is not None else _number(ctx.get("gex_spot"))
    flip = ctx.get("gex_flip")
    ctx["above_gamma_flip"] = price > flip if price and flip else None
    for side in ("call", "put"):
        wall = ctx.get(f"gex_{side}_wall")
        ctx[f"near_{side}_wall"] = bool(price and wall and abs(price - wall) / wall < 0.005)
    return ctx


def normalize_gex(gex, levels, *, now=None):
    """Normalize documented SDK responses; never manufacture a GEX ratio."""
    if not isinstance(gex, dict) or not isinstance(levels, dict):
        raise ValueError("Expected JSON objects")
    net = _number(gex.get("net_gex"))
    if net is None:
        raise ValueError("Missing finite net GEX")
    lv = levels.get("levels")
    if not isinstance(lv, dict):
        raise ValueError("Missing levels object")
    # Use only a published, quality-approved flip. No cumulative-strike proxy.
    flip = _number(lv.get("gamma_flip")) if lv.get("gamma_flip_status") == "available" else None
    if flip is not None and flip <= 0:
        flip = None
    # All feeds used by both calls must have timestamps. Daily OI is expected
    # to be older, and is reported separately rather than treated as stale quotes.
    stamps = []
    for payload in (gex, levels):
        envelope = payload.get("data_as_of") or {}
        for feed in ("equity_feed", "equity_options_feed"):
            stamp = _timestamp(envelope.get(feed))
            if stamp is None:
                stamps = []
                break
            stamps.append(stamp)
        if len(stamps) not in (2, 4):
            break
    data_time = min(stamps).isoformat() if len(stamps) == 4 else None
    now = now or datetime.now(UTC)
    ctx = {
        "gex_net": net / 1e9,  # SDK: dollars per 1% spot move
        "gex_regime": "positive" if net > 0 else "negative" if net < 0 else "neutral",
        "gex_spot": _number(gex.get("underlying_price")),
        "gex_flip": flip,
        "gex_flip_status": lv.get("gamma_flip_status", "unknown"),
        "_provider": "flashalpha",
        "_units": "bn$/1%",
        "_fetched_at": now.isoformat(),
        "_data_as_of": data_time,
        "_oi_as_of": (gex.get("data_as_of") or {}).get("oi_feed"),
        "_scope": "provider-default expiry",
    }
    for side in ("call", "put"):
        wall = _number(lv.get(f"{side}_wall"))
        ctx[f"gex_{side}_wall"] = wall if wall and wall > 0 else None
    return ctx


class FlashAlphaProvider:
    """Synchronous SDK adapter; watch runs this in a worker thread."""

    def __init__(self, api_key, *, refresh_seconds=900, max_age=120,
                 daily_budget=5, budget_path="data/flashalpha_usage.db", client=None):
        self.client = client if client is not None else (
            FlashAlpha(api_key, timeout=5) if api_key else None
        )
        self.refresh_seconds = max(60, refresh_seconds)
        self.max_age = max_age
        self.daily_budget = max(0, daily_budget)
        self.budget_path = Path(budget_path)
        self.cache = {}
        self.next_attempt = {}
        self.disabled = set()
        self.lock = threading.Lock()

    def _reserve(self, now):
        self.budget_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.budget_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, count INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            day = now.date().isoformat()
            row = db.execute("SELECT count FROM usage WHERE day = ?", (day,)).fetchone()
            used = row[0] if row else 0
            if used >= self.daily_budget:
                return False
            db.execute("INSERT OR REPLACE INTO usage VALUES (?, ?)", (day, used + 1))
        return True

    def get_gex_context(self, symbol, price=None, *, now=None):
        now = now or datetime.now(UTC)
        symbol = symbol.upper()
        with self.lock:
            cached = self.cache.get(symbol)
            if (self.client and symbol not in self.disabled
                    and now.timestamp() >= self.next_attempt.get(symbol, 0)):
                self.next_attempt[symbol] = now.timestamp() + self.refresh_seconds
                try:
                    if not self._reserve(now):
                        return self._cached(cached, price, now)
                    gex = self.client.gex(symbol)
                    if not self._reserve(now):
                        return self._cached(cached, price, now)
                    levels = self.client.exposure_levels(symbol)
                    for payload in (gex, levels):
                        if payload.get("symbol", symbol).upper() != symbol:
                            raise ValueError("Unexpected response symbol")
                    cached = normalize_gex(gex, levels, now=now)
                    self.cache[symbol] = cached
                except Exception as exc:
                    status = getattr(exc, "status_code", None)
                    if status in (401, 403):
                        self.disabled.add(symbol)
                    if status == 429:
                        retry = getattr(exc, "retry_after", None) or 3600
                        self.next_attempt[symbol] = now.timestamp() + max(retry, 60)
                    logger.warning("flashalpha_unavailable", symbol=symbol,
                                   error_type=type(exc).__name__)
            return self._cached(cached, price, now)

    def _cached(self, cached, price, now):
        if cached is None:
            return None
        return snapshot_context(cached, price, now=now, max_age=self.max_age)


_provider = None


def get_gex_context(symbol, price=None):
    """Lazy process-wide provider; reads key from Settings, never from logs."""
    global _provider
    if _provider is None:
        from src.config import settings

        _provider = FlashAlphaProvider(
            settings.flashalpha_api_key,
            refresh_seconds=settings.flashalpha_refresh_seconds,
            max_age=settings.flashalpha_max_age_seconds,
            daily_budget=settings.flashalpha_daily_budget,
        )
    return _provider.get_gex_context(symbol, price)
