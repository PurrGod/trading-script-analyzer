"""Signal detector — evaluates indicator data and fires trading signals.

Consumes a 100-bar OHLCV DataFrame, computes all ScalpMasterV3 indicators,
and checks the four signal rules:

    Regime 1 — Mean Reversion / Rubber Band Fades:
      CALL_FADE:  Low <= BB_lower, RSI < 35, HighVol, GreenBar
      PUT_FADE:   High >= BB_upper, RSI > 65, HighVol, RedBar, |Close - POC| < 2.00

    Regime 2 — Momentum Breakouts / Squeeze Rides:
      CALL_BREAKOUT:  Close > EMA_9, Close > BB_mid, 52 <= RSI <= 72,
                      HighVol, GreenBar, SqueezeRelease
      PUT_BREAKOUT:   Close < EMA_9, Close < BB_mid, 28 <= RSI <= 48,
                      HighVol, RedBar, SqueezeRelease
"""

from typing import List

import numpy as np
import pandas as pd

from src.engine.indicators import (
    calc_atr,
    calc_bollinger_bands,
    calc_bb_width,
    calc_ema,
    calc_rsi,
    calc_sma,
    calc_volume_ma,
    detect_squeeze_release,
    is_green_bar,
    is_high_volume,
    is_red_bar,
)
from src.engine.poc import calc_dynamic_poc, DEFAULT_BIN_SIZE
from src.engine.types import Signal, SignalType
from src.logging_config import get_logger

logger = get_logger(__name__)

# Indicator parameters (from ScalpMasterV3 spec)
EMA_PERIOD = 9
SMA_PERIOD = 50
BB_PERIOD = 20
BB_STD = 2.0
RSI_PERIOD = 14
VOL_MA_PERIOD = 20
HIGH_VOL_FACTOR = 1.2
BB_WIDTH_LOOKBACK = 20
SQUEEZE_FACTOR = 1.15
POC_DISTANCE_THRESHOLD = 2.00
RSI_FADE_LOWER = 35
RSI_FADE_UPPER = 65
RSI_BREAKOUT_CALL_MIN = 52
RSI_BREAKOUT_CALL_MAX = 72
RSI_BREAKOUT_PUT_MIN = 28
RSI_BREAKOUT_PUT_MAX = 48
ATR_PERIOD = 14


class SignalDetector:
    """Detects ScalpMasterV3 trading signals from OHLCV data.

    Pure business logic — no I/O, no mutable state.
    Consumes a DataFrame, returns a list of Signal objects.
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def evaluate(self, df: pd.DataFrame, symbol: str) -> List[Signal]:
        """Run all four signal rules against an OHLCV DataFrame.

        The DataFrame must have columns: timestamp, open, high, low, close, volume.
        At least 100 bars are required for full indicator calculation.

        Args:
            df: DataFrame with OHLCV columns. Index should be timestamps.
            symbol: Ticker symbol for the signals (e.g., 'SPY').

        Returns:
            List of triggered Signal objects (may be empty).
            Multiple signals can fire simultaneously on the same bar.
        """
        if len(df) < 100:
            logger.warning(
                "detector_insufficient_bars",
                symbol=symbol,
                bars=len(df),
                required=100,
            )
            return []

        signals: List[Signal] = []

        # Extract numpy arrays for indicator computation
        open_ = df["open"].values
        high = df["high"].values
        low = df["low"].values
        close = df["close"].values
        volume = df["volume"].values

        # Compute all indicators
        indicators = self._compute_indicators(open_, high, low, close, volume, df)

        # Check latest bar index
        latest = -1  # last bar

        # Regime 1: Mean Reversion / Rubber Band Fades
        self._check_call_fade(signals, indicators, latest, df, symbol)
        self._check_put_fade(signals, indicators, latest, df, symbol)

        # Regime 2: Momentum Breakouts / Squeeze Rides
        self._check_call_breakout(signals, indicators, latest, df, symbol)
        self._check_put_breakout(signals, indicators, latest, df, symbol)

        if signals:
            logger.info(
                "signals_detected",
                symbol=symbol,
                count=len(signals),
                types=[s.signal_type.value for s in signals],
            )

        return signals

    # ------------------------------------------------------------------
    # Indicator computation
    # ------------------------------------------------------------------

    def _compute_indicators(
        self,
        open_: np.ndarray,
        high: np.ndarray,
        low: np.ndarray,
        close: np.ndarray,
        volume: np.ndarray,
        df: pd.DataFrame,
    ) -> dict:
        """Compute all indicators needed for signal evaluation.

        Returns a dict keyed by indicator name with the full array
        of values (same length as inputs).

        Args:
            open_, high, low, close, volume: numpy arrays from the DataFrame.
            df: The original DataFrame (needed for POC calculation).

        Returns:
            Dict with keys: ema_9, sma_50, bb_upper, bb_mid, bb_lower,
            bb_width, squeeze_release, rsi, vol_ma, high_vol, green, red,
            poc, atr.
        """
        import numpy as np

        ema_9 = calc_ema(close, EMA_PERIOD)
        sma_50 = calc_sma(close, SMA_PERIOD)
        bb_upper, bb_mid, bb_lower = calc_bollinger_bands(close, BB_PERIOD, BB_STD)
        bb_width = calc_bb_width(bb_upper, bb_lower, bb_mid)
        squeeze_release = detect_squeeze_release(bb_width, BB_WIDTH_LOOKBACK, SQUEEZE_FACTOR)
        rsi = calc_rsi(close, RSI_PERIOD)
        vol_ma = calc_volume_ma(volume, VOL_MA_PERIOD)
        high_vol = is_high_volume(volume, vol_ma, HIGH_VOL_FACTOR)
        green = is_green_bar(open_, close)
        red = is_red_bar(open_, close)
        poc = calc_dynamic_poc(df)
        atr = calc_atr(high, low, close, ATR_PERIOD)

        return {
            "ema_9": ema_9,
            "sma_50": sma_50,
            "bb_upper": bb_upper,
            "bb_mid": bb_mid,
            "bb_lower": bb_lower,
            "bb_width": bb_width,
            "squeeze_release": squeeze_release,
            "rsi": rsi,
            "vol_ma": vol_ma,
            "high_vol": high_vol,
            "green": green,
            "red": red,
            "poc": poc,
            "atr": atr,
        }

    # ------------------------------------------------------------------
    # Regime 1: Mean Reversion / Rubber Band Fades
    # ------------------------------------------------------------------

    def _check_call_fade(
        self,
        signals: List[Signal],
        ind: dict,
        idx: int,
        df: pd.DataFrame,
        symbol: str,
    ) -> None:
        """Call Fade: Low <= BB_lower, RSI < 35, HighVol, GreenBar."""
        if (
            ind["high_vol"][idx]
            and ind["green"][idx]
            and not np.isnan(ind["rsi"][idx])
            and ind["rsi"][idx] < RSI_FADE_LOWER
            and not np.isnan(ind["bb_lower"][idx])
            and df["low"].values[idx] <= ind["bb_lower"][idx]
        ):
            signals.append(
                self._make_signal(
                    df, idx, symbol, SignalType.CALL_FADE, ind
                )
            )

    def _check_put_fade(
        self,
        signals: List[Signal],
        ind: dict,
        idx: int,
        df: pd.DataFrame,
        symbol: str,
    ) -> None:
        """Put Fade: High >= BB_upper, RSI > 65, HighVol, RedBar, |Close - POC| < 2.00."""
        if (
            ind["high_vol"][idx]
            and ind["red"][idx]
            and not np.isnan(ind["rsi"][idx])
            and ind["rsi"][idx] > RSI_FADE_UPPER
            and not np.isnan(ind["bb_upper"][idx])
            and df["high"].values[idx] >= ind["bb_upper"][idx]
            and abs(df["close"].values[idx] - ind["poc"]) < POC_DISTANCE_THRESHOLD
        ):
            signals.append(
                self._make_signal(
                    df, idx, symbol, SignalType.PUT_FADE, ind
                )
            )

    # ------------------------------------------------------------------
    # Regime 2: Momentum Breakouts / Squeeze Rides
    # ------------------------------------------------------------------

    def _check_call_breakout(
        self,
        signals: List[Signal],
        ind: dict,
        idx: int,
        df: pd.DataFrame,
        symbol: str,
    ) -> None:
        """Call Breakout: Close > EMA_9, Close > BB_mid, 52 <= RSI <= 72,
        HighVol, GreenBar, SqueezeRelease."""
        if (
            ind["squeeze_release"][idx]
            and ind["high_vol"][idx]
            and ind["green"][idx]
            and not np.isnan(ind["rsi"][idx])
            and RSI_BREAKOUT_CALL_MIN <= ind["rsi"][idx] <= RSI_BREAKOUT_CALL_MAX
            and not np.isnan(ind["ema_9"][idx])
            and df["close"].values[idx] > ind["ema_9"][idx]
            and not np.isnan(ind["bb_mid"][idx])
            and df["close"].values[idx] > ind["bb_mid"][idx]
        ):
            signals.append(
                self._make_signal(
                    df, idx, symbol, SignalType.CALL_BREAKOUT, ind
                )
            )

    def _check_put_breakout(
        self,
        signals: List[Signal],
        ind: dict,
        idx: int,
        df: pd.DataFrame,
        symbol: str,
    ) -> None:
        """Put Breakout: Close < EMA_9, Close < BB_mid, 28 <= RSI <= 48,
        HighVol, RedBar, SqueezeRelease."""
        if (
            ind["squeeze_release"][idx]
            and ind["high_vol"][idx]
            and ind["red"][idx]
            and not np.isnan(ind["rsi"][idx])
            and RSI_BREAKOUT_PUT_MIN <= ind["rsi"][idx] <= RSI_BREAKOUT_PUT_MAX
            and not np.isnan(ind["ema_9"][idx])
            and df["close"].values[idx] < ind["ema_9"][idx]
            and not np.isnan(ind["bb_mid"][idx])
            and df["close"].values[idx] < ind["bb_mid"][idx]
        ):
            signals.append(
                self._make_signal(
                    df, idx, symbol, SignalType.PUT_BREAKOUT, ind
                )
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        signal_type: SignalType,
        ind: dict,
    ) -> Signal:
        """Build a Signal dataclass from the current bar and indicators.

        Args:
            df: The OHLCV DataFrame.
            idx: Index of the trigger bar.
            symbol: Ticker symbol.
            signal_type: Which signal fired.
            ind: Computed indicator dict.

        Returns:
            A populated Signal dataclass.
        """
        timestamp = df.index[idx]
        # Normalize to a tz-aware pandas Timestamp regardless of whether the
        # index yields a pandas Timestamp or a plain datetime. A plain
        # datetime can already be tz-aware (e.g. live bars), so checking only
        # tzinfo is not enough — always coerce through pd.Timestamp.
        timestamp = pd.Timestamp(timestamp)
        if timestamp.tzinfo is None:
            # Assume naive timestamps are UTC
            timestamp = timestamp.tz_localize("UTC")
        else:
            timestamp = timestamp.tz_convert("UTC")

        entry_price = float(df["close"].values[idx])

        # Build indicator snapshot for debugging and AI context
        snapshot = {
            "ema_9": float(ind["ema_9"][idx]) if not np.isnan(ind["ema_9"][idx]) else None,
            "sma_50": float(ind["sma_50"][idx]) if not np.isnan(ind["sma_50"][idx]) else None,
            "bb_upper": float(ind["bb_upper"][idx]) if not np.isnan(ind["bb_upper"][idx]) else None,
            "bb_mid": float(ind["bb_mid"][idx]) if not np.isnan(ind["bb_mid"][idx]) else None,
            "bb_lower": float(ind["bb_lower"][idx]) if not np.isnan(ind["bb_lower"][idx]) else None,
            "rsi": float(ind["rsi"][idx]) if not np.isnan(ind["rsi"][idx]) else None,
            "poc": float(ind["poc"]),
            "distance_to_poc": round(abs(entry_price - ind["poc"]), 4),
            "atr": float(ind["atr"][idx]) if not np.isnan(ind["atr"][idx]) else None,
            "high_volume": bool(ind["high_vol"][idx]),
            "volume_ratio": (float(df["volume"].values[idx] / ind["vol_ma"][idx])
                             if np.isfinite(ind["vol_ma"][idx]) and ind["vol_ma"][idx] > 0 else None),
        }

        return Signal(
            symbol=symbol,
            timestamp=timestamp.to_pydatetime(),
            signal_type=signal_type,
            entry_price=entry_price,
            indicator_snapshot=snapshot,
        )
