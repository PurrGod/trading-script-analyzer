"""Pure vectorized indicator functions for ScalpMasterV3.

All functions are stateless: they take numpy arrays as input and return
numpy arrays as output. Designed for fast, testable, vectorized computation.

Implemented from scratch using numpy — no external TA library dependency.
"""

import numpy as np

# ---------------------------------------------------------------------------
# Moving Averages
# ---------------------------------------------------------------------------


def calc_ema(series: np.ndarray, period: int) -> np.ndarray:
    """Exponential Moving Average.

    Uses the standard EMA formula:
        EMA_t = alpha * price_t + (1 - alpha) * EMA_{t-1}
        where alpha = 2 / (period + 1)

    Seeded with SMA for the first `period` values.

    Args:
        series: 1-D array of price values.
        period: EMA lookback period.

    Returns:
        Array of EMA values. First (period - 1) values are NaN.
    """
    series = np.asarray(series, dtype=np.float64)
    n = len(series)

    if n < period:
        return np.full(n, np.nan)

    alpha = 2.0 / (period + 1.0)
    result = np.full(n, np.nan)

    # Seed with SMA of first `period` values
    sma_init = np.mean(series[:period])
    result[period - 1] = sma_init

    # Recursive EMA
    for i in range(period, n):
        result[i] = alpha * series[i] + (1.0 - alpha) * result[i - 1]

    return result


def calc_sma(series: np.ndarray, period: int) -> np.ndarray:
    """Simple Moving Average.

    Args:
        series: 1-D array of price values.
        period: SMA lookback period.

    Returns:
        Array of SMA values. First (period - 1) values are NaN.
    """
    series = np.asarray(series, dtype=np.float64)
    n = len(series)

    if n < period:
        return np.full(n, np.nan)

    result = np.full(n, np.nan)
    cumsum = np.cumsum(np.insert(series, 0, 0.0))
    result[period - 1 :] = (cumsum[period:] - cumsum[:-period]) / period

    return result


# ---------------------------------------------------------------------------
# Oscillators
# ---------------------------------------------------------------------------


def calc_rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
    """Relative Strength Index with Wilder's smoothing.

    RSI = 100 - 100 / (1 + RS)
    RS = average_gain / average_loss

    Uses Wilder's smoothing (exponential moving average of gains/losses)
    rather than a simple average.

    Args:
        close: 1-D array of closing prices.
        period: RSI lookback period (default 14).

    Returns:
        Array of RSI values (0-100). First `period` values are NaN.
    """
    close = np.asarray(close, dtype=np.float64)
    n = len(close)

    if n < period + 1:
        return np.full(n, np.nan)

    # Price changes
    delta = np.diff(close)
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)

    result = np.full(n, np.nan)

    # Initial average gain/loss (simple average of first `period` changes)
    avg_gain = np.mean(gain[:period])
    avg_loss = np.mean(loss[:period])

    # First RSI value after the warm-up period
    if avg_loss == 0:
        result[period] = 100.0
    else:
        rs = avg_gain / avg_loss
        result[period] = 100.0 - 100.0 / (1.0 + rs)

    # Wilder's smoothing for subsequent values
    for i in range(period + 1, n):
        idx = i - 1  # gain/loss index (offset by 1 from delta)
        avg_gain = (avg_gain * (period - 1) + gain[idx]) / period
        avg_loss = (avg_loss * (period - 1) + loss[idx]) / period

        if avg_loss == 0:
            result[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            result[i] = 100.0 - 100.0 / (1.0 + rs)

    return result


# ---------------------------------------------------------------------------
# Bollinger Bands
# ---------------------------------------------------------------------------


def calc_bollinger_bands(
    close: np.ndarray,
    period: int = 20,
    num_std: float = 2.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Bollinger Bands.

    Mid band = SMA(close, period)
    Upper band = Mid + num_std * rolling_std(close, period)
    Lower band = Mid - num_std * rolling_std(close, period)

    Uses population std (ddof=0) to match most trading platforms.

    Args:
        close: 1-D array of closing prices.
        period: SMA period for the middle band (default 20).
        num_std: Number of standard deviations for upper/lower bands
                 (default 2.0).

    Returns:
        Tuple of (upper, mid, lower) arrays. First (period - 1) values
        are NaN.
    """
    close = np.asarray(close, dtype=np.float64)
    n = len(close)

    mid = calc_sma(close, period)

    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)

    for i in range(period - 1, n):
        window = close[i - period + 1 : i + 1]
        std = np.std(window, ddof=0)
        upper[i] = mid[i] + num_std * std
        lower[i] = mid[i] - num_std * std

    return upper, mid, lower


def calc_bb_width(
    upper: np.ndarray,
    lower: np.ndarray,
    mid: np.ndarray,
) -> np.ndarray:
    """Bollinger Band Width = (upper - lower) / mid.

    Args:
        upper: Upper band values.
        lower: Lower band values.
        mid: Middle band (SMA) values.

    Returns:
        Array of BB width values. NaN where any input is NaN.
    """
    upper = np.asarray(upper, dtype=np.float64)
    lower = np.asarray(lower, dtype=np.float64)
    mid = np.asarray(mid, dtype=np.float64)

    result = np.full(len(upper), np.nan)
    mask = ~np.isnan(upper) & ~np.isnan(lower) & ~np.isnan(mid) & (mid != 0)
    result[mask] = (upper[mask] - lower[mask]) / mid[mask]

    return result


def detect_squeeze_release(
    bb_width: np.ndarray,
    lookback: int = 20,
    factor: float = 1.15,
) -> np.ndarray:
    """Detect Bollinger Band squeeze releases.

    A squeeze releases when the current BB Width exceeds the minimum
    BB Width over the last `lookback` periods multiplied by `factor`.

    Formula:
        BB_width > min(BB_width_{last N}) * factor

    Args:
        bb_width: Array of BB width values.
        lookback: Rolling window for minimum calculation (default 20).
        factor: Expansion factor threshold (default 1.15).

    Returns:
        Boolean array: True where squeeze has released. First
        (lookback + 1) values are False.
    """
    bb_width = np.asarray(bb_width, dtype=np.float64)
    n = len(bb_width)
    result = np.full(n, False)

    if n <= lookback:
        return result

    for i in range(lookback, n):
        window = bb_width[i - lookback : i]
        if np.isnan(window).all():
            continue
        # Rolling minimum of the last `lookback` values (excluding current)
        rolling_min = np.nanmin(window)
        if np.isnan(rolling_min):
            continue
        if rolling_min == 0:
            continue
        result[i] = bb_width[i] > rolling_min * factor

    return result


# ---------------------------------------------------------------------------
# Volume
# ---------------------------------------------------------------------------


def calc_volume_ma(volume: np.ndarray, period: int = 20) -> np.ndarray:
    """Simple Moving Average of volume.

    Args:
        volume: 1-D array of volume values.
        period: Lookback period (default 20).

    Returns:
        Array of volume MA values. First (period - 1) values are NaN.
    """
    return calc_sma(volume, period)


def is_high_volume(
    volume: np.ndarray,
    vol_ma: np.ndarray,
    factor: float = 1.2,
) -> np.ndarray:
    """Detect bars where volume exceeds the moving average by a factor.

    Args:
        volume: Current volume values.
        vol_ma: Volume moving average values.
        factor: Multiplier threshold (default 1.2).

    Returns:
        Boolean array: True where Volume > factor * Vol_MA and both are valid.
    """
    volume = np.asarray(volume, dtype=np.float64)
    vol_ma = np.asarray(vol_ma, dtype=np.float64)

    mask = ~np.isnan(volume) & ~np.isnan(vol_ma) & (vol_ma > 0)
    result = np.full(len(volume), False)
    result[mask] = volume[mask] > vol_ma[mask] * factor

    return result


# ---------------------------------------------------------------------------
# Bar Color
# ---------------------------------------------------------------------------


def is_green_bar(open_: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Identify green (bullish) bars: Close > Open.

    Args:
        open_: Array of open prices.
        close: Array of close prices.

    Returns:
        Boolean array: True for green bars.
    """
    open_ = np.asarray(open_, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    return close > open_


def is_red_bar(open_: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Identify red (bearish) bars: Close < Open.

    Args:
        open_: Array of open prices.
        close: Array of close prices.

    Returns:
        Boolean array: True for red bars.
    """
    open_ = np.asarray(open_, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    return close < open_


# ---------------------------------------------------------------------------
# Average True Range
# ---------------------------------------------------------------------------


def calc_atr(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int = 14,
) -> np.ndarray:
    """Average True Range with Wilder's smoothing.

    True Range = max(high - low, |high - prev_close|, |low - prev_close|)

    Args:
        high: Array of high prices.
        low: Array of low prices.
        close: Array of close prices.
        period: ATR lookback period (default 14).

    Returns:
        Array of ATR values. First `period` values are NaN.
    """
    high = np.asarray(high, dtype=np.float64)
    low = np.asarray(low, dtype=np.float64)
    close = np.asarray(close, dtype=np.float64)
    n = len(high)

    if n < period + 1:
        return np.full(n, np.nan)

    # True Range
    tr = np.full(n, np.nan)
    tr[0] = high[0] - low[0]  # First bar: just H - L
    for i in range(1, n):
        tr[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        )

    # Wilder's ATR smoothing
    result = np.full(n, np.nan)
    result[period] = np.mean(tr[1 : period + 1])  # Initial: simple average of first `period` TR

    for i in range(period + 1, n):
        result[i] = (result[i - 1] * (period - 1) + tr[i]) / period

    return result