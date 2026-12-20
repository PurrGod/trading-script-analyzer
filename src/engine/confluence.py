"""S/R confluence — annotate price/volume levels with the gamma at that strike.

A gamma strike and a volume-profile level are different things:

    gamma      where dealers must hedge (a mechanical level)
    volume     where the market actually traded (a structural level)

When both land on the same price the level is reinforced; a gamma "wall" with
no volume node behind it is a much weaker level and is more likely to give way.

This module answers one question for every price/volume level: **what does the
gamma ladder say at that strike?** It is CONTEXT, never a direction. A positive
(dealer-long) strike dampens moves into it; a negative strike amplifies moves
through it. Nothing here picks a direction on its own — negative gamma amplifies
whatever is already happening.
"""
from __future__ import annotations

import math

DEFAULT_TOLERANCE = 0.75
"""Points. The vendor publishes integer strikes, so a level at 694.70 matches
the 695 strike; a level more than this far from any strike has no gamma."""

HVN_MERGE = 0.5
"""Within this distance two high-volume nodes are the same node. A profile
returns runs of adjacent HVN bins (0.25 apart); each is not a separate level."""


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def gamma_at(ladder, level: float, *, tolerance: float = DEFAULT_TOLERANCE):
    """The ladder strike nearest `level`, or None if none is close enough.

    Returns {"strike", "total", "distance"} so the caller can show how well the
    gamma level and the price/volume level actually line up.
    """
    if not _finite(level):
        return None
    best = None
    for b in ladder or []:
        if not isinstance(b, dict):
            continue
        strike, total = b.get("strike"), b.get("total")
        if not _finite(strike) or not _finite(total):
            continue
        d = abs(strike - level)
        if d <= tolerance and (best is None or d < best["distance"]):
            best = {"strike": strike, "total": total, "distance": d}
    return best


def _sign_note(total: float) -> tuple[str, str]:
    """(sign, note) for a gamma value at a level."""
    if total > 0:
        return "positive", "dealer-long — dampens/pins price here"
    if total < 0:
        return "negative", "dealer-short — amplifies price through here"
    return "flat", "flat"


def levels_from_vp(vp: dict, *, max_hvn: int = 4) -> list[tuple[str, float]]:
    """Ordered (label, price) pairs from a volume-profile dict.

    POC/VAH/VAL always come first; then the nearest high-volume nodes to spot
    (capped). Adjacent HVN bins are ONE node — a profile returns runs of them
    at 0.25 spacing, and listing each bin produced a wall of duplicate levels.
    A node that already coincides with POC/VAH/VAL is that level, not a new
    one, so it is dropped too.
    """
    out: list[tuple[str, float]] = []
    if not isinstance(vp, dict):
        return out
    base: list[float] = []
    for key, label in (("poc", "POC"), ("vah", "VAH"), ("val", "VAL")):
        price = vp.get(key)
        if _finite(price):
            base.append(float(price))
            out.append((label, float(price)))

    hvn = [float(p) for p in (vp.get("hvn") or []) if _finite(p)]
    spot = vp.get("price")
    if _finite(spot):
        hvn = sorted(hvn, key=lambda p: abs(p - spot))

    kept: list[float] = []
    for price in hvn:
        if any(abs(price - b) <= HVN_MERGE for b in base):
            continue
        if any(abs(price - k) <= HVN_MERGE for k in kept):
            continue
        kept.append(price)
        if len(kept) >= max_hvn:
            break
    out.extend(("HVN", p) for p in kept)
    return out


def annotate(levels, ladder, *, tolerance: float = DEFAULT_TOLERANCE) -> list[dict]:
    """Annotate each (label, price) level with the gamma at its strike."""
    out: list[dict] = []
    for label, price in levels:
        g = gamma_at(ladder, price, tolerance=tolerance)
        if g is None:
            out.append({"label": label, "price": price,
                        "gamma_strike": None, "gamma_total": None,
                        "distance": None, "sign": "none",
                        "note": "no gamma at this strike"})
            continue
        sign, note = _sign_note(g["total"])
        out.append({"label": label, "price": price,
                    "gamma_strike": g["strike"], "gamma_total": g["total"],
                    "distance": g["distance"], "sign": sign, "note": note})
    return out


def strike_marks(annotated, *, tolerance: float = DEFAULT_TOLERANCE) -> dict:
    """Map each ladder strike to the volume-level labels landing on it.

    Used to tag the ladder rows themselves, so the price/volume levels appear
    "next to" the gamma ladder rather than only in the READ panel. Labels are
    de-duplicated per strike — four adjacent HVN bins on one strike is one
    `·HVN` tag, not `·HVN/HVN/HVN/HVN`.
    """
    marks: dict[float, list[str]] = {}
    for row in annotated:
        strike = row.get("gamma_strike")
        if strike is None:
            continue
        bucket = marks.setdefault(strike, [])
        if row["label"] not in bucket:
            bucket.append(row["label"])
    return marks
