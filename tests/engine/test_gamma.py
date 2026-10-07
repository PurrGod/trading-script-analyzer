"""Tests for src/engine/gamma.py."""

import numpy as np
import pandas as pd
import pytest

from src.engine.gamma import (
    black_scholes_gamma,
    compute_gex,
    gamma_context,
    GammaProfile,
)


def test_bs_gamma_atm():
    """ATM gamma should be positive and reasonable."""
    g = black_scholes_gamma(spot=500, strike=500, iv=0.25, t_years=0.08)
    assert g > 0
    assert g < 1.0

def test_bs_gamma_otm_smaller():
    """OTM gamma should be smaller than ATM."""
    g_atm = black_scholes_gamma(500, 500, 0.25, 0.08)
    g_otm = black_scholes_gamma(500, 550, 0.25, 0.08)
    assert g_otm < g_atm

def test_bs_gamma_zero_on_bad_input():
    assert black_scholes_gamma(0, 500, 0.25, 0.08) == 0.0
    assert black_scholes_gamma(500, 500, -0.1, 0.08) == 0.0


def test_compute_gex_empty_chain():
    df = pd.DataFrame()
    r = compute_gex(df, "TEST", "2026-10-05", 500)
    assert r.net_gex == 0.0
    assert r.gamma_flip is None

def test_compute_gex_basic():
    """A simple chain with 1 call and 1 put."""
    df = pd.DataFrame([
        {"strike": 500, "oi": 100, "iv": 0.25, "option_type": "call"},
        {"strike": 500, "oi": 100, "iv": 0.25, "option_type": "put"},
    ])
    r = compute_gex(df, "TEST", "2026-10-09", 500, t_years=0.02)
    # Call GEX should be positive, put GEX negative
    assert r.net_gex == pytest.approx(0.0, abs=0.1)
    assert r.per_strike is not None


def test_gamma_context():
    p = GammaProfile(symbol="SPY", expiration="2026-10-09", spot=500,
                     net_gex=0.5, gamma_flip=498, call_wall=505, put_wall=495)
    ctx = gamma_context(p, 501)
    assert ctx["gex_regime"] == "positive"
    assert ctx["above_gamma_flip"] is True
    assert ctx["near_call_wall"] is False
    assert ctx["near_put_wall"] is False

def test_gamma_context_negative():
    p = GammaProfile(symbol="QQQ", expiration="2026-10-09", spot=400,
                     net_gex=-0.5, gamma_flip=None, call_wall=None, put_wall=None)
    ctx = gamma_context(p, 400)
    assert ctx["gex_regime"] == "negative"
    assert ctx["above_gamma_flip"] is None