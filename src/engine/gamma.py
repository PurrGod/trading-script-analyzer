"""Gamma Exposure (GEX) computation from an option chain.

Free, live-only — no historical backtest without paid data.
Uses yfinance snapshots + Black-Scholes gamma approximation.

Outputs:
  net_gex:      aggregate gamma (positive = pinning, negative = trending)
  gamma_flip:   spot where net GEX crosses zero → regime boundary
  call_wall:    strike with max call GEX → resistance
  put_wall:     strike with max put GEX (most negative) → support
"""

from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd

from src.logging_config import get_logger

logger = get_logger(__name__)

CONTRACT_MULTIPLIER = 100.0
RISK_FREE_RATE = 0.04
DAYS_PER_YEAR = 365.0


@dataclass
class GammaProfile:
    symbol: str
    expiration: str
    spot: float
    net_gex: float
    gamma_flip: Optional[float]
    call_wall: Optional[float]
    put_wall: Optional[float]
    per_strike: pd.DataFrame = field(default_factory=pd.DataFrame)


def _pdf(x: float) -> float:
    return np.exp(-0.5 * x * x) / np.sqrt(2.0 * np.pi)


def live_spot(symbol: str) -> Optional[float]:
    """Most recent underlying price, including pre/post-market.

    A daily bar is the wrong source here: yfinance may hand back *yesterday's*
    completed close (or today's partial bar) depending on the request, which
    silently mis-prices every GEX strike. Prefer the latest 1-min print with
    ``prepost=True`` and fall back to the last daily close only if that fails.
    """
    import yfinance as yf

    try:
        pm = yf.Ticker(symbol).history(period="1d", interval="1m", prepost=True)
        if len(pm):
            return float(pm["Close"].iloc[-1])
    except Exception:
        logger.debug("live_spot_intraday_failed", symbol=symbol, exc_info=True)

    try:
        h = yf.Ticker(symbol).history(period="5d", interval="1d")
        if len(h):
            return float(h["Close"].iloc[-1])
    except Exception:
        logger.debug("live_spot_daily_failed", symbol=symbol, exc_info=True)
    return None


def black_scholes_gamma(
    spot: float, strike: float, iv: float, t_years: float, r: float = RISK_FREE_RATE,
) -> float:
    """Black-Scholes gamma for a single option."""
    if spot <= 0 or strike <= 0 or iv <= 0 or t_years <= 0:
        return 0.0
    sigma_sqrt_t = iv * np.sqrt(t_years)
    d1 = (np.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / sigma_sqrt_t
    return _pdf(d1) / (spot * sigma_sqrt_t)


def _valid(row: pd.Series) -> bool:
    return bool(row["oi"] > 0 and row["iv"] > 0 and row["strike"] > 0)


def compute_gex(
    df: pd.DataFrame, symbol: str, expiration: str, spot: float,
    t_years: Optional[float] = None,
) -> GammaProfile:
    """Compute aggregate GEX profile from an option chain.

    For each strike:
      call_gex = gamma * OI * multiplier * spot / 1e9
      put_gex  = -gamma * OI * multiplier * spot / 1e9
    """
    if df.empty or spot <= 0:
        return GammaProfile(symbol=symbol, expiration=expiration,
                            spot=spot, net_gex=0.0,
                            gamma_flip=None, call_wall=None, put_wall=None)

    if t_years is None:
        exp_date = pd.Timestamp(expiration)
        now = pd.Timestamp.now(tz=exp_date.tz)
        t_years = max((exp_date - now).days, 1) / DAYS_PER_YEAR

    rows = []
    for _, r in df.iterrows():
        if not _valid(r):
            continue
        gam = black_scholes_gamma(
            spot=float(r["strike"]), strike=float(r["strike"]),
            iv=float(r["iv"]), t_years=t_years,
        )
        if r["option_type"] == "call":
            gex = gam * float(r["oi"]) * CONTRACT_MULTIPLIER * spot / 1e9
        else:
            gex = -gam * float(r["oi"]) * CONTRACT_MULTIPLIER * spot / 1e9
        rows.append({
            "strike": float(r["strike"]),
            "call_gex": gex if r["option_type"] == "call" else 0.0,
            "put_gex": gex if r["option_type"] == "put" else 0.0,
        })

    if not rows:
        return GammaProfile(symbol=symbol, expiration=expiration,
                            spot=spot, net_gex=0.0,
                            gamma_flip=None, call_wall=None, put_wall=None)

    per_strike = pd.DataFrame(rows).groupby("strike").sum().reset_index()
    per_strike["net_gex"] = per_strike["call_gex"] + per_strike["put_gex"]
    per_strike = per_strike.sort_values("strike").reset_index(drop=True)

    net_gex = float(per_strike["net_gex"].sum())

    # Gamma flip: interpolated strike where cumulative GEX crosses zero
    per_strike["cum_gex"] = per_strike["net_gex"].cumsum()
    flip_strike = None
    for i in range(len(per_strike) - 1):
        a = float(per_strike["cum_gex"].iloc[i])
        b = float(per_strike["cum_gex"].iloc[i + 1])
        if (a > 0 and b < 0) or (a < 0 and b > 0):
            s_lo = float(per_strike["strike"].iloc[i])
            s_hi = float(per_strike["strike"].iloc[i + 1])
            frac = abs(a) / (abs(a) + abs(b))
            flip_strike = s_lo + frac * (s_hi - s_lo)
            break

    # Call wall: max call GEX
    call_wall = None
    if per_strike["call_gex"].max() > 0:
        call_wall = float(per_strike.loc[per_strike["call_gex"].idxmax(), "strike"])

    # Put wall: min put GEX (most negative)
    put_wall = None
    if per_strike["put_gex"].min() < 0:
        put_wall = float(per_strike.loc[per_strike["put_gex"].idxmin(), "strike"])

    logger.info("gex_computed", symbol=symbol, net_gex=round(net_gex, 3),
                gamma_flip=flip_strike, call_wall=call_wall, put_wall=put_wall)

    return GammaProfile(
        symbol=symbol, expiration=expiration, spot=spot,
        net_gex=net_gex, gamma_flip=flip_strike,
        call_wall=call_wall, put_wall=put_wall,
        per_strike=per_strike,
    )


def gamma_context(profile: GammaProfile, price: float) -> dict:
    """Signal-ready context flags from a GammaProfile.

    Args:
        profile: Computed GammaProfile.
        price: Current underlying price.

    Returns:
        Dict with gex_regime, above_gamma_flip, near_call_wall, near_put_wall.
    """
    ctx = {
        "gex_regime": "neutral",
        "above_gamma_flip": None,
        "near_call_wall": False,
        "near_put_wall": False,
    }

    if profile.net_gex > 0.1:
        ctx["gex_regime"] = "positive"
    elif profile.net_gex < -0.1:
        ctx["gex_regime"] = "negative"

    if profile.gamma_flip is not None:
        ctx["above_gamma_flip"] = price > profile.gamma_flip

    if profile.call_wall is not None:
        ctx["near_call_wall"] = abs(price - profile.call_wall) / profile.call_wall < 0.005

    if profile.put_wall is not None:
        ctx["near_put_wall"] = abs(price - profile.put_wall) / profile.put_wall < 0.005

    return ctx
