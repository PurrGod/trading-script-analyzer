"""Options chain providers — abstract interface and yfinance implementation."""

from abc import ABC, abstractmethod
from typing import Optional

import pandas as pd
import yfinance as yf

from src.logging_config import get_logger

logger = get_logger(__name__)


class OptionsChainProvider(ABC):
    """Abstract interface for option chain retrieval."""

    @abstractmethod
    def get_chain(self, symbol: str, expiration: Optional[str] = None) -> pd.DataFrame:
        ...


class YFinanceChainProvider(OptionsChainProvider):
    """Free, live-snapshot option chain via yfinance."""

    def get_chain(self, symbol: str, expiration: Optional[str] = None) -> pd.DataFrame:
        """Pull the nearest expiry chain and normalize into a single DataFrame.

        Columns: strike, oi, iv, option_type ('call' or 'put').
        """
        try:
            ticker = yf.Ticker(symbol)
            if expiration is None:
                exps = ticker.options
                if not exps:
                    logger.warning("no_expirations", symbol=symbol)
                    return pd.DataFrame()
                expiration = exps[0]

            chain = ticker.option_chain(expiration)
            calls = chain.calls[["strike", "openInterest", "impliedVolatility"]].copy()
            puts = chain.puts[["strike", "openInterest", "impliedVolatility"]].copy()
            calls.columns = ["strike", "oi", "iv"]
            puts.columns = ["strike", "oi", "iv"]
            calls["option_type"] = "call"
            puts["option_type"] = "put"

            df = pd.concat([calls, puts], ignore_index=True)
            df["oi"] = df["oi"].fillna(0).astype(float)
            df["iv"] = df["iv"].fillna(0).astype(float)
            logger.info("chain_fetched", symbol=symbol, expiry=expiration, rows=len(df))
            return df

        except Exception:
            logger.warning("chain_fetch_failed", symbol=symbol, exc_info=True)
            return pd.DataFrame()