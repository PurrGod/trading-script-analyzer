"""Gemini AI evaluator — sends signal context to the Gemini API.

Implements rate limiting, caching, exponential backoff retry logic,
and structured response parsing for trade regime evaluation.

Uses google-genai v2 SDK with:
- response_mime_type="application/json" for guaranteed JSON output
- response_schema=TradeEvaluationResponse for Pydantic-based enforcement
- Async client for non-blocking evaluation
"""

import asyncio
import hashlib
import json
import random
import time
from typing import Optional

import pandas as pd
from google import genai
from google.genai import types

from src.ai.models import IndicatorContext, SignalPayload, TradeEvaluationResponse
from src.ai.prompts import SYSTEM_INSTRUCTION, build_signal_payload
from src.config import settings
from src.engine.types import Signal
from src.logging_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_RPM = 15
"""Maximum Gemini API requests per minute (free tier limit)."""

CACHE_TTL_SECONDS = 60
"""Time-to-live for cached evaluation results in seconds."""

MAX_RETRIES = 4
"""Maximum retries on 429 (rate limit) or 5xx server errors."""

INITIAL_RETRY_DELAY = 1.0
"""Base delay in seconds before first retry."""

MAX_RETRY_DELAY = 30.0
"""Maximum delay between retries."""

DEFAULT_MODEL = "gemini-2.0-flash"
"""Default Gemini model — fast and cost-effective for trade evaluation."""

TEMPERATURE = 0.3
"""Low temperature for consistent, deterministic evaluations."""

MAX_OUTPUT_TOKENS = 256
"""Sufficient for the structured JSON response (~100-200 tokens)."""


# ---------------------------------------------------------------------------
# GeminiEvaluator
# ---------------------------------------------------------------------------


class GeminiEvaluator:
    """Evaluates trade signals using the Gemini LLM API.

    Features:
    - Rate limiting via asyncio.Semaphore (MAX_RPM requests/minute).
    - Response caching with CACHE_TTL_SECONDS TTL via SHA-256 payload hashing.
    - Exponential backoff with jitter on 429 / 5xx responses.
    - Structured output via response_mime_type="application/json" + Pydantic schema.

    Usage::

        evaluator = GeminiEvaluator()
        result = await evaluator.evaluate(signal, recent_bars_df)
        print(result.trade_recommendation)  # "CONFIRM" or "REJECT"
    """

    def __init__(self, model: str = DEFAULT_MODEL):
        self._model = model
        self._semaphore = asyncio.Semaphore(MAX_RPM)
        self._cache: dict[str, tuple[float, TradeEvaluationResponse]] = {}
        self._client: Optional[genai.Client] = None

    # ------------------------------------------------------------------
    # Lazy client init
    # ------------------------------------------------------------------

    def _get_client(self) -> genai.Client:
        """Get or create the google-genai client.

        Lazy-initialized so the class can be imported without a valid
        API key (useful for tests and import-time checks).
        """
        if self._client is None:
            self._client = genai.Client(api_key=settings.gemini_api_key)
        return self._client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def evaluate(
        self,
        signal: Signal,
        recent_bars: pd.DataFrame,
    ) -> TradeEvaluationResponse:
        """Evaluate a trading signal using Gemini.

        Args:
            signal: The detected trading signal (from SignalDetector).
            recent_bars: DataFrame of the last 10 OHLCV bars.
                Must have columns: open, high, low, close, volume.

        Returns:
            A TradeEvaluationResponse with confidence, regime, risks,
            and recommendation (CONFIRM / REJECT).
        """
        # Build IndicatorContext from signal's snapshot
        indicator_context = self._build_indicator_context(signal)

        # Build the structured payload
        payload = build_signal_payload(signal, recent_bars, indicator_context)

        # Check cache
        cache_key = self._make_cache_key(payload)
        if cached := self._cache.get(cache_key):
            cached_at, result = cached
            if time.time() - cached_at < CACHE_TTL_SECONDS:
                logger.debug("evaluator_cache_hit", cache_key=cache_key[:16])
                return result

        # Rate-limited API call with retry
        async with self._semaphore:
            try:
                result = await self._call_with_retry(payload)
            except Exception:
                logger.exception("evaluator_gemini_failed")
                # Fallback: conservative rejection
                result = TradeEvaluationResponse(
                    confidence_score=0,
                    regime_type="Unknown",
                    key_risks=["API evaluation failed"],
                    trade_recommendation="REJECT",
                )

        # Cache result
        self._cache[cache_key] = (time.time(), result)
        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_indicator_context(self, signal: Signal) -> IndicatorContext:
        """Extract indicator values from a Signal's snapshot dict.

        The snapshot is populated by the SignalDetector at signal creation
        time and contains the indicator values at the trigger bar.

        Args:
            signal: The Signal with indicator_snapshot populated.

        Returns:
            An IndicatorContext Pydantic model.
        """
        snap = signal.indicator_snapshot

        # Compute bb_width_factor if we have BB values
        bb_width_factor = 1.0
        bb_upper = snap.get("bb_upper")
        bb_mid = snap.get("bb_mid")
        bb_lower = snap.get("bb_lower")
        if bb_upper is not None and bb_mid is not None and bb_lower is not None and bb_mid != 0:
            bb_width = (bb_upper - bb_lower) / bb_mid
            # bb_width_factor represents the current BB width relative to
            # itself — we use 1.0 as baseline. The detector passed
            # squeeze_release, so factor > 1.15 typically.
            bb_width_factor = max(bb_width / 0.03, 1.0) if bb_width > 0 else 1.0

        return IndicatorContext(
            rsi=float(snap.get("rsi", 50.0) or 0),
            distance_to_poc=float(snap.get("distance_to_poc", 0.0) or 0),
            bb_width_factor=round(bb_width_factor, 4),
            ema_9=float(snap.get("ema_9", 0.0) or 0),
            sma_50=float(snap.get("sma_50", 0.0) or 0),
            bb_upper=float(bb_upper or 0.0),
            bb_mid=float(bb_mid or 0.0),
            bb_lower=float(bb_lower or 0.0),
        )

    def _make_cache_key(self, payload: SignalPayload) -> str:
        """Create a deterministic SHA-256 cache key from the payload.

        Args:
            payload: The SignalPayload to hash.

        Returns:
            Hex-encoded SHA-256 digest.
        """
        raw = payload.model_dump_json()
        return hashlib.sha256(raw.encode()).hexdigest()

    # ------------------------------------------------------------------
    # API call with retry
    # ------------------------------------------------------------------

    async def _call_with_retry(self, payload: SignalPayload) -> TradeEvaluationResponse:
        """Call Gemini API with exponential backoff on 429/5xx responses.

        Retry schedule: 1s → 2s → 4s → 8s (with ±25% jitter).
        Gives up after MAX_RETRIES failures.

        Args:
            payload: The structured SignalPayload to send.

        Returns:
            A validated TradeEvaluationResponse.

        Raises:
            RuntimeError: If all retries are exhausted.
        """
        client = self._get_client()

        # Build the user message from the payload
        user_message = self._format_user_message(payload)

        # Build the config with system instruction and structured output
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=TradeEvaluationResponse,
            temperature=TEMPERATURE,
            max_output_tokens=MAX_OUTPUT_TOKENS,
        )

        last_error: Optional[Exception] = None
        delay = INITIAL_RETRY_DELAY

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                response = await client.aio.models.generate_content(
                    model=self._model,
                    contents=user_message,
                    config=config,
                )

                # Parse the JSON response into our Pydantic model
                text = response.text
                if not text:
                    raise ValueError("Empty response from Gemini")

                result = TradeEvaluationResponse.model_validate_json(text)

                logger.info(
                    "evaluator_gemini_success",
                    signal_type=payload.signal_type,
                    symbol=payload.symbol,
                    confidence=result.confidence_score,
                    recommendation=result.trade_recommendation,
                    regime=result.regime_type,
                    attempt=attempt,
                )

                return result

            except Exception as e:
                last_error = e
                retryable = self._is_retryable(e)

                if not retryable:
                    logger.error("evaluator_non_retryable_error", error=str(e))
                    raise

                if attempt == MAX_RETRIES:
                    logger.error(
                        "evaluator_max_retries_exhausted",
                        attempts=MAX_RETRIES,
                        error=str(e),
                    )
                    raise RuntimeError(
                        f"Gemini API call failed after {MAX_RETRIES} attempts"
                    ) from last_error

                # Exponential backoff with jitter
                jitter = random.uniform(0.75, 1.25)
                wait = min(delay * jitter, MAX_RETRY_DELAY)
                logger.warning(
                    "evaluator_retrying",
                    attempt=attempt,
                    next_delay=round(wait, 2),
                    error=str(e),
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, MAX_RETRY_DELAY)

        # Should never reach here, but just in case
        raise RuntimeError("Unexpected: exhausted retries without raising") from last_error

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_user_message(payload: SignalPayload) -> str:
        """Format the payload as a human-readable string for Gemini.

        While we could send JSON directly, a natural-language message
        with the JSON embedded gives better results with LLMs.

        Args:
            payload: The SignalPayload to format.

        Returns:
            A string message for the Gemini contents parameter.
        """
        tb = payload.trigger_bar
        ic = payload.indicator_context

        lines = [
            f"Signal: {payload.signal_type} on {payload.symbol}",
            f"",
            f"Trigger Bar:",
            f"  Timestamp: {tb.timestamp.isoformat()}",
            f"  Open: {tb.open:.2f}  High: {tb.high:.2f}  Low: {tb.low:.2f}  Close: {tb.close:.2f}",
            f"  Volume: {tb.volume:,}",
            f"",
            f"Indicator Context:",
            f"  RSI(14): {ic.rsi:.1f}",
            f"  EMA(9): {ic.ema_9:.2f}  SMA(50): {ic.sma_50:.2f}",
            f"  BB Upper: {ic.bb_upper:.2f}  BB Mid: {ic.bb_mid:.2f}  BB Lower: {ic.bb_lower:.2f}",
            f"  Distance to POC: {ic.distance_to_poc:.2f}",
            f"  BB Width Factor: {ic.bb_width_factor:.4f}",
            f"",
            f"Recent 10-Bar Price Action:",
        ]

        for bar in payload.recent_bars:
            direction = "▲" if bar.close > bar.open else "▼"
            lines.append(
                f"  {bar.timestamp.strftime('%H:%M')} {direction} "
                f"O:{bar.open:.2f} H:{bar.high:.2f} L:{bar.low:.2f} C:{bar.close:.2f} "
                f"V:{bar.volume:,}"
            )

        return "\n".join(lines)

    @staticmethod
    def _is_retryable(error: Exception) -> bool:
        """Check if an error is retryable (rate limit or server error).

        Args:
            error: The exception from the API call.

        Returns:
            True if we should retry, False if the error is permanent.
        """
        error_str = str(error).lower()

        # Rate limit: 429 Too Many Requests
        if "429" in error_str or "rate" in error_str or "quota" in error_str:
            return True

        # Server errors: 5xx
        if any(code in error_str for code in ["500", "502", "503", "504"]):
            return True

        # Transient network issues
        if "timeout" in error_str or "connection" in error_str:
            return True

        # Everything else (4xx, validation errors) is non-retryable
        return False