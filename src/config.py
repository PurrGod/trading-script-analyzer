"""Application configuration via pydantic-settings.

Single source of truth for all environment variables and runtime settings.
Validated at import time — the app will not start with missing required values.
"""

from typing import Annotated, Literal

from pydantic import BeforeValidator, Field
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
    # Webull is the verified zero-delay feed (99.2% RTH agreement). yfinance
    # remains the automatic fallback in src/data/bars.py when Webull is
    # unavailable, so this default is safe to ship.
    bars_provider: Literal["yfinance", "webull"] = "webull"
    # Scoring profile: "baseline" (shipped weights) or "experimental" (the
    # proposed reweight + entry-extension and gamma-regime gates). Defaults to
    # baseline so nothing changes unless explicitly opted in. See the README.
    scoring_profile: Literal["baseline", "experimental"] = "baseline"
    # HTF values are available as context after the warm-up fix. Restoring
    # their old 15-point bonus did not improve recovered-data ranking, so
    # keep the effective live behavior (zero HTF points) unless opted in.
    htf_score_enabled: bool = False
    entry_require_gex: bool = True
    entry_min_room_r: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    # New live decisions do not inherit legacy score/count/velocity verdicts.
    # Historical study commands retain risk_v2 unless explicitly requested.
    signal_policy: Literal["momentum_v1", "risk_v2"] = "momentum_v1"
    signal_show_research: bool = False
    # Power-hour card: the last-hour pin/vacuum watch surfaced in the signal
    # window. `suppress` also hides ordinary main signals after 15:00 ET so the
    # power-hour card is the only NEW card in the last hour. UNVALIDATED.
    signal_power_hour: bool = True
    signal_power_hour_suppress: bool = True
    entry_max_age_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    entry_max_extension_atr: float = Field(default=1.5, gt=0, allow_inf_nan=False)
    # Vendor-unit research assumptions, NOT validated universal wall thresholds.
    # Other tickers still emit price setups but WAIT for GEX verification until
    # explicitly configured; never silently inherit the QQQ floor.
    entry_gamma_min_by_symbol: dict[
        str, Annotated[float, Field(gt=0, allow_inf_nan=False)]
    ] = Field(default_factory=lambda: {"QQQ": 1e9, "SPY": 1e9})
    webull_api_key: str = ""
    webull_api_secret_key: str = ""
    journal_db: str = "data/journal.db"
    gemini_api_key: str = ""
    fred_api_key: str = ""
    flashalpha_api_key: str = ""
    flashalpha_refresh_seconds: int = 900
    flashalpha_max_age_seconds: int = 120
    flashalpha_daily_budget: int = 5
    gex_provider: str = "gexfocus"
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemini-3.1-flash-lite"
    # Optional per-window overrides; empty means use OPENROUTER_MODEL.
    openrouter_context_model: str = ""
    openrouter_gex_model: str = ""
    # Tool-calling model for the MCP chat window. Needs function calling;
    # falls back to OPENROUTER_MODEL if empty or if it errors.
    openrouter_chat_model: str = "google/gemini-3.1-flash"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    gexfocus_api_key: str = ""
    gexfocus_base_url: Literal["https://apitrading.gexfocus.app"] = "https://apitrading.gexfocus.app"
    # Ladder refresh. The strike ladder comes from the REST /greeks/last poll,
    # NOT the NDF WebSocket. Polling does not change vendor publication cadence.
    # 15s polls reduce pickup delay; provider floors at 15s and backs off on 429.
    gexfocus_refresh_seconds: int = 15
    gexfocus_max_age_seconds: int = 120
    gexfocus_stream_max_age_seconds: int = 30
    gexfocus_score_enabled: bool = True
    gexfocus_gex_points: int = 5
    gexfocus_flow_points: int = 5
    # Ladder-derived factors (flip distance, magnet pull, wall block).
    # Kill switch: false restores the previous ±5-only behaviour.
    gexfocus_ladder_enabled: bool = True
    # Structural factors: boundary side, wall/pit reward-to-risk, ladder drift.
    # Separate switch so they can be disabled without losing the factors above.
    gexfocus_structure_enabled: bool = True
    # One websocket for up to 8 tickers (ws/ndf-multi). Off until a live session
    # confirms ticks for every ticker; then GEXFOCUS_MULTI_WS=1 in .env.
    gexfocus_multi_ws: bool = False
    # NET GEX rate-of-change factor. Points of 0 records the factor without
    # changing any score, so it can be validated from the audit log first.
    gexfocus_velocity_points: int = 0
    # Separate cached expiry-map context; never a live scoring input.
    # Poll 30s (user request). NOTE: the vendor recomputes the matrix ~once a
    # minute for QQQ/SPY (measured Dec2) and serves a cached map in between, so
    # 30s polling does not yield fresher values until the vendor speeds up — it
    # is harmless (~2 req/min) and ready if they expose a faster 0DTE feed.
    gexfocus_weekly_enabled: bool = True
    gexfocus_weekly_refresh_seconds: int = 30
    gexfocus_weekly_cache: str = "data/gex_weekly.sqlite"
    # MCP macro calendar: called on demand at set ET times (not polled). The
    # result is stored in SQLite so past releases + actuals are retained.
    gexfocus_mcp_api_key: str = ""
    gexfocus_mcp_url: str = "https://mcp.gexfocus.app/mcp"
    gexfocus_mcp_calendar_enabled: bool = True
    gexfocus_mcp_calendar_times: str = "08:30,09:00,10:00,11:00,12:00,13:00,14:00,15:00,16:00"
    gexfocus_mcp_calendar_db: str = "data/gexfocus_calendar.sqlite"
    # Entry card -> vendor journal. The public GEXfocus REST key/plan exposes NO
    # write endpoint (openapi has 12 read-only /trading paths) and the MCP server
    # has no journal tool, so this stays empty until a journal URL + token exist.
    # When set, POST /api/entry_card also forwards the card there.
    gexfocus_journal_url: str = ""
    gexfocus_journal_token: str = ""
    entry_cards_dir: str = "data/entry_cards"
    # Per-ticker UI prefs (layout/panes/panel set) mirrored server-side so the
    # window origin (which includes the port) never decides whether the layout
    # is remembered.
    web_prefs_dir: str = "data/web_prefs"
    mcp_chat_db: str = "data/mcp_chat.sqlite"
    # OPRA options chains for the 0DTE convexity study (historical only). Declared
    # here because Settings forbids extra keys: an undeclared DATABENTO_API_KEY in
    # .env would fail validation at import and break every entrypoint.
    databento_api_key: str = ""
    # iTick real-time index/quote feed (SPX etc.). Declared so an undeclared
    # ITICK_API_KEY in .env does not fail Settings() at import.
    itick_api_key: str = ""
    # Free-trial host is api-free.itick.org; production is api.itick.org.
    itick_base_url: str = "api-free.itick.org"
    database_url: str = "sqlite+aiosqlite:///./data/trades.db"
    symbols: Annotated[str | list[str], BeforeValidator(_parse_symbol_list)] = "SPY,QQQ"
    # Companies tracked by the context window's WATCHLIST panel: a
    # company-specific headline is the trigger, the move is the confirmation.
    watchlist: Annotated[str | list[str], BeforeValidator(_parse_symbol_list)] = (
        "TSLA,NVDA,AAPL,MSFT,AMZN,GOOGL,META,AMD,AVGO"
    )
    paper_trading: bool = True
    log_level: str = "INFO"

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
    }


settings = Settings()
