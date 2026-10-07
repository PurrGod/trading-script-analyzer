"""Unit tests for individual indicator functions.

Validates EMA, SMA, RSI, Bollinger Bands, BB Width, squeeze detection,
volume filters, bar color, and ATR against known inputs and expected outputs.
"""

import numpy as np
import pytest

from src.engine.indicators import (
    calc_atr,
    calc_bb_width,
    calc_bollinger_bands,
    calc_ema,
    calc_rsi,
    calc_sma,
    calc_volume_ma,
    detect_squeeze_release,
    is_green_bar,
    is_high_volume,
    is_red_bar,
)


class TestEMA:
    """Tests for calc_ema()."""

    def test_basic_values(self):
        """EMA on a simple series returns expected approximate values."""
        series = np.array([10.0, 12.0, 14.0, 16.0, 18.0], dtype=np.float64)
        ema = calc_ema(series, period=3)

        assert np.isnan(ema[0])
        assert np.isnan(ema[1])
        # Seed = SMA of first 3: (10+12+14)/3 = 12.0
        assert ema[2] == pytest.approx(12.0, abs=0.01)
        # alpha = 2/4 = 0.5
        # ema[3] = 0.5*16 + 0.5*12 = 14
        assert ema[3] == pytest.approx(14.0, abs=0.01)
        # ema[4] = 0.5*18 + 0.5*14 = 16
        assert ema[4] == pytest.approx(16.0, abs=0.01)

    def test_insufficient_data(self):
        """Fewer bars than period returns all NaN."""
        series = np.array([10.0, 12.0])
        ema = calc_ema(series, period=5)
        assert np.all(np.isnan(ema))

    def test_period_1(self):
        """EMA(1) equals the input series (alpha=1)."""
        series = np.array([10.0, 20.0, 30.0, 40.0])
        ema = calc_ema(series, period=1)
        assert ema[0] == pytest.approx(10.0)
        assert ema[1] == pytest.approx(20.0)
        assert ema[2] == pytest.approx(30.0)
        assert ema[3] == pytest.approx(40.0)


class TestSMA:
    """Tests for calc_sma()."""

    def test_basic_values(self):
        """3-period SMA: [10,20,30,40,50] -> [nan, nan, 20, 30, 40]."""
        series = np.array([10.0, 20.0, 30.0, 40.0, 50.0])
        sma = calc_sma(series, period=3)

        assert np.isnan(sma[0])
        assert np.isnan(sma[1])
        assert sma[2] == pytest.approx(20.0)  # (10+20+30)/3
        assert sma[3] == pytest.approx(30.0)  # (20+30+40)/3
        assert sma[4] == pytest.approx(40.0)  # (30+40+50)/3

    def test_insufficient_data(self):
        """Fewer bars than period returns all NaN."""
        series = np.array([10.0, 20.0])
        sma = calc_sma(series, period=3)
        assert np.all(np.isnan(sma))


class TestRSI:
    """Tests for calc_rsi()."""

    def test_all_gains(self):
        """Steady uptrend: all gains, no losses -> RSI reaches 100."""
        close = np.linspace(100, 200, 30)
        rsi = calc_rsi(close, period=14)
        # First `period` (14) values are NaN: indices 0-13
        assert np.isnan(rsi[13])
        assert not np.isnan(rsi[14])
        assert rsi[-1] == pytest.approx(100.0, abs=1.0)

    def test_all_losses(self):
        """Steady downtrend: all losses, no gains -> RSI reaches 0."""
        close = np.linspace(200, 100, 30)
        rsi = calc_rsi(close, period=14)
        assert np.isnan(rsi[13])
        assert not np.isnan(rsi[14])
        assert rsi[-1] == pytest.approx(0.0, abs=1.0)

    def test_alternating(self):
        """Alternating up/down -> RSI hovers around 50."""
        close = np.array([100.0])
        for i in range(1, 50):
            close = np.append(close, close[-1] + (2.0 if i % 2 == 0 else -2.0))
        rsi = calc_rsi(close, period=14)
        assert 40.0 <= rsi[-1] <= 60.0

    def test_range_0_to_100(self):
        """All RSI values (after warmup) are in [0, 100]."""
        rng = np.random.default_rng(42)
        close = 100 + np.cumsum(rng.normal(0, 2, 100))
        rsi = calc_rsi(close, period=14)
        valid = rsi[~np.isnan(rsi)]
        assert np.all(valid >= 0)
        assert np.all(valid <= 100)


class TestBollingerBands:
    """Tests for calc_bollinger_bands()."""

    def test_constant_price(self):
        """Constant prices -> upper == mid == lower, width = 0."""
        close = np.full(30, 100.0)
        upper, mid, lower = calc_bollinger_bands(close, period=20, num_std=2.0)
        for i in range(19, 30):
            assert upper[i] == pytest.approx(100.0)
            assert mid[i] == pytest.approx(100.0)
            assert lower[i] == pytest.approx(100.0)

    def test_nan_warmup(self):
        """First (period-1) values are NaN."""
        close = np.arange(1, 101, dtype=np.float64)
        upper, mid, lower = calc_bollinger_bands(close, period=20, num_std=2.0)
        for i in range(19):
            assert np.isnan(upper[i])
            assert np.isnan(mid[i])
            assert np.isnan(lower[i])

    def test_upper_above_mid_above_lower(self):
        """Upper >= Mid >= Lower is always true (after warmup)."""
        close = np.random.default_rng(42).normal(100, 10, 50)
        upper, mid, lower = calc_bollinger_bands(close, period=20, num_std=2.0)
        valid = ~np.isnan(mid)
        assert np.all(upper[valid] >= mid[valid])
        assert np.all(mid[valid] >= lower[valid])


class TestBBWidth:
    """Tests for calc_bb_width()."""

    def test_constant_price_zero_width(self):
        """Constant price -> BB width = 0."""
        close = np.full(30, 100.0)
        upper, mid, lower = calc_bollinger_bands(close, period=20)
        width = calc_bb_width(upper, lower, mid)
        for i in range(19, 30):
            assert width[i] == pytest.approx(0.0, abs=0.001)

    def test_nan_propagation(self):
        """NaN inputs produce NaN output."""
        close = np.full(30, 100.0)
        upper, mid, lower = calc_bollinger_bands(close, period=20)
        width = calc_bb_width(upper, lower, mid)
        for i in range(19):
            assert np.isnan(width[i])


class TestSqueezeRelease:
    """Tests for detect_squeeze_release()."""

    def test_constant_width_no_release(self):
        """Constant BB width -> no squeeze release."""
        width = np.full(100, 0.05)
        sq = detect_squeeze_release(width, lookback=20, factor=1.15)
        assert not sq.any()

    def test_insufficient_lookback(self):
        """Fewer bars than lookback -> all False."""
        width = np.array([0.01, 0.02, 0.05])
        sq = detect_squeeze_release(width, lookback=5)
        assert not sq.any()

    def test_narrowing_then_expanding(self):
        """Bands narrow then expand -> squeeze release fires."""
        width = np.concatenate([
            np.full(30, 0.01),
            np.array([0.012, 0.015, 0.02, 0.03, 0.05]),
        ])
        sq = detect_squeeze_release(width, lookback=20, factor=1.15)
        assert sq[-1] == True


class TestVolume:
    """Tests for calc_volume_ma() and is_high_volume()."""

    def test_volume_ma(self):
        """Volume MA calculates correctly."""
        vol = np.array([100, 200, 300, 400, 500], dtype=np.float64)
        vma = calc_volume_ma(vol, period=3)
        assert np.isnan(vma[0])
        assert np.isnan(vma[1])
        assert vma[2] == pytest.approx(200.0)
        assert vma[3] == pytest.approx(300.0)

    def test_high_volume_detected(self):
        """Volume > 1.2x MA -> True; below -> False."""
        vol = np.array([100, 100, 100, 100, 200], dtype=np.float64)
        vma = calc_volume_ma(vol, period=3)
        high = is_high_volume(vol, vma, factor=1.2)
        assert high[4] == True   # vol=200, vma~=100, 200 > 120
        assert high[3] == False  # vol=100, vma~=100, 100 < 120


class TestBarColor:
    """Tests for is_green_bar() and is_red_bar()."""

    def test_green_bar(self):
        """Close > Open -> True."""
        open_ = np.array([100.0, 101.0, 100.0])
        close = np.array([101.0, 100.0, 100.5])
        green = is_green_bar(open_, close)
        assert green[0] == True
        assert green[1] == False
        assert green[2] == True

    def test_red_bar(self):
        """Close < Open -> True."""
        open_ = np.array([100.0, 101.0, 100.0])
        close = np.array([101.0, 100.0, 99.5])
        red = is_red_bar(open_, close)
        assert red[0] == False
        assert red[1] == True
        assert red[2] == True


class TestATR:
    """Tests for calc_atr()."""

    def test_warmup_nan(self):
        """First period values are NaN."""
        n = 30
        high = np.full(n, 105.0)
        low = np.full(n, 95.0)
        close = np.full(n, 100.0)
        atr = calc_atr(high, low, close, period=14)
        for i in range(14):
            assert np.isnan(atr[i])
        assert not np.isnan(atr[15])

    def test_constant_range(self):
        """All bars have same H-L -> ATR stabilizes."""
        n = 50
        high = np.full(n, 105.0)
        low = np.full(n, 95.0)
        close = np.full(n, 100.0)
        atr = calc_atr(high, low, close, period=14)
        assert atr[-1] == pytest.approx(10.0, abs=0.5)
