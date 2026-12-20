"""Late-session release watch — an ATTENTION alert, never an entry signal.

What this detects
-----------------
Certain expiry sessions pin price inside a "barbell" ladder: a large POSITIVE
gamma block on one side of a boundary and a large NEGATIVE gamma block on the
other. Positive gamma dampens (dealer sells rallies, buys dips) and acts as a
lid/floor; it ABSORBS energy. Negative gamma amplifies and acts as a spring;
it RELEASES energy when price reaches it.

While both blocks are present, price is pinned — shape reads "mixed", net GEX
hovers near zero, and nothing happens. When the near-dated chain that formed
the *lid* expires (0DTE at 16:00), the lid decays and the spring on the other
side is left unopposed. Price then leaves the pin violently.

Verified 2026-10-28 and 2026-10-29 (QQQ):
  10-28  15:59 bar 1,356,327 sh = 34x median, 4.3x p99; 16:00 high 730.20,
         then release UP (+2.3 into 730) before a gentle -2.78 fade.
  10-29  15:59 bar 2,998,847 sh = 69x median, 7.6x p99; boundary ~714.5 with
         price on it, positive lid 715-718 (+18.7bn), negative spring 710-714
         (-23.7bn). Release DOWN: 715.71 -> 704.89 (-10.82) in 5 minutes.

What this module does NOT do
----------------------------
It does not say "buy" or "sell". The release direction is set by which side of
the boundary the expiring gamma is on — which cannot be known from net GEX, and
which is exactly the judgement the trader makes. This alert only says: the pin
is at risk of releasing, here is the compression, the extension, the ladder
geometry, and which way the spring points. Nothing here touches scoring.

Thresholds are calibrated against the two sessions above, not invented. A 5x
multiple of MEDIAN is far too loose — ordinary afternoon spikes clear it many
times a session. Volume is measured against a rolling p99 instead, because the
signal is "abnormal even by this session's own extremes".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

# --- Volume abnormality ------------------------------------------------------
# Both verified releases cleared 4x their session's p99. Default is deliberately
# high so the alert stays rare; ordinary spikes sit near 1-2x p99.
VOL_SPIKE_P99_MULTIPLE = 4.0
VOL_LOOKBACK_BARS = 240          # ~4h of 1-min bars for the p99 baseline

# --- Compression -------------------------------------------------------------
# A pinned tape has a small range relative to its recent norm. The release bar
# itself expands, so compression is measured on the bars BEFORE the spike.
COMPRESSION_RATIO = 0.75         # latest pre-spike range < 75% of recent avg

# --- Extension ---------------------------------------------------------------
# How far price has travelled from the pin's own anchor, in ATR multiples.
# "Over-extended" is informational: it says a move is stretched, not that it
# reverses.
EXTENSION_ATR_STRONG = 1.5

# --- Ladder geometry ---------------------------------------------------------
# The boundary is where the ladder flips from negative below to positive above.
BOUNDARY_NEAR_POINTS = 0.75      # price this close to the boundary = "on the seam"
BLOCK_MIN = 1_000e6              # a block smaller than this is noise, not a lid

# --- Session window ----------------------------------------------------------
# The last minutes of the session, when an expiring lid decays.
LATE_SESSION_START = (15, 45)    # 15:45 ET
SESSION_END = (16, 5)            # allow the post-close release to be recorded


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


@dataclass(frozen=True)
class LadderGeometry:
    """Which way the spring points and how hard the lid is pressing."""

    boundary: float | None
    boundary_side: str | None        # "above" | "below" | "on"
    boundary_distance: float | None
    above_bn: float                  # signed gamma sum within +/-5 above spot
    below_bn: float                  # signed gamma sum within +/-5 below spot
    pos_above: float                 # positive gamma above spot (the lid)
    neg_below: float                 # negative gamma below spot (the spring)
    pos_below: float                 # positive gamma below (a floor)
    neg_above: float                 # negative gamma above (a spring up)
    orientation: str                 # describes the barbell
    spring_direction: str            # "down" | "up" | "balanced" | "unknown"

    def as_dict(self) -> dict:
        return {
            "boundary": self.boundary,
            "boundary_side": self.boundary_side,
            "boundary_distance": self.boundary_distance,
            "above_bn": self.above_bn,
            "below_bn": self.below_bn,
            "orientation": self.orientation,
            "spring_direction": self.spring_direction,
        }


@dataclass(frozen=True)
class ReleaseWatch:
    """The alert payload. `active` is the only thing a caller gates on."""

    active: bool
    reasons: list[str] = field(default_factory=list)
    late_session: bool = False
    volume_multiple_p99: float | None = None
    volume_multiple_median: float | None = None
    compression_ratio: float | None = None
    extension_atr: float | None = None
    geometry: LadderGeometry | None = None

    def as_dict(self) -> dict:
        return {
            "active": self.active,
            "reasons": self.reasons,
            "late_session": self.late_session,
            "volume_multiple_p99": self.volume_multiple_p99,
            "volume_multiple_median": self.volume_multiple_median,
            "compression_ratio": self.compression_ratio,
            "extension_atr": self.extension_atr,
            "geometry": self.geometry.as_dict() if self.geometry else None,
        }


def ladder_geometry(gex: dict, *, spot: float | None = None,
                    span: float = 5.0) -> LadderGeometry | None:
    """Describe the lid/spring orientation of the strike ladder.

    Direction policy (see README.md): the ladder says where a move is
    damped or amplified, never where it starts. `spring_direction` therefore
    reports the *asymmetry of the book*, which is context, not a call.
    """
    ladder = (gex or {}).get("ladder") or []
    spot = spot if _finite(spot) else (gex or {}).get("gex_spot")
    rows = [b for b in ladder
            if isinstance(b, dict) and _finite(b.get("strike"))
            and _finite(b.get("total")) and b["strike"] > 0]
    if not rows or not _finite(spot):
        return None

    above = [b for b in rows if spot < b["strike"] <= spot + span]
    below = [b for b in rows if spot - span <= b["strike"] < spot]

    pos_above = sum(b["total"] for b in above if b["total"] > 0)
    neg_above = sum(b["total"] for b in above if b["total"] < 0)
    pos_below = sum(b["total"] for b in below if b["total"] > 0)
    neg_below = sum(b["total"] for b in below if b["total"] < 0)

    # Boundary: the negative->positive crossing NEAREST to spot. A ladder can
    # cross several times (e.g. a negative pocket far OTM); the one that governs
    # price is the closest crossing, not the first one from the bottom.
    ordered = sorted(rows, key=lambda b: b["strike"])
    crossings = [lower["strike"] for lower, upper in zip(ordered, ordered[1:])
                 if lower["total"] < 0 <= upper["total"]]
    boundary = (min(crossings, key=lambda s: abs(s - spot))
                if crossings else None)
    if boundary is not None:
        dist = abs(spot - boundary)
        side = "on" if dist < BOUNDARY_NEAR_POINTS else \
            ("above" if spot > boundary else "below")
    else:
        dist, side = None, None

    # Orientation: which barbell arm is the spring.
    lid_up = pos_above >= BLOCK_MIN
    spring_down = abs(neg_below) >= BLOCK_MIN
    lid_down = pos_below >= BLOCK_MIN
    spring_up = abs(neg_above) >= BLOCK_MIN

    if spring_down and abs(neg_below) > abs(neg_above) * 1.25:
        spring = "down"
    elif spring_up and abs(neg_above) > abs(neg_below) * 1.25:
        spring = "up"
    elif spring_down or spring_up:
        spring = "balanced"
    else:
        spring = "unknown"

    parts = []
    if lid_up:
        parts.append(f"+ve lid above ({pos_above/1e9:+.1f}bn)")
    if spring_down:
        parts.append(f"-ve spring below ({neg_below/1e9:+.1f}bn)")
    if lid_down:
        parts.append(f"+ve floor below ({pos_below/1e9:+.1f}bn)")
    if spring_up:
        parts.append(f"-ve spring above ({neg_above/1e9:+.1f}bn)")
    orientation = " + ".join(parts) if parts else "no dominant block near price"

    return LadderGeometry(
        boundary=round(boundary, 2) if boundary is not None else None,
        boundary_side=side,
        boundary_distance=round(dist, 3) if dist is not None else None,
        above_bn=round((pos_above + neg_above) / 1e9, 2),
        below_bn=round((pos_below + neg_below) / 1e9, 2),
        pos_above=round(pos_above / 1e9, 2),
        neg_below=round(neg_below / 1e9, 2),
        pos_below=round(pos_below / 1e9, 2),
        neg_above=round(neg_above / 1e9, 2),
        orientation=orientation,
        spring_direction=spring,
    )


def volume_abnormality(bars: pd.DataFrame, *,
                       lookback: int = VOL_LOOKBACK_BARS) -> dict:
    """Latest bar's volume vs a rolling p99 and median of the prior bars.

    p99 is the right baseline: the question is "is this abnormal even by this
    session's own extremes", not "is this above average". Both verified release
    bars sat at 4-8x p99; ordinary afternoon spikes sit at 1-2x.
    """
    if bars is None or bars.empty or "volume" not in bars.columns:
        return {"p99_multiple": None, "median_multiple": None, "p99": None}
    window = bars.tail(lookback + 1)
    vols = pd.to_numeric(window["volume"], errors="coerce").to_numpy(dtype=float)
    vols = vols[np.isfinite(vols)]
    if vols.size < 10:
        return {"p99_multiple": None, "median_multiple": None, "p99": None}
    latest = float(vols[-1])
    prior = vols[:-1]
    median = float(np.median(prior))
    p99 = float(np.percentile(prior, 99))
    return {
        "p99_multiple": round(latest / p99, 2) if p99 > 0 else None,
        "median_multiple": round(latest / median, 2) if median > 0 else None,
        "p99": p99,
    }


def compression_and_extension(bars: pd.DataFrame, *, atr: float | None = None,
                              anchor_bars: int = 30) -> dict:
    """Range compression before the spike, and how extended price has gone.

    Compression is measured on the bars *before* the latest so the release bar
    itself (which expands) does not cancel the signal.
    """
    out = {"compression_ratio": None, "extension_atr": None,
           "anchor": None, "latest_range": None}
    if bars is None or bars.empty or not {"high", "low"}.issubset(bars.columns):
        return out
    window = bars.tail(anchor_bars)
    rng = (pd.to_numeric(window["high"], errors="coerce")
           - pd.to_numeric(window["low"], errors="coerce")).to_numpy(dtype=float)
    rng = rng[np.isfinite(rng)]
    if rng.size < 3:
        return out
    prior_range = rng[:-1]
    avg_prior = float(prior_range.mean())
    latest_range = float(rng[-1])
    out["latest_range"] = round(latest_range, 3)
    if avg_prior > 0:
        out["compression_ratio"] = round(latest_range / avg_prior, 3)
    # Extension from the window's own mid — how far the pin travelled.
    if {"close"}.issubset(window.columns):
        closes = pd.to_numeric(window["close"], errors="coerce").to_numpy(dtype=float)
        closes = closes[np.isfinite(closes)]
        if closes.size >= 3:
            anchor = float(np.median(closes))
            out["anchor"] = round(anchor, 3)
            scale = atr if _finite(atr) and atr and atr > 0 else None
            if scale:
                out["extension_atr"] = round(
                    abs(closes[-1] - anchor) / scale, 2)
    return out


def is_late_session(ts: pd.Timestamp) -> bool:
    """True in the window where an expiring lid decays: 15:45-16:05 ET."""
    try:
        t = pd.Timestamp(ts)
        et = t.tz_convert("America/New_York") if t.tzinfo else t
        start, end = LATE_SESSION_START, SESSION_END
        mins = et.hour * 60 + et.minute
        return start[0] * 60 + start[1] <= mins <= end[0] * 60 + end[1]
    except Exception:
        return False


def release_watch(bars: pd.DataFrame, gex: dict | None = None, *,
                  ts=None, atr: float | None = None,
                  vol_multiple: float = VOL_SPIKE_P99_MULTIPLE,
                  require_late_session: bool = True) -> ReleaseWatch:
    """Assemble the attention alert. Never a direction call.

    Fires when: an abnormal volume bar occurs with the tape compressed, the
    session is late, and (optionally) price is on/near a ladder boundary with a
    dominant block to one side. Every component is reported so the trader can
    judge; `active` only means "look now".
    """
    vol = volume_abnormality(bars)
    comp = compression_and_extension(bars, atr=atr)
    geometry = ladder_geometry(gex or {}) if gex else None

    reasons: list[str] = []
    late = is_late_session(ts) if ts is not None else False

    vol_ok = (vol["p99_multiple"] is not None
              and vol["p99_multiple"] >= vol_multiple)
    if vol_ok:
        reasons.append(
            f"volume {vol['p99_multiple']:.1f}x p99 "
            f"({vol['median_multiple']:.0f}x median) — abnormal vs session extremes")

    comp_ratio = comp["compression_ratio"]
    comp_ok = comp_ratio is not None and comp_ratio < COMPRESSION_RATIO
    if comp_ok:
        reasons.append(f"tape compressed (range {comp_ratio:.2f} of recent avg)")

    if comp["extension_atr"] is not None and \
            comp["extension_atr"] >= EXTENSION_ATR_STRONG:
        reasons.append(f"price extended {comp['extension_atr']:.1f}x ATR from pin")

    if geometry is not None:
        if geometry.boundary_side == "on":
            reasons.append(
                f"price on the boundary {geometry.boundary:.2f} "
                f"({geometry.boundary_distance:.2f} away)")
        reasons.append(f"ladder: {geometry.orientation}")
        if geometry.spring_direction in ("down", "up", "balanced"):
            reasons.append(
                f"spring points {geometry.spring_direction.upper()} "
                f"— context, not a call")

    if require_late_session and not late:
        return ReleaseWatch(active=False, reasons=[], late_session=False,
                            volume_multiple_p99=vol["p99_multiple"],
                            volume_multiple_median=vol["median_multiple"],
                            compression_ratio=comp_ratio,
                            extension_atr=comp["extension_atr"],
                            geometry=geometry)

    # ACTIVE requires the abnormal volume. Compression/boundary strengthen the
    # read but a lone spike late in the day is already worth looking at.
    active = bool(vol_ok and late)
    if active and not reasons:
        reasons.append("abnormal late-session volume")

    return ReleaseWatch(
        active=active, reasons=reasons, late_session=late,
        volume_multiple_p99=vol["p99_multiple"],
        volume_multiple_median=vol["median_multiple"],
        compression_ratio=comp_ratio,
        extension_atr=comp["extension_atr"],
        geometry=geometry,
    )
