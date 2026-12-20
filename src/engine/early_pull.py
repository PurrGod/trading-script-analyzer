"""Early pull — is the dealer book building a directional pull, and how far is
price from it? A LEADING read, meant to fire before the price regime confirms.

The trader's own observation, formalized:

    "When price is far away from a growing magnet, I know it is bullish and
     target a strike or two below it."

Mechanism (not a fitted pattern): a gamma level that is GROWING means dealer
positioning is being built there — the hedging flow that creates the move is
already accumulating, before price has confirmed anything. The lagging price
regime (trending_up) only turns on after the move is underway; the growth of the
level leads it.

Two components, both already computed elsewhere:
    growth    the largest strike's total is rising  (ladder_drift / _ladder_prev)
    distance  price is far from that strike        (magnet/slope distance)
...plus the regime that lets a move run: negative/amplifying shape.

    growing level + price far  -> TREND: follow toward the level
    stable level  + price far  -> RANGE: fade back toward the level

The discriminator is GROWTH, not the level. Same level, opposite trade.

HYPOTHESIS. Not validated. It is logged and shown so it can be measured; it is
not asserted as an edge. It reuses existing data and adds no new feed.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.engine.gex_structure import _finite, _levels

GROWTH_MIN = 0.5e9      # +0.5bn on the level over the window = "growing"
FAR_MIN = 1.0           # price at least this far from the level to matter


@dataclass(frozen=True)
class PullRead:
    """direction: 'up' | 'down' | 'none'. mode: 'trend' | 'range' | 'none'."""

    direction: str
    mode: str
    growing: bool
    growth_bn: float | None
    distance: float | None
    level: float | None
    note: str

    def as_dict(self) -> dict:
        return {
            "direction": self.direction, "mode": self.mode,
            "growing": self.growing, "growth_bn": self.growth_bn,
            "distance": self.distance, "level": self.level, "note": self.note,
        }


def _growth(prev: dict | None, strike: float, now: float) -> float | None:
    if not prev or strike is None:
        return None
    before = prev.get(strike)
    if not _finite(before):
        return None
    return now - before


def pull_read(gex: dict) -> PullRead | None:
    """Compute the directional pull. None when there is no usable ladder."""
    if not gex or gex.get("_stale", True):
        return None
    ladder = gex.get("ladder") or []
    spot = gex.get("gex_spot")
    roles = _levels(ladder, spot)
    if roles is None:
        return None

    magnet = roles["magnet"]     # largest positive
    slope = roles["slope"]       # largest negative
    prev = gex.get("_ladder_prev")

    # Up-pull: a growing positive strike above price.
    if magnet is not None:
        g = _growth(prev, magnet["strike"], magnet["total"])
        d = magnet["strike"] - spot
        if d > FAR_MIN and g is not None and g >= GROWTH_MIN:
            return PullRead(
                "up", "trend", True, round(g / 1e9, 2), round(d, 2),
                magnet["strike"],
                f"magnet {magnet['strike']:.0f} growing "
                f"({g/1e9:+.1f}bn) {d:.1f} above — pull up, target a strike below")
        if d > FAR_MIN and (g is None or g < GROWTH_MIN):
            return PullRead(
                "up", "range", False, (round(g / 1e9, 2) if g is not None else None),
                round(d, 2), magnet["strike"],
                f"magnet {magnet['strike']:.0f} stable {d:.1f} above — "
                f"range: fade the extreme back toward it")

    # Down-pull: a growing negative strike below price.
    if slope is not None:
        g = _growth(prev, slope["strike"], slope["total"])
        d = spot - slope["strike"]
        if d > FAR_MIN and g is not None and g <= -GROWTH_MIN:
            return PullRead(
                "down", "trend", True, round(g / 1e9, 2), round(d, 2),
                slope["strike"],
                f"slope {slope['strike']:.0f} growing "
                f"({g/1e9:+.1f}bn) {d:.1f} below — pull down, target a strike above")
        if d > FAR_MIN and (g is None or g > -GROWTH_MIN):
            return PullRead(
                "down", "range", False, (round(g / 1e9, 2) if g is not None else None),
                round(d, 2), slope["strike"],
                f"slope {slope['strike']:.0f} stable {d:.1f} below — "
                f"range: fade the extreme back toward it")

    return PullRead("none", "none", False, None, None, None,
                    "no directional pull — price near the book's balance")
