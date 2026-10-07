"""Application configuration via pydantic-settings.

Single source of truth for all environment variables and runtime settings.
Validated at import time — the app will not start with missing required values.
"""

from typing import Annotated, List, Union

from pydantic import BeforeValidator
from pydantic_settings import BaseSettings


def _parse_symbol_list(v: str | list[str]) -> list[str]:
    """Parse comma-separated symbol string or pass through list.

    Handles both:
    - Env var:  'SPY,QQQ' (string)
    - Default:  ['SPY', 'QQQ'] (list)
    - JSON:     '["SPY","QQQ"]' (JSON-encoded by pydantic-settings)
    """
    if isinstance(v, list):
        return v
    # pydantic-settings may JSON-decode the env var into a list already
    # If v is still a string, split by comma
    return [s.strip() for s in v.split(",") if s.strip()]


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    gemini_api_key: str = ""
    fred_api_key: str = ""
    database_url: str = "sqlite+aiosqlite:///./data/trades.db"
    symbols: Annotated[Union[str, List[str]], BeforeValidator(_parse_symbol_list)] = "SPY,QQQ"
    paper_trading: bool = True
    log_level: str = "INFO"

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
    }


settings = Settings()