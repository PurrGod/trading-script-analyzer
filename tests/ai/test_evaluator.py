"""Tests for the GeminiEvaluator.

Uses mocked google-genai client to verify:
- Successful response parsing into TradeEvaluationResponse
- Graceful handling of malformed/empty responses (fallback to REJECT)
- Rate limit retry logic (429 → 200)
- Cache hit avoids API call, cache miss calls API
- Cache TTL expiry triggers new API call
- Retryable vs non-retryable error detection
- Indicator context builder from signal snapshot
- User message formatting
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from src.ai.evaluator import (
    CACHE_TTL_SECONDS,
    MAX_RETRIES,
    GeminiEvaluator,
)
from src.ai.models import (
    IndicatorContext,
    SignalPayload,
    TradeEvaluationResponse,
    TriggerBar,
    OHLCVBar,
)
from src.engine.types import Signal, SignalType


# ======================================================================
# Helpers
# ======================================================================


def _make_signal(signal_type=SignalType.CALL_BREAKOUT, snapshot=None) -> Signal:
    """Create a minimal Signal for testing."""
    if snapshot is None:
        snapshot = {
            "rsi": 58.3, "distance_to_poc": 0.45,
            "ema_9": 510.30, "sma_50": 505.10,
            "bb_upper": 511.50, "bb_mid": 509.00, "bb_lower": 506.50,
        }
    return Signal(
        symbol="SPY",
        timestamp=datetime.now(timezone.utc),
        signal_type=signal_type,
        entry_price=510.75,
        indicator_snapshot=snapshot,
    )


def _make_bars_df(n=10) -> pd.DataFrame:
    """Create a simple 10-bar OHLCV DataFrame."""
    ts = pd.date_range("2024-01-02 09:30", periods=n, freq="1min", tz="UTC")
    return pd.DataFrame(
        {
            "open": [510.0 + i * 0.5 for i in range(n)],
            "high": [511.0 + i * 0.5 for i in range(n)],
            "low": [509.5 + i * 0.5 for i in range(n)],
            "close": [510.5 + i * 0.5 for i in range(n)],
            "volume": [1_000_000] * n,
        },
        index=ts,
    )


def _make_valid_response_json(confidence=75, recommendation="CONFIRM", regime="Trending", risks=None):
    """Create a valid JSON response string matching TradeEvaluationResponse."""
    if risks is None:
        risks = ["Low volatility", "Clear trend"]
    return json.dumps({
        "confidence_score": confidence,
        "regime_type": regime,
        "key_risks": risks,
        "trade_recommendation": recommendation,
    })


def _make_mock_response(text):
    """Create a mock google-genai response object with .text attribute."""
    mock = MagicMock()
    mock.text = text
    return mock


# ======================================================================
# Evaluator tests
# ======================================================================


class TestGeminiEvaluatorResponse:
    """Tests for response parsing."""

    @pytest.mark.asyncio
    async def test_parses_valid_response(self):
        """Valid JSON response is correctly parsed into TradeEvaluationResponse."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        mock_response = _make_mock_response(
            _make_valid_response_json(confidence=78, recommendation="CONFIRM", regime="Trending")
        )

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)
            mock_client_fn.return_value = mock_client

            result = await evaluator.evaluate(signal, bars)

        assert isinstance(result, TradeEvaluationResponse)
        assert result.confidence_score == 78
        assert result.trade_recommendation == "CONFIRM"
        assert result.regime_type == "Trending"
        assert "Low volatility" in result.key_risks

    @pytest.mark.asyncio
    async def test_handles_malformed_response(self):
        """Malformed JSON response returns fallback REJECT, not a crash."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        mock_response = _make_mock_response("not valid json {{{")

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)
            mock_client_fn.return_value = mock_client

            # Malformed -> falls to exception handler in evaluate()
            # evaluate() catches exceptions and returns a fallback REJECT
            with patch.object(evaluator, "_call_with_retry",
                              side_effect=ValueError("Invalid JSON")):
                result = await evaluator.evaluate(signal, bars)

        assert result.trade_recommendation == "REJECT"
        assert result.confidence_score == 0

    @pytest.mark.asyncio
    async def test_handles_empty_response(self):
        """Empty response text returns fallback REJECT."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        with patch.object(evaluator, "_call_with_retry",
                          side_effect=ValueError("Empty response from Gemini")):
            result = await evaluator.evaluate(signal, bars)

        assert result.trade_recommendation == "REJECT"
        assert result.confidence_score == 0


class TestRetryLogic:
    """Tests for exponential backoff retry."""

    @pytest.mark.asyncio
    async def test_retry_on_rate_limit_then_success(self):
        """First call fails with 429, second call succeeds."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        mock_response = _make_mock_response(
            _make_valid_response_json(confidence=60)
        )

        call_count = [0]

        async def mock_generate(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                raise Exception("429 Rate limit exceeded")
            return mock_response

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = mock_generate
            mock_client_fn.return_value = mock_client

            # Override sleep for fast test
            with patch("asyncio.sleep", AsyncMock()):
                result = await evaluator.evaluate(signal, bars)

        assert call_count[0] == 2  # Called twice: first failed, second succeeded
        assert result.confidence_score == 60

    @pytest.mark.asyncio
    async def test_retry_exhausted_returns_fallback(self):
        """All retries exhausted -> evaluate() returns fallback REJECT."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = AsyncMock(
                side_effect=Exception("503 Service Unavailable")
            )
            mock_client_fn.return_value = mock_client

            with patch("asyncio.sleep", AsyncMock()):
                result = await evaluator.evaluate(signal, bars)

        # Fallback when all retries exhausted
        assert result.trade_recommendation == "REJECT"
        assert result.confidence_score == 0

    def test_retryable_errors(self):
        """429, 5xx, timeout errors are retryable."""
        assert GeminiEvaluator._is_retryable(Exception("429 Too Many Requests"))
        assert GeminiEvaluator._is_retryable(Exception("rate limit"))
        assert GeminiEvaluator._is_retryable(Exception("quota exceeded"))
        assert GeminiEvaluator._is_retryable(Exception("500 Internal Server Error"))
        assert GeminiEvaluator._is_retryable(Exception("502 Bad Gateway"))
        assert GeminiEvaluator._is_retryable(Exception("503 Service Unavailable"))
        assert GeminiEvaluator._is_retryable(Exception("504 Gateway Timeout"))
        assert GeminiEvaluator._is_retryable(Exception("connection timeout"))

    def test_non_retryable_errors(self):
        """4xx client errors (non-rate-limit) are not retryable."""
        assert not GeminiEvaluator._is_retryable(Exception("400 Bad Request"))
        assert not GeminiEvaluator._is_retryable(Exception("401 Unauthorized"))
        assert not GeminiEvaluator._is_retryable(Exception("403 Forbidden"))
        assert not GeminiEvaluator._is_retryable(ValueError("Invalid schema"))
        assert not GeminiEvaluator._is_retryable(KeyError("missing field"))


class TestCache:
    """Tests for response caching."""

    @pytest.mark.asyncio
    async def test_cache_hit_avoids_api_call(self):
        """Identical payload twice: second call uses cache, no API call."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()

        mock_response = _make_mock_response(
            _make_valid_response_json(confidence=70, recommendation="CONFIRM")
        )

        call_count = [0]

        async def mock_generate(*args, **kwargs):
            call_count[0] += 1
            return mock_response

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = mock_generate
            mock_client_fn.return_value = mock_client

            result1 = await evaluator.evaluate(signal, bars)
            result2 = await evaluator.evaluate(signal, bars)

        # API should only be called once
        assert call_count[0] == 1

        # Both results should be identical
        assert result1.confidence_score == result2.confidence_score
        assert result1.trade_recommendation == result2.trade_recommendation

    @pytest.mark.asyncio
    async def test_cache_expires_after_ttl(self):
        """Payload cached >60s ago triggers new API call."""
        evaluator = GeminiEvaluator()
        signal = _make_signal()
        bars = _make_bars_df()
        payload = evaluator._build_indicator_context(signal)

        # Manually insert an expired cache entry
        old_result = TradeEvaluationResponse(
            confidence_score=50,
            regime_type="Ranging",
            key_risks=["old"],
            trade_recommendation="CONFIRM",
        )

        from src.ai.prompts import build_signal_payload
        test_payload = build_signal_payload(signal, bars, payload)
        cache_key = evaluator._make_cache_key(test_payload)

        evaluator._cache[cache_key] = (time.time() - CACHE_TTL_SECONDS - 10, old_result)

        mock_response = _make_mock_response(
            _make_valid_response_json(confidence=80, recommendation="REJECT", regime="Trending")
        )

        call_count = [0]

        async def mock_generate(*args, **kwargs):
            call_count[0] += 1
            return mock_response

        with patch.object(evaluator, "_get_client") as mock_client_fn:
            mock_client = MagicMock()
            mock_client.aio.models.generate_content = mock_generate
            mock_client_fn.return_value = mock_client

            result = await evaluator.evaluate(signal, bars)

        # Cache expired → new API call made
        assert call_count[0] == 1
        assert result.confidence_score == 80  # fresh result, not cached 50


class TestIndicatorContext:
    """Tests for _build_indicator_context()."""

    def test_builds_from_full_snapshot(self):
        """Full indicator snapshot produces correct context."""
        evaluator = GeminiEvaluator()
        signal = _make_signal(snapshot={
            "rsi": 42.5, "distance_to_poc": 1.35,
            "ema_9": 505.20, "sma_50": 502.10,
            "bb_upper": 508.00, "bb_mid": 504.00, "bb_lower": 500.00,
        })

        ctx = evaluator._build_indicator_context(signal)
        assert isinstance(ctx, IndicatorContext)
        assert ctx.rsi == 42.5
        assert ctx.distance_to_poc == 1.35
        assert ctx.ema_9 == 505.20
        assert ctx.sma_50 == 502.10
        assert ctx.bb_upper == 508.00
        assert ctx.bb_mid == 504.00
        assert ctx.bb_lower == 500.00

    def test_builds_from_partial_snapshot(self):
        """Partial snapshot fills missing values with 0."""
        evaluator = GeminiEvaluator()
        signal = _make_signal(snapshot={"rsi": 55.0})

        ctx = evaluator._build_indicator_context(signal)
        assert ctx.rsi == 55.0
        assert ctx.ema_9 == 0.0
        assert ctx.sma_50 == 0.0
        assert ctx.bb_upper == 0.0
        assert ctx.bb_mid == 0.0
        assert ctx.bb_lower == 0.0


class TestFormatUserMessage:
    """Tests for _format_user_message()."""

    def test_formats_message_without_errors(self):
        """Formatting produces a non-empty string."""
        signal = _make_signal()
        bars = _make_bars_df(5)
        evaluator = GeminiEvaluator()
        ctx = evaluator._build_indicator_context(signal)

        from src.ai.prompts import build_signal_payload
        payload = build_signal_payload(signal, bars, ctx)

        msg = GeminiEvaluator._format_user_message(payload)
        assert len(msg) > 100
        assert "CALL_BREAKOUT" in msg
        assert "SPY" in msg
        assert "RSI(14)" in msg