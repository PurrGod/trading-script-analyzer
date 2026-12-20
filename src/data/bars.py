"""Live bars with sufficient HTF warm-up: Webull first, whole-frame Yahoo fallback."""
import asyncio

import pandas as pd
import yfinance as yf

from src.config import settings
from src.data.history import _standardize_df
from src.logging_config import get_logger

logger = get_logger(__name__)


def validate_live_freshness(df, *, now=None):
    """Fail over if a zero-delay feed is stale during expected US trading hours.

    Holidays may conservatively fall back to Yahoo; this is not an exchange
    calendar. Outside 04:00-20:00 ET the last completed session is expected.
    """
    now = pd.Timestamp.now(tz="America/New_York") if now is None else pd.Timestamp(now)
    if now.tzinfo is None:
        raise ValueError("Explicit timezone required")
    now = now.tz_convert("America/New_York").tz_localize(None)
    if df.empty or df.index.tz is not None:
        raise ValueError("Expected nonempty ET-naive bars")
    age = (now - df.index.max()).total_seconds()
    if age < -60:
        raise ValueError("Future bar timestamp")
    if now.weekday() < 5 and 4 <= now.hour < 20 and age > 180:
        raise ValueError("Stale Webull bars during trading hours")


# Index symbols Webull's US_STOCK bar endpoint cannot serve (its Category enum
# has no index type). Yahoo carries them in caret form, at the same price scale
# as the vendor's SPX/NDX, so these act as the bar source for indexes.
BAR_ALIASES = {"SPX": "^GSPC", "SPXW": "^GSPC", "NDX": "^NDX", "VIX": "^VIX",
               "DJI": "^DJI", "RUT": "^RUT"}


def yahoo_symbol(symbol: str) -> str | None:
    """Yahoo ticker for an index Webull can't serve, else None."""
    return BAR_ALIASES.get(symbol.upper())


async def fetch_live_bars(symbol):
    alias = yahoo_symbol(symbol)
    if settings.bars_provider == "webull" and not alias:
        from src.data.webull import get_webull

        try:
            # EMA9/SMA50 on 15m requires >=750 one-minute bars. This remains
            # one request, within the endpoint's supported 1200-bar bound.
            df = await asyncio.to_thread(get_webull().get_bars_full_session, symbol, count=1200)
            validate_live_freshness(df)
            return df
        except Exception:
            # Never interpolate SDK exceptions: they may contain tokens/headers.
            logger.warning("webull_fallback", symbol=symbol, provider="yfinance")
    raw = await asyncio.to_thread(
        lambda: yf.download(alias or symbol, period="5d", interval="1m",
                            auto_adjust=True, progress=False)
    )
    df = _standardize_df(raw)
    df.attrs["bars_provider"] = "yfinance"
    if alias:
        df.attrs["bars_alias"] = alias
    return df
