"""Tests for the Dynamic Point of Control (POC) calculation.

Validates the Metrix-style volume profile binning:
- Volume distributed across full high-low range per bar
- 0.25 bin size
"""

import numpy as np
import pandas as pd
import pytest

from src.engine.poc import DEFAULT_BIN_SIZE, calc_dynamic_poc


def _make_df(prices, volumes=None, spread=1.0):
    """Create a DataFrame with high/low/close/volume columns."""
    n = len(prices)
    if volumes is None:
        volumes = [1000] * n
    return pd.DataFrame({
        "high": [p + spread / 2 for p in prices],
        "low": [p - spread / 2 for p in prices],
        "close": prices,
        "volume": volumes,
    })


class TestDynamicPOC:
    """Tests for calc_dynamic_poc()."""

    def test_uniform_price(self):
        """All bars same high/low → POC near that price (within bin tolerance)."""
        df = _make_df([500.0] * 50, spread=0.01)
        poc = calc_dynamic_poc(df)
        assert abs(poc - 500.0) < 0.5  # Within half a dollar

    def test_two_clusters(self):
        """Two price clusters, POC at higher-volume cluster."""
        prices = [500.0] * 20 + [505.0] * 80
        volumes = [100] * 20 + [10000] * 80
        df = _make_df(prices, volumes)
        poc = calc_dynamic_poc(df)
        assert 502.0 <= poc <= 507.0

    def test_random_data_in_range(self):
        """Random price data → POC falls within price range."""
        rng = np.random.default_rng(42)
        prices = rng.uniform(400, 600, 100).tolist()
        df = _make_df(prices)
        poc = calc_dynamic_poc(df)
        assert min(prices) - 2 <= poc <= max(prices) + 2

    def test_empty_dataframe_raises(self):
        """Empty DataFrame raises ValueError."""
        df = pd.DataFrame()
        with pytest.raises(ValueError):
            calc_dynamic_poc(df)

    def test_missing_columns_raises(self):
        """Missing high/low/volume columns raises ValueError."""
        df = pd.DataFrame({"open": [100.0] * 10})
        with pytest.raises(ValueError):
            calc_dynamic_poc(df)

    def test_default_bin_size(self):
        """Default bin size is 0.25 as spec'd."""
        assert DEFAULT_BIN_SIZE == 0.25

    def test_single_bar(self):
        """A single bar → POC near that price (within bin tolerance)."""
        df = _make_df([500.0], spread=0.01)
        poc = calc_dynamic_poc(df)
        assert abs(poc - 500.0) < 0.5

    def test_poc_near_high_volume_area(self):
        """POC is near the price with highest volume."""
        # Wide range bars at 200, tight range + massive volume at 500
        prices = [200.0] * 30 + [500.0] * 70
        volumes = [100] * 30 + [50000] * 70
        df = _make_df(prices, volumes, spread=0.1)
        poc = calc_dynamic_poc(df)
        assert 498.0 <= poc <= 502.0  # Near the high-volume cluster at 500

    def test_wide_range_bars_spread_volume(self):
        """A bar with wide high-low range spreads volume across bins."""
        # Single wide bar vs single narrow bar — POC should favor narrow
        # because volume is concentrated
        df_wide = _make_df([500.0], [2000], spread=5.0)    # spreads 2000 across ~20 bins
        df_narrow = _make_df([502.0], [1000], spread=0.25)  # concentrates 1000 in 1-2 bins

        df = pd.concat([df_wide, df_narrow], ignore_index=True)
        poc = calc_dynamic_poc(df)
        # Narrow bar has higher volume per bin → POC near 502
        assert poc > 500.5