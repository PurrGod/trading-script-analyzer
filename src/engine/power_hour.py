"""Power-hour gamma-pin release watch — an attention CARD, never a promised edge.

What the trader observed (2026-12-01 / 2026-12-02, QQQ)
-------------------------------------------------------
Late in the session price parks inside a thick POSITIVE-gamma block (a "pin"),
above the session VWAP/POC, with almost no positive gamma on the way back down
to the VWAP. The positive block is dealer damping: while it holds, price is
stuck. When it fades — and 0DTE OI decays hardest into the close — the damping
goes with it and price travels the empty band to the VWAP on its own.

This module measures that geometry from the vendor strike ladder plus price:

* the **pin** (the dominant +GEX block) and whether price is inside it,
* the **gap** between the pin's far edge and the VWAP (the release path),
  versus the **wall** of positive gamma on the protected side,
* the **target** (session VWAP, else POC) and how many points away it is,
* the **change** in the pin's own strength since a baseline snapshot.

Honesty rules
-------------
This is deliberately NOT a predictive entry verdict. On the two control days
the static structure ("pin over a vacuum, above VWAP") was present on BOTH; the
discriminator was whether the pin *held or eroded*, and the erosion on the
losing day came with the move rather than before it. So the card is labelled
WATCH, carries no TAKE/SKIP, and never overrides the momentum policy.

The archive/live ladder magnitudes are not comparable across days, so every
threshold here is RELATIVE to the frame's own peak (see README.md units).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dtime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Session window (ET). The last hour, when a near-dated pin can decay + release.
WINDOW_START = dtime(15, 0)
WINDOW_END = dtime(16, 0)
SNAP_START = dtime(15, 45)      # the "release" window, last ~15 minutes

# --- Geometry (all RELATIVE to the frame peak) -------------------------------
# A contiguous run of strikes of one sign at/above this fraction of the frame's
# largest magnitude is a "block".
CLUSTER_FRACTION = 0.25
# The gap is a "vacuum" when the damping gamma on it is below this fraction of
# the pin block.
VACUUM_FRACTION = 0.5
# The pin is "releasing" when it has faded at least this fraction vs baseline.
RELEASE_FRACTION = 0.20
# The pin must sit within this many ATR-ish bands of price to govern it.
PIN_BAND_MULTIPLE = 3.0
# Baseline snapshot age for the change read.
BASELINE_MINUTES = 15
# Fallback half-width (points) for band sums when no ATR is available.
DEFAULT_SPAN = 2.0


def _finite(v) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def _market_clock(now) -> datetime:
    """Coerce anything timestamp-like to an ET *datetime*. Raises on garbage."""
    import pandas as pd

    stamp = pd.Timestamp(now)
    if pd.isna(stamp):
        raise ValueError("missing power-hour clock")
    if stamp.tzinfo is None:
        # Naive pipeline timestamps mean ET (see momentum_setups.market_clock).
        stamp = stamp.tz_localize(ET)
    else:
        stamp = stamp.tz_convert(ET)
    return stamp.to_pydatetime()


def window_phase(now) -> str:
    """'pre' | 'open' | 'snap' | 'closed' for an ET-naive/aware clock."""
    try:
        t = _market_clock(now).time()
    except (ValueError, TypeError):
        return "closed"
    if t < WINDOW_START:
        return "pre"
    if t >= WINDOW_END:
        return "closed"
    return "snap" if t >= SNAP_START else "open"


def in_window(now) -> bool:
    return window_phase(now) in ("open", "snap")


def _rows(ladder) -> list[tuple[float, float]]:
    """Normalise a ladder to [(strike, gex_bn)] sorted by strike."""
    out = []
    for b in ladder or []:
        if not isinstance(b, dict):
            continue
        strike, total = b.get("strike"), b.get("total")
        if _finite(strike) and _finite(total) and strike > 0:
            out.append((float(strike), float(total)))
    out.sort(key=lambda r: r[0])
    return out


def _blocks(rows, floor, sign):
    """Contiguous runs of strikes of one sign at/above ``floor`` in magnitude."""
    blocks, current = [], []
    for strike, value in rows:
        if (value if sign > 0 else -value) >= floor:
            current.append((strike, value))
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


@dataclass(frozen=True)
class Geometry:
    """Where price sits relative to the blocks, and which way the damping thins."""

    pin: float | None            # dominant +GEX strike near price
    pin_bn: float | None         # its magnitude (vendor bn)
    pin_lo: float | None         # lower edge of the pin block
    pin_hi: float | None         # upper edge of the pin block
    inside_pin: bool             # price inside [pin_lo, pin_hi]
    support_bn: float | None     # +GEX in the gap (the release path)
    wall_bn: float | None        # +GEX on the protected (opposite) side
    release_points: float | None # |price - target|
    direction: str | None        # "down" | "up" | None  (release side)
    vacuum: bool                 # the gap is thin
    target: float | None         # VWAP (else POC)
    target_kind: str | None      # "vwap" | "poc"
    pin_near: bool = False       # the pin block governs this price

    def as_dict(self) -> dict:
        return {
            "pin": self.pin, "pin_bn": self.pin_bn,
            "pin_lo": self.pin_lo, "pin_hi": self.pin_hi,
            "inside_pin": self.inside_pin, "pin_near": self.pin_near,
            "support_bn": self.support_bn, "wall_bn": self.wall_bn,
            "release_points": self.release_points, "direction": self.direction,
            "vacuum": self.vacuum, "target": self.target,
            "target_kind": self.target_kind,
        }


def _geometry(rows, price, target, target_kind, *, span) -> Geometry:
    target = float(target) if _finite(target) and target else None
    if not rows or not _finite(price):
        return Geometry(None, None, None, None, False, None, None, None, None,
                        False, target, target_kind)

    positives = [v for _s, v in rows if v > 0]
    peak = max(positives) if positives else 0.0
    blocks = _blocks(rows, CLUSTER_FRACTION * peak, +1)

    # Pin = the positive block nearest to price (the pin price is stuck in).
    if blocks:
        pin_block = min(blocks, key=lambda blk: min(abs(s - price) for s, _ in blk))
        pin_strike, pin_bn = max(pin_block, key=lambda r: r[1])
        pin_lo = min(s for s, _ in pin_block)
        pin_hi = max(s for s, _ in pin_block)
        inside = pin_lo <= price <= pin_hi
    else:
        pin_strike = pin_bn = pin_lo = pin_hi = None
        inside = False

    band = span if _finite(span) and span and span > 0 else DEFAULT_SPAN
    pin_near = bool(pin_strike is not None
                    and abs(pin_strike - price) <= PIN_BAND_MULTIPLE * band)
    if target is None:
        # No release reference -> report the pin but never guess a direction.
        return Geometry(pin_strike, pin_bn, pin_lo, pin_hi, inside, None, None,
                        None, None, False, None, target_kind, pin_near)

    direction = "down" if price > target else ("up" if price < target else None)
    release_points = round(abs(price - target), 2)

    # The release path is the GAP between the pin block's far edge and the
    # target. The block's own strikes are the support price stands on, so they
    # are excluded: the question is what price meets after it leaves the block.
    support = wall = 0.0
    gap = 0.0
    if direction == "down":
        edge = pin_lo if pin_lo is not None else price
        gap = edge - target
        if gap > 0:
            support = sum(v for s, v in rows if target <= s < edge and v > 0) or 0.0
        wall = sum(v for s, v in rows if price < s <= price + band and v > 0) or 0.0
    elif direction == "up":
        edge = pin_hi if pin_hi is not None else price
        gap = target - edge
        if gap > 0:
            support = sum(v for s, v in rows if edge < s <= target and v > 0) or 0.0
        wall = sum(v for s, v in rows if price - band <= s < price and v > 0) or 0.0

    reference = pin_bn if _finite(pin_bn) and pin_bn and pin_bn > 0 else peak
    vacuum = bool(gap > 0 and reference > 0
                  and support < VACUUM_FRACTION * reference)

    return Geometry(
        pin=pin_strike, pin_bn=pin_bn, pin_lo=pin_lo, pin_hi=pin_hi,
        inside_pin=inside, support_bn=round(support, 2), wall_bn=round(wall, 2),
        release_points=release_points, direction=direction, vacuum=vacuum,
        target=target, target_kind=target_kind, pin_near=pin_near)


@dataclass(frozen=True)
class PowerHourRead:
    """The card payload. ``active`` is the only field a caller gates on."""

    active: bool
    phase: str                       # "pre" | "open" | "snap" | "closed"
    geometry: Geometry
    pin_delta_pct: float | None = None  # pin vs baseline, e.g. -0.31
    pin_baseline_bn: float | None = None
    baseline_age_s: float | None = None
    price: float | None = None
    above_vwap: bool | None = None
    direction: str | None = None
    variants: list[str] = field(default_factory=list)   # ["PUT"] / ["CALL"]
    reasons: list[str] = field(default_factory=list)

    @property
    def releasing(self) -> bool:
        """The pin is actively fading — the release the trader is watching for."""
        return bool(self.active and self.pin_delta_pct is not None
                    and self.pin_delta_pct <= -RELEASE_FRACTION)

    def as_dict(self) -> dict:
        return {
            "active": self.active, "phase": self.phase,
            "direction": self.direction, "variants": self.variants,
            "releasing": self.releasing, "summary": self.summary(),
            "price": self.price, "above_vwap": self.above_vwap,
            "pin_delta_pct": self.pin_delta_pct,
            "pin_baseline_bn": self.pin_baseline_bn,
            "baseline_age_s": self.baseline_age_s,
            "geometry": self.geometry.as_dict(),
            "reasons": self.reasons,
        }

    def summary(self) -> str:
        g = self.geometry
        if not self.active:
            return "no late-day pin/vacuum setup"
        above = (self.above_vwap if self.above_vwap is not None
                 else (g.target is not None and self.price is not None
                       and self.price > g.target))
        bits = [f"{self.direction}-release" if self.direction else "balanced",
                f"pin {g.pin:.0f}" if g.pin is not None else "pin ?"]
        if self.releasing:
            bits.append("RELEASING")
        if g.release_points is not None:
            bits.append(f"{g.release_points:.1f}pts to {g.target_kind or 'target'}")
        return f"{self.phase} · {'above' if above else 'below'} VWAP · " + " · ".join(bits)


def analyze(*, price, ladder, target=None, target_kind=None, atr=None,
            above_vwap=None, pin_baseline_bn=None, baseline_age_s=None,
            phase="open") -> PowerHourRead:
    """Pure geometry read. No tracking, no I/O, no side effects.

    ``ladder`` is the vendor strike ladder (``[{strike,total}]``). ``target`` is
    the VWAP (preferred) or POC. ``pin_baseline_bn`` is the pin's magnitude from
    a baseline snapshot, for the erosion read.
    """
    rows = _rows(ladder)
    span = (1.5 * atr) if _finite(atr) and atr and atr > 0 else None
    geom = _geometry(rows, price, target, target_kind, span=span)

    delta = None
    if (_finite(pin_baseline_bn) and pin_baseline_bn and pin_baseline_bn > 0
            and _finite(geom.pin_bn) and geom.pin_bn):
        delta = (geom.pin_bn - pin_baseline_bn) / pin_baseline_bn

    in_win = phase in ("open", "snap")
    active = bool(in_win and geom.pin_near and geom.direction and geom.vacuum)

    reasons: list[str] = []
    variants: list[str] = []
    if active:
        side = ("above" if (above_vwap if above_vwap is not None
                             else (geom.target is not None and price > geom.target))
                else "below")
        target_txt = (f"{geom.target_kind or 'target'} {geom.target:.2f}"
                      if geom.target else "target")
        release = (f"{geom.release_points:.1f}pts" if geom.release_points is not None
                   else "an open run")
        reasons.append(f"price {side} {target_txt}; {release} of thin gamma to it")
        if geom.inside_pin:
            reasons.append(f"price inside the pin {geom.pin_lo:.0f}-{geom.pin_hi:.0f}")
        if delta is not None:
            where = (f"vs {baseline_age_s:.0f}s-ago baseline"
                     if baseline_age_s is not None else "vs baseline")
            reasons.append(f"pin {geom.pin:.0f} "
                           f"{'eroding' if delta < 0 else 'building'} {delta:+.0%} {where}")
        if phase == "snap":
            reasons.append("release window (15:45-16:00 ET)")
        variants = ["PUT"] if geom.direction == "down" else ["CALL"]
    elif in_win and geom.pin_near and geom.direction and not geom.vacuum:
        reasons.append("damping gamma still present on the release path")

    return PowerHourRead(
        active=active, phase=phase, geometry=geom,
        pin_delta_pct=(round(delta, 4) if delta is not None else None),
        pin_baseline_bn=pin_baseline_bn, baseline_age_s=baseline_age_s,
        price=price, above_vwap=above_vwap,
        direction=geom.direction if active else None,
        variants=variants, reasons=reasons)


class PowerHourTracker:
    """Holds the window's baseline snapshot so ``analyze`` can report a change.

    One instance per process is enough; it is keyed by symbol+date and cheap
    (a handful of small ladders). It never touches disk or the network.
    """

    def __init__(self, *, baseline_minutes: int = BASELINE_MINUTES,
                 max_snapshots: int = 480) -> None:
        self.baseline_minutes = baseline_minutes
        self.max_snapshots = max_snapshots
        self._snaps: dict[str, list[tuple[datetime, float]]] = {}
        self._emitted: dict[str, str] = {}

    def _key(self, symbol: str, now: datetime) -> str:
        return f"{symbol.upper()}:{now.date().isoformat()}"

    def _baseline(self, snaps, now: datetime):
        want = now.timestamp() - self.baseline_minutes * 60
        best = None
        for ts, pin_bn in snaps:
            if ts.timestamp() <= want:
                best = (ts, pin_bn)
            else:
                break
        if best is None and snaps:
            best = snaps[0]           # window just opened: use the earliest held
        return best

    def assess(self, *, symbol, now, price, ladder, target=None,
               target_kind=None, atr=None, above_vwap=None) -> PowerHourRead:
        """Store this poll's pin and return the baseline-aware read."""
        clock = _market_clock(now)
        key = self._key(symbol, clock)
        snaps = self._snaps.setdefault(key, [])
        baseline = self._baseline(snaps, clock)

        span = (1.5 * atr) if _finite(atr) and atr and atr > 0 else None
        pin_bn = _geometry(_rows(ladder), price, target, target_kind,
                           span=span).pin_bn or 0.0

        read = analyze(
            price=price, ladder=ladder, target=target, target_kind=target_kind,
            atr=atr, above_vwap=above_vwap,
            pin_baseline_bn=(baseline[1] if baseline else None),
            baseline_age_s=(round((clock - baseline[0]).total_seconds(), 1)
                            if baseline else None),
            phase=window_phase(clock))

        snaps.append((clock, pin_bn))
        if len(snaps) > self.max_snapshots:
            del snaps[:-self.max_snapshots]
        return read

    def should_emit(self, symbol: str, now, read: PowerHourRead) -> bool:
        """True only on a material change, so the card is a handful per session.

        The state captures first appearance, a direction flip, the setup->snap
        transition, the release firing, and the pin migrating or fading into a
        new bucket (so an eroding pin re-renders instead of going silent).
        """
        clock = _market_clock(now)
        key = self._key(symbol, clock)
        pin_bn = read.geometry.pin_bn
        bucket = round(pin_bn / 5.0) if _finite(pin_bn) else "-"
        state = (f"{read.active}:{read.direction}:{read.phase}:{read.releasing}:"
                 f"{read.geometry.pin if read.geometry.pin is not None else '-'}:{bucket}")
        if self._emitted.get(key) == state:
            return False
        self._emitted[key] = state
        return True
