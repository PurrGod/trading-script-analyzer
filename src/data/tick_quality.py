"""Webull tick quality: side-semantics checks, archiving and dying-volume.

The tick REST endpoint has no documented sequence ID, so a single poll is a
snapshot, not a session tape. `src/data/ticks.py` refuses to build CVD from it
until the vendor's side codes are verified. This module provides the evidence
needed to make that call, and a conservative detector that flags a signal as
SKIP when the volume behind it is dying — regardless of whether the tick side
semantics are verified.

Two independent pieces:

1. Side-semantics verification (`verify_side_semantics`)
   A trade tick's side is either the aggressor (B=buy, A=sell) or the passive
   side. Under the aggressor hypothesis, prints at the bid should cluster on
   one code and prints at the ask on the other, and the price trend over a
   burst should agree with the signed volume. This measures both and returns
   a verdict the operator can act on — it does NOT silently enable CVD.

2. Dying-volume detection (`volume_health`)
   Built only from 1-minute bars (already validated), so it works today. It
   answers the question "is this signal firing into a fading tape?": volume
   shrinking bar over bar, volume well under its own recent average, and a
   spread/range that is collapsing. These are exactly the conditions where a
   breakout call runs out of fuel and reverses.

Nothing here changes a score. `volume_health` returns flags a caller can turn
into a SKIP, matching the existing verdict vocabulary.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

import numpy as np
import pandas as pd

from src.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_TICK_ARCHIVE = "data/ticks"


# ---------------------------------------------------------------------------
# 1. Side-semantics verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SideVerification:
    """Evidence for whether vendor side codes are aggressor sides.

    `verdict` is "aggressor" (B/A usable as buy/sell), "passive" (codes are
    the resting side — must be inverted), or "unknown" (too few prints, or the
    evidence is contradictory). Only "aggressor" would justify enabling tick
    CVD, and even then only after a full session.
    """

    verdict: str
    samples: int
    codes: dict
    price_agreement: float | None
    confidence: float
    note: str

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "samples": self.samples,
            "codes": self.codes,
            "price_agreement": self.price_agreement,
            "confidence": self.confidence,
            "note": self.note,
        }


def verify_side_semantics(ticks: pd.DataFrame, *,
                          min_samples: int = 50) -> SideVerification:
    """Test whether raw side codes behave like aggressor sides.

    Method: sign each print by its raw code's assumed direction, accumulate a
    signed-volume series, and correlate it with the contemporaneous price
    change. Under the aggressor hypothesis, buy-side volume should accompany
    rising prices (positive correlation). A strongly negative correlation
    means the codes are the passive side.

    This is deliberately weak evidence, and says so. It cannot prove the tape
    is complete — only that the sign convention is plausible.
    """
    if ticks is None or ticks.empty or "raw_side" not in ticks.columns:
        return SideVerification("unknown", 0, {}, None, 0.0,
                                "no ticks")

    codes = {str(k): int(v) for k, v in
             ticks["raw_side"].value_counts().items()}
    n = int(len(ticks))
    if n < min_samples:
        return SideVerification("unknown", n, codes, None, 0.0,
                                f"only {n} prints; need {min_samples}")

    price = pd.to_numeric(ticks["price"], errors="coerce")
    size = pd.to_numeric(ticks["size"], errors="coerce")
    raw = ticks["raw_side"].astype(str)

    # Try the two common conventions and score each by how well its signed
    # volume tracks price. A single traded code (e.g. every print coded 'B')
    # fits BOTH hypotheses equally well — |corr| is identical under either
    # sign flip — so the evidence cannot distinguish them and the honest
    # verdict is "unknown". Both codes must be present to separate them.
    candidates = {
        "aggressor": {"B": 1.0, "A": -1.0, "S": -1.0},
        "passive": {"S": 1.0, "B": -1.0, "A": 1.0},
    }
    scores: dict[str, float] = {}
    p = price.to_numpy()
    for name, mapping in candidates.items():
        signed = size * raw.map(mapping).fillna(0.0)
        cum = signed.cumsum().to_numpy()
        if np.std(cum) < 1e-9 or np.std(p) < 1e-9:
            continue
        scores[name] = float(np.corrcoef(cum, p)[0, 1])

    if not scores:
        return SideVerification("unknown", n, codes, None, 0.0,
                                "no variance in signed volume or price")

    # A distinguishing test needs at least two distinct codes and a positive
    # agreement under one hypothesis that the other cannot also claim.
    if len(codes) < 2:
        corr = max(scores.values(), key=abs)
        return SideVerification(
            "unknown", n, codes, round(corr, 4), round(min(1.0, abs(corr)), 3),
            "single side code present; both hypotheses fit equally")

    best = max(scores, key=lambda k: scores[k])
    corr = scores[best]
    confidence = min(1.0, abs(corr))
    if corr < 0.3:
        return SideVerification("unknown", n, codes, round(corr, 4),
                                round(confidence, 3),
                                "signed volume does not track price")
    return SideVerification(best, n, codes, round(corr, 4),
                            round(confidence, 3),
                            f"signed volume tracks price ({best} hypothesis)")


# ---------------------------------------------------------------------------
# 2. Tick archiving
# ---------------------------------------------------------------------------


def archive_ticks(symbol: str, ticks: pd.DataFrame, *,
                  directory: str = DEFAULT_TICK_ARCHIVE) -> str | None:
    """Append a tick snapshot to a per-symbol, per-day JSONL archive.

    Snapshots are appended with their capture time so overlap between polls is
    visible. This is an archive of *snapshots*, not a deduplicated tape — the
    side semantics are unverified and the endpoint may repeat prints. It exists
    so a full session of raw ticks survives for later analysis.
    """
    if ticks is None or ticks.empty:
        return None
    try:
        day = datetime.now(ET).strftime("%Y-%m-%d")
        target = Path(directory) / f"{symbol.upper()}_{day}.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        captured = datetime.now(timezone.utc).isoformat()
        with target.open("a", encoding="utf-8") as handle:
            for stamp, row in ticks.iterrows():
                handle.write(json.dumps({
                    "captured_at": captured,
                    "tick_ts": str(stamp),
                    "price": float(row["price"]),
                    "size": float(row["size"]),
                    "raw_side": str(row.get("raw_side")),
                    "side": str(row.get("side")),
                    "trading_session": str(row.get("trading_session")),
                }, allow_nan=False) + "\n")
        return str(target)
    except Exception:
        logger.warning("tick_archive_write_failed", symbol=symbol)
        return None


# ---------------------------------------------------------------------------
# 3. Dying-volume detection (bar-based; works today)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VolumeHealth:
    """Whether the tape behind a signal is healthy or fading.

    `fading` is the single flag a caller turns into a SKIP. The components are
    exposed so the reason is auditable, not a black box.
    """

    fading: bool
    ratio: float | None          # latest volume / recent average
    trend: float | None          # slope of volume over the window (per bar)
    consecutive_down: int        # bars of shrinking volume ending at the last
    range_ratio: float | None    # latest range / recent average range
    note: str

    def as_dict(self) -> dict:
        return {
            "fading": self.fading,
            "ratio": self.ratio,
            "trend": self.trend,
            "consecutive_down": self.consecutive_down,
            "range_ratio": self.range_ratio,
            "note": self.note,
        }


def volume_health(bars: pd.DataFrame, *, lookback: int = 20,
                  low_ratio: float = 0.7, range_ratio_floor: float = 0.6,
                  min_down: int = 3) -> VolumeHealth:
    """Detect a signal firing into dying volume.

    Conditions (any two of the three → fading):
      - latest volume is below `low_ratio` of the recent average
      - `min_down` or more consecutive bars of shrinking volume
      - latest bar range is below `range_ratio_floor` of the average range

    Requiring two conditions avoids flagging a single quiet bar, which is
    normal noise. `lookback` counts bars including the latest.
    """
    if bars is None or bars.empty or "volume" not in bars.columns:
        return VolumeHealth(False, None, None, 0, None, "no bars")

    window = bars.tail(max(3, lookback))
    volume = pd.to_numeric(window["volume"], errors="coerce").to_numpy(dtype=float)
    volume = volume[np.isfinite(volume)]
    if volume.size < 3:
        return VolumeHealth(False, None, None, 0, None, "too few bars")

    recent_avg = float(volume[:-1].mean()) if volume.size > 1 else float(volume.mean())
    latest = float(volume[-1])
    ratio = latest / recent_avg if recent_avg > 0 else None

    # Consecutive shrinking-volume bars ending at the last bar.
    consecutive_down = 0
    for i in range(len(volume) - 1, 0, -1):
        if volume[i] < volume[i - 1]:
            consecutive_down += 1
        else:
            break

    # Slope of volume across the window, normalised by the mean.
    idx = np.arange(len(volume), dtype=float)
    slope = float(np.polyfit(idx, volume, 1)[0]) if len(volume) >= 2 else 0.0
    trend = slope / recent_avg if recent_avg > 0 else None

    # Bar range collapse (high-low), a proxy for volatility drying up.
    range_ratio = None
    if {"high", "low"}.issubset(window.columns):
        rng = (pd.to_numeric(window["high"], errors="coerce")
               - pd.to_numeric(window["low"], errors="coerce")).to_numpy(dtype=float)
        rng = rng[np.isfinite(rng)]
        if rng.size >= 3:
            avg_range = float(rng[:-1].mean())
            if avg_range > 0:
                range_ratio = float(rng[-1]) / avg_range

    checks = [
        ratio is not None and ratio < low_ratio,
        consecutive_down >= min_down,
        range_ratio is not None and range_ratio < range_ratio_floor,
    ]
    fading = sum(checks) >= 2

    parts = []
    if checks[0]:
        parts.append(f"volume {ratio:.0%} of avg")
    if checks[1]:
        parts.append(f"{consecutive_down} bars shrinking")
    if checks[2]:
        parts.append(f"range {range_ratio:.0%} of avg")
    note = ("fading tape: " + ", ".join(parts)) if parts else "volume healthy"

    return VolumeHealth(
        fading=fading,
        ratio=round(ratio, 4) if ratio is not None else None,
        trend=round(trend, 4) if trend is not None else None,
        consecutive_down=consecutive_down,
        range_ratio=round(range_ratio, 4) if range_ratio is not None else None,
        note=note,
    )


def drop_forming_bar(bars: pd.DataFrame, *,
                     now: pd.Timestamp | None = None) -> pd.DataFrame:
    """Drop a still-forming final 1-minute bar before judging volume.

    A live feed returns bars up to the current minute. That last bar's volume
    is only partial, so `volume_health` reads it as "volume N% of avg" and
    forces a false dying-volume SKIP on a signal firing into a healthy tape.
    Observed 2026-11-02: every `CALL_BREAKOUT_CONFIRMED` during a +5pt rally
    was skipped as "volume 2-27% of avg" — impossible for a completed bar.
    Recomputing the same gate on the completed bars showed the volume healthy
    and produced no SKIP.

    Only the LAST bar is a candidate (intraday feeds are chronological), and
    only when its timestamp is the current minute. A bar that is already
    complete — or data more than a minute old — is never removed, so replay
    and delayed feeds are unaffected.
    """
    if bars is None or len(bars) == 0:
        return bars
    try:
        stamp = pd.Timestamp.now(tz="US/Eastern") if now is None else pd.Timestamp(now)
        if stamp.tzinfo is not None:
            stamp = stamp.tz_convert("US/Eastern").tz_localize(None)
        last = bars.index[-1]
        if getattr(last, "tzinfo", None) is not None:
            last = last.tz_convert("US/Eastern").tz_localize(None)
        if pd.Timestamp(last) == stamp.floor("min"):
            return bars.iloc[:-1]
    except Exception:
        return bars
    return bars


def skip_reason(signal_type: str, health: VolumeHealth) -> str | None:
    """Return a SKIP reason when volume is dying, else None.

    Breakouts need participation to continue; a breakout into fading volume is
    the classic exhaustion trap. Fades are less affected (they want the move
    to stall) but a collapsing range still removes the edge, so they are
    flagged too — more conservatively.
    """
    if not health.fading:
        return None
    is_breakout = "BREAKOUT" in str(signal_type).upper()
    if is_breakout:
        return f"{signal_type} into dying volume — breakout lacks fuel ({health.note})"
    return f"{signal_type} with collapsing range — fade edge weakened ({health.note})"
