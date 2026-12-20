"""Test configuration and shared fixtures.

Provides:
- In-memory SQLite test database
- Mock API key environment variables
- Sample OHLCV data factories
- Common test utilities

Environment variables MUST be set at module level BEFORE any src imports,
since src.config.Settings() is instantiated at import time.
"""

import os

# ── Set dummy API keys for tests ─────────────────────────────────────
os.environ.setdefault("ALPACA_API_KEY", "test_key")
os.environ.setdefault("ALPACA_SECRET_KEY", "test_secret")
os.environ.setdefault("GEMINI_API_KEY", "test_key")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("SYMBOLS", "SPY,QQQ")
os.environ.setdefault("LOG_LEVEL", "DEBUG")
# ───────────────────────────────────────────────────────────────────────

# ── Keep GUI tests off the screen ─────────────────────────────────────
# Tk windows created by tests would pop up on the desktop and stay up for the
# whole run. Make them fully transparent and borderless instead: they stay
# mapped so layout/geometry logic still runs, but nothing is drawn. (Withdrawn
# windows are never laid out, which breaks sash and size assertions.) Set
# SCALP_TEST_WINDOWS=1 to show them while debugging a layout.
import tkinter as _tk  # noqa: E402

if os.environ.get("SCALP_TEST_WINDOWS") != "1" and not getattr(_tk.Tk, "_scalp_quiet", False):
    _tk_init = _tk.Tk.__init__

    def _quiet_tk_init(self, *args, **kwargs):
        _tk_init(self, *args, **kwargs)
        try:
            self.attributes("-alpha", 0.0)
            self.overrideredirect(True)
        except _tk.TclError:  # pragma: no cover - WM without alpha support
            self.withdraw()

    _tk.Tk.__init__ = _quiet_tk_init
    _tk.Tk._scalp_quiet = True
# ───────────────────────────────────────────────────────────────────────

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.models import Base


# ---------------------------------------------------------------------------
# Database fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def test_engine():
    """In-memory SQLite engine for isolated test runs."""
    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def test_session(test_engine):
    """Async session bound to the in-memory test database."""
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


# ---------------------------------------------------------------------------
# Data factories
# ---------------------------------------------------------------------------


def make_ohlcv_dataframe(
    n_bars: int = 100,
    start_price: float = 500.0,
    volatility: float = 0.5,
    seed: int = 42,
    start_time: datetime | None = None,
) -> pd.DataFrame:
    """Generate synthetic OHLCV data for testing indicator calculations.

    Args:
        n_bars: Number of 1-minute bars to generate.
        start_price: Initial price level.
        volatility: Standard deviation of price changes per bar.
        seed: Random seed for reproducibility.
        start_time: Timestamp of the first bar (defaults to now - n_bars minutes).

    Returns:
        DataFrame with columns: timestamp, open, high, low, close, volume.
    """
    rng = np.random.default_rng(seed)

    if start_time is None:
        start_time = datetime.now(timezone.utc) - timedelta(minutes=n_bars)

    # Random walk for close prices
    returns = rng.normal(0, volatility, n_bars)
    close = start_price + np.cumsum(returns)

    # Generate OHLC from close
    noise = rng.uniform(0.1, 0.5, n_bars)
    high = close + noise
    low = close - noise
    open_ = np.roll(close, 1)
    open_[0] = start_price - returns[0]  # first open

    volume = rng.integers(500_000, 5_000_000, n_bars)
    timestamps = [start_time + timedelta(minutes=i) for i in range(n_bars)]

    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


def make_bar_dict(
    symbol: str = "SPY",
    timestamp: datetime | None = None,
    open_: float = 510.0,
    high: float = 511.0,
    low: float = 509.0,
    close: float = 510.5,
    volume: int = 1_000_000,
) -> dict:
    """Create a single bar as a dict matching the Bar dataclass fields.

    Args:
        symbol: Ticker symbol.
        timestamp: Bar timestamp (defaults to now).
        open_: Open price.
        high: High price.
        low: Low price.
        close: Close price.
        volume: Volume traded.

    Returns:
        Dict with keys matching Bar dataclass fields.
    """
    if timestamp is None:
        timestamp = datetime.now(timezone.utc)
    return {
        "symbol": symbol,
        "timestamp": timestamp,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


# ---------------------------------------------------------------------------
# Mock helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_alpaca_client():
    """Return a MagicMock standing in for the Alpaca data client."""
    client = MagicMock()
    client.subscribe = AsyncMock()
    client.connect = AsyncMock()
    client.disconnect = AsyncMock()
    return client


@pytest.fixture
def mock_gemini_client():
    """Return a MagicMock standing in for the Google GenAI client."""
    client = MagicMock()
    client.generate_content = AsyncMock()
    return client

@pytest.fixture(autouse=True)
def _isolated_app_db(tmp_path, monkeypatch):
    """Never let a test open the production data/trades.db.

    src/db/database.py builds a lazy module-level engine from
    settings.database_url (sqlite+aiosqlite:///./data/trades.db). Anything that
    calls init_db() — the backtest engine does — therefore opened the LIVE 279 MB
    database, and while scalpmaster-watch was writing it SQLite raised
    "database is locked", failing an unrelated test. Point each test at its own
    temp file and clear the cached engine first.
    """
    from src.config import settings
    from src.db import database as db

    monkeypatch.setattr(settings, "database_url",
                        f"sqlite+aiosqlite:///{tmp_path / 'trades.db'}")
    db.reset_engine()
    yield
    db.reset_engine()
