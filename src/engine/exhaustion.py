"""Amplifier exhaustion — the reversal tell.

The trader's observation, formalized:

    "An event where the deeply red amplifying levels are gone or getting
     filled, such as the 685 — which made the price spike."

Mechanism: a down-move is powered by negative gamma (dealers selling dips →
amplify). When those negative levels start to FILL (their magnitude shrinking),
the fuel is being withdrawn — the move is exhausting. If the OPPOSITE side (the
positives) is GROWING at the same time, the pull is rotating, and price reverses.

This is a LEADING read: the filling happens BEFORE price turns. It is the same
mechanism as the structural drift factor, but used as a REVERSAL flag rather
than a conviction modifier.

Symmetric: the mirror flags an up-move exhausting (positives filling, negatives
deepening) — the tell to exit calls / consider puts.

Uses only data already computed: the current ladder plus the provider's
`_ladder_prev` snapshot. It is a hypothesis, logged and displayed, not asserted.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.engine.gex_structure import _finite

FILL_MIN = 600e6    # net fill on the driving side that counts as "exhausting"
GROW_MIN = 800e6    # the opposite side must grow at least this to confirm
SPAN = 6.0          # points around spot to measure


@dataclass(frozen=True)
class Exhaustion:
    """direction: 'up' | 'down' | 'none'. A reversal read, not a trade."""

    direction: str
    neg_fill: float      # net change of near negatives (positive = filling)
    pos_grow: float      # net change of near positives (positive = growing)
    note: str

    def as_dict(self) -> dict:
        return {
            "direction": self.direction,
            "neg_fill": round(self.neg_fill / 1e6, 1),
            "pos_grow": round(self.pos_grow / 1e6, 1),
            "note": self.note,
        }


def exhaustion_read(gex: dict, *, span: float = SPAN,
                    fill_min: float = FILL_MIN,
                    grow_min: float = GROW_MIN) -> Exhaustion | None:
    """Detect an amplifier exhausting. None when there is no prior snapshot."""
    prev = (gex or {}).get("_ladder_prev")
    spot = (gex or {}).get("gex_spot")
    ladder = (gex or {}).get("ladder") or []
    if not prev or not _finite(spot):
        return None
    near = [b for b in ladder
            if _finite(b.get("strike")) and _finite(b.get("total"))
            and abs(b["strike"] - spot) <= span and b["strike"] in prev]
    if not near:
        return None

    def side(sign: bool) -> tuple[float, float]:
        now = old = 0.0
        for b in near:
            if (b["total"] > 0) != sign:
                continue
            now += b["total"]
            old += prev[b["strike"]]
        return now, old

    neg_now, neg_old = side(False)
    pos_now, pos_old = side(True)
    neg_fill = neg_now - neg_old    # > 0 = negatives filling (less negative)
    pos_grow = pos_now - pos_old    # > 0 = positives growing

    if neg_fill >= fill_min and pos_grow >= grow_min:
        return Exhaustion(
            "up", neg_fill, pos_grow,
            f"negatives FILLING ({neg_fill/1e6:+,.0f}M) while positives grow "
            f"({pos_grow/1e6:+,.0f}M) — down-move exhausting, reversal UP forming")
    if (-pos_grow) >= fill_min and (-neg_fill) >= grow_min:
        return Exhaustion(
            "down", neg_fill, pos_grow,
            f"positives FILLING ({-pos_grow/1e6:+,.0f}M) while negatives deepen "
            f"({-neg_fill/1e6:+,.0f}M) — up-move exhausting, reversal DOWN forming")
    return Exhaustion("none", neg_fill, pos_grow, "no exhaustion")


def exit_hint(direction: str, exhaustion: Exhaustion | None) -> str | None:
    """One line telling the trader which position this favours exiting/entering."""
    if exhaustion is None or exhaustion.direction == "none":
        return None
    if exhaustion.direction == "up":
        return "reversal UP — take PUT profits here, look for CALL entries"
    return "reversal DOWN — take CALL profits here, look for PUT entries"
