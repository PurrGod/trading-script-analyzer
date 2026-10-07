"""Pydantic models for the Gemini AI evaluator request/response cycle.

Defines the structured JSON payload sent to Gemini and the expected
response shape for trade regime evaluation.
"""

from datetime import datetime
from typing import List

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Request payload models
# ---------------------------------------------------------------------------


class TriggerBar(BaseModel):
    """The specific 1-minute bar that triggered the trading signal."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


class IndicatorContext(BaseModel):
    """Snapshot of key technical indicator values at signal time."""

    rsi: float = Field(ge=0, le=100, description="14-period RSI value")
    distance_to_poc: float = Field(description="Absolute distance from close to POC")
    bb_width_factor: float = Field(description="BB Width / min(BB Width over 20)")
    ema_9: float
    sma_50: float
    bb_upper: float
    bb_mid: float
    bb_lower: float


class OHLCVBar(BaseModel):
    """A single bar in the recent price action table."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


class SignalPayload(BaseModel):
    """Complete payload sent to Gemini for regime evaluation.

    Contains the signal type, trigger bar details, full indicator context,
    and the last 10 bars of price action for market context.
    """

    signal_type: str = Field(description="One of CALL_FADE, PUT_FADE, CALL_BREAKOUT, PUT_BREAKOUT")
    symbol: str = Field(description="Ticker symbol (SPY or QQQ)")
    trigger_bar: TriggerBar
    indicator_context: IndicatorContext
    recent_bars: List[OHLCVBar] = Field(
        min_length=1, max_length=10, description="Last 10 OHLCV bars for market context"
    )


# ---------------------------------------------------------------------------
# Response model
# ---------------------------------------------------------------------------


class TradeEvaluationResponse(BaseModel):
    """Structured response from Gemini evaluating the trade signal.

    All fields are validated on construction — a malformed Gemini response
    will raise a Pydantic ValidationError.
    """

    confidence_score: int = Field(ge=0, le=100, description="0-100 confidence in the signal")
    regime_type: str = Field(description="Market regime: Trending, Ranging, or Choppy Trap")
    key_risks: List[str] = Field(description="List of key risk factors for this trade")
    trade_recommendation: str = Field(description="CONFIRM or REJECT the signal")