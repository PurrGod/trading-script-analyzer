"""System prompt and payload builder for the Gemini AI evaluator.

Contains the strict System Instruction prompt that instructs Gemini
to act as an expert quantitative scalp trader, and utilities to build
the structured JSON payload from a detected Signal.
"""

import pandas as pd

from src.ai.models import IndicatorContext, OHLCVBar, SignalPayload, TriggerBar
from src.engine.types import Signal
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# System Instruction
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = """You are an expert quantitative scalp trader.
Given the indicator signal and recent 10-bar market context, evaluate the market regime.
Return a structured JSON output with:
1. confidence_score (0-100)
2. regime_type (Trending, Ranging, Choppy Trap)
3. key_risks (list of strings)
4. trade_recommendation (CONFIRM / REJECT)

Evaluation criteria:
- Trending: Price making clear directional moves, EMA and SMA aligned, BB bands expanding.
- Ranging: Price oscillating between support and resistance, BB bands flat or contracting.
- Choppy Trap: Erratic price action, false breakouts, mixed signals — avoid trading.

Be conservative: only CONFIRM if the signal aligns strongly with price action and market structure.
If there are conflicting signals or unclear context, REJECT."""

# ---------------------------------------------------------------------------
# Payload Builder
# ---------------------------------------------------------------------------


def build_signal_payload(
    signal: Signal,
    df_10: pd.DataFrame,
    indicator_context: IndicatorContext,
) -> SignalPayload:
    """Build a structured SignalPayload from a detected signal and recent price data.

    Args:
        signal: The detected trading signal.
        df_10: DataFrame of the last 10 OHLCV bars (for market context).
        indicator_context: Snapshot of indicator values at signal time.

    Returns:
        A validated SignalPayload ready to send to Gemini.
    """
    # Build trigger bar from the last row of df_10
    last = df_10.iloc[-1]
    trigger_bar = TriggerBar(
        timestamp=last.name if hasattr(last, "name") else last["timestamp"],
        open=float(last["open"]),
        high=float(last["high"]),
        low=float(last["low"]),
        close=float(last["close"]),
        volume=int(last["volume"]),
    )

    # Build recent bars list
    recent_bars = []
    for _, row in df_10.iterrows():
        ts = row.name if hasattr(row, "name") else row["timestamp"]
        recent_bars.append(
            OHLCVBar(
                timestamp=ts,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(row["volume"]),
            )
        )

    return SignalPayload(
        signal_type=signal.signal_type.value,
        symbol=signal.symbol,
        trigger_bar=trigger_bar,
        indicator_context=indicator_context,
        recent_bars=recent_bars,
    )