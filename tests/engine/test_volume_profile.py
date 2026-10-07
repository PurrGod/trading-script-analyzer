"""Tests for src/engine/volume_profile.py."""

import numpy as np
import pandas as pd
import pytest

from src.engine.volume_profile import (
    VolumeProfile,
    build_volume_profile,
    profile_context,
)


def _make_df(prices, volumes=None, spread=1.0):
    n = len(prices)
    if volumes is None:
        volumes = [1000] * n
    return pd.DataFrame({
        "high": [p + spread / 2 for p in prices],
        "low": [p - spread / 2 for p in prices],
        "close": prices,
        "volume": volumes,
    })


class TestBuildVolumeProfile:
    def test_poc_parity(self):
        """POC from build_volume_profile matches old calc_dynamic_poc."""
        from src.engine.poc import calc_dynamic_poc
        df = _make_df([100 + i * 0.5 for i in range(100)])
        vp = build_volume_profile(df)
        poc = calc_dynamic_poc(df)
        assert vp.poc == pytest.approx(poc, abs=0.01)

    def test_value_area_bounds(self):
        df = _make_df([100 + i * 0.5 for i in range(100)])
        vp = build_volume_profile(df)
        assert vp.vah >= vp.poc >= vp.val

    def test_uniform_price(self):
        df = _make_df([500.0] * 50, spread=0.01)
        vp = build_volume_profile(df)
        assert vp.poc == pytest.approx(500.0, abs=0.13)

    def test_value_area_percentage(self):
        """Value area contains approximately 70% of total volume."""
        df = _make_df([100 + i * 2.0 for i in range(100)])
        vp = build_volume_profile(df)
        total = vp.profile.sum()
        if total > 0 and len(vp.bins) > 1:
            mids = (vp.bins[:-1] + vp.bins[1:]) / 2
            mask = (mids >= vp.val) & (mids <= vp.vah)
            va_vol = vp.profile[:-1][mask].sum()
            pct = va_vol / total * 100
            assert pct >= 60

    def test_hvn_lvn_lists(self):
        df = _make_df([100 + i * 0.5 for i in range(100)])
        vp = build_volume_profile(df)
        assert isinstance(vp.hvn_levels, list)
        assert isinstance(vp.lvn_levels, list)


class TestProfileContext:
    def test_inside_value_area(self):
        df = _make_df([500.0] * 100, spread=0.01)
        vp = build_volume_profile(df)
        ctx = profile_context(vp, 500.0)
        assert ctx["inside_value_area"] is True

    def test_distance_to_poc(self):
        df = _make_df([500.0] * 100, spread=0.01)
        vp = build_volume_profile(df)
        ctx = profile_context(vp, 502.0)
        assert ctx["distance_to_poc"] == pytest.approx(2.0, abs=0.13)

    def test_near_poc(self):
        df = _make_df([500.0] * 100, spread=0.01)
        vp = build_volume_profile(df)
        ctx = profile_context(vp, vp.poc + 0.1)
        assert ctx["near_poc"] is True

    def test_all_keys_present(self):
        df = _make_df([100 + i * 1.0 for i in range(100)])
        vp = build_volume_profile(df)
        ctx = profile_context(vp, 250.0)
        for key in ["inside_value_area", "distance_to_vah", "distance_to_val",
                     "near_hvn", "near_lvn", "near_poc", "path_clear_up", "path_clear_down"]:
            assert key in ctx