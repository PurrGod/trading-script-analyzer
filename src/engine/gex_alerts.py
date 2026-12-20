"""Rule-based alerts over the live GEX frame, following README.md.

Pure logic: feed successive frames from data/gex_live_{SYM}.json to
GexAlerts.observe() and it returns the alerts that fired. No I/O here;
scripts/gex_alerts.py owns polling and output.

Rules and thresholds come from README.md. Where the doc is silent, the
assumption is noted at the constant.

  STALE            frame older than STALE_S
  FLIP_NEAR        |flip - price| < FLIP_ZONE (never-enter zone), on entry
  SHAPE            regime change: strongly_negative / mixed / strongly_positive
  NET_UP / NET_DOWN net GEX moved >= NET_PCT over the 10-min lookback
  MAGNET_GROW      largest positive near price grew over the lookback
  PIT_CLOSE_THROUGH last price of a completed minute crossed a big pit
  ENTRY_READY      all three ENTRY conditions hold and no NEVER-enter blocker
  ENTRY_BLOCKED    ENTRY conditions hold but a NEVER-enter blocker applies

Crossings use the last frame of each minute as a stand-in for the 1-min close.
The frame is not the official bar close, so treat it as approximate.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

STALE_S = 30
LOOKBACK_S = 600          # 10-minute window used by the protocol
LOOKBACK_MIN_S = 540      # baseline sample must be at least this old
HISTORY_KEEP_S = LOOKBACK_S + 120
NEAR_RANGE = 10.0         # strikes considered "near price" (points)
SHAPE_RANGE = 5.0         # shape window, README.md §3
REGIME_RATIO = 3.0        # >=3x one side = strongly that side
NET_PCT = 0.30            # NET GEX change that counts as a move
NET_BASE_MIN_BN = 0.05    # assumption: ignore % moves off a tiny base (noise)
MAGNET_MIN_M = 100.0      # assumption: smallest positive worth calling a magnet
PIT_MIN_M = 500.0         # assumption: smallest negative worth calling a pit
GROW_PCT = 0.25           # assumption: growth threshold for magnets
FLIP_ZONE = 0.5           # NEVER-enter: within 0.5 of the flip
SANDWICH_ZONE = 0.5       # NEVER-enter: wall and pit both within 0.5
MAGNET_BAND = (1.0, 3.0)  # ENTRY: price 1-3 points below a growing magnet
SHAPE_STEP = 1            # ENTRY: shape must improve by at least one strike
COOLDOWN_S = 300          # repeat suppression per alert key


@dataclass(frozen=True)
class Sample:
    t: float
    price: float
    net: float
    flip: float | None
    ladder: dict[float, float]  # strike -> total in $M


@dataclass(frozen=True)
class Alert:
    t: float
    kind: str
    message: str


@dataclass
class GexAlerts:
    history: deque = field(default_factory=deque)
    prev_regime: str | None = None
    prev_flip_in: bool = False
    prev_entry: str = "none"
    last_fired: dict = field(default_factory=dict)
    last_price: float | None = None
    bucket: int | None = None
    prev_close: float | None = None
    current: Sample | None = None
    baseline: Sample | None = None

    def observe(self, frame: dict, now: float) -> list[Alert]:
        s = parse(frame)
        if now - s.t > STALE_S:
            return self._fire(now, "STALE", "frame stale", key="stale")
        self.history.append(s)
        while self.history and s.t - self.history[0].t > HISTORY_KEEP_S:
            self.history.popleft()
        base = self._baseline(s.t)
        self.current, self.baseline = s, base

        out: list[Alert] = []
        out += self._flip(s, now)
        out += self._shape(s, now)
        out += self._net(s, base, now)
        out += self._magnet(s, base, now)
        out += self._minute_closes(s, now)
        out += self._entry(s, base, now)
        self.last_price = s.price
        return out

    def summary(self) -> str:
        s = self.current
        if s is None:
            return "no frame yet"
        pos, neg = shape(s)
        regime = regime_of(pos, neg)
        magnet = magnet_above(s)
        pit = pit_below(s)
        flip = f"{s.flip:.2f}" if s.flip is not None else "n/a"
        parts = [
            f"px {s.price:.2f}",
            f"flip {flip}",
            f"net {s.net:+.3f}bn",
            f"shape {pos}pos/{neg}neg ({regime})",
            f"magnet {magnet[0]:.0f} {magnet[1]:+.0f}M" if magnet else "magnet none",
            f"pit {pit[0]:.0f} {pit[1]:+.0f}M" if pit else "pit none",
        ]
        entry = self._entry_status(s, self.baseline)
        parts.append("entry " + ("ready" if entry["ready"] else
                                  "blocked: " + ", ".join(entry["blockers"])
                                  if entry["blockers"] else
                                  f"{sum(entry['checks'].values())}/3"))
        return "  ".join(parts)

    def _baseline(self, now_t: float) -> Sample | None:
        cands = [h for h in self.history if now_t - h.t >= LOOKBACK_MIN_S]
        if not cands:
            return None
        return min(cands, key=lambda h: abs((now_t - h.t) - LOOKBACK_S))

    def _fire(self, now: float, kind: str, message: str, key: str = "") -> list[Alert]:
        k = (kind, key)
        last = self.last_fired.get(k)
        if last is not None and now - last < COOLDOWN_S:
            return []
        self.last_fired[k] = now
        return [Alert(now, kind, message)]

    def _flip(self, s: Sample, now: float) -> list[Alert]:
        if s.flip is None:
            return []
        inside = abs(s.flip - s.price) < FLIP_ZONE
        fired = []
        if inside and not self.prev_flip_in:
            fired = self._fire(now, "FLIP_NEAR",
                               f"price {s.price:.2f} within {FLIP_ZONE} of flip {s.flip:.2f}"
                               " (never-enter zone; flip is background only)", key="flip")
        self.prev_flip_in = inside
        return fired

    def _shape(self, s: Sample, now: float) -> list[Alert]:
        pos, neg = shape(s)
        regime = regime_of(pos, neg)
        changed = self.prev_regime is not None and regime != self.prev_regime
        prev, self.prev_regime = self.prev_regime, regime
        if not changed:
            return []
        return self._fire(now, "SHAPE",
                          f"shape {prev} -> {regime} ({pos}pos/{neg}neg within ±{SHAPE_RANGE:g})",
                          key=regime)

    def _net(self, s: Sample, base: Sample | None, now: float) -> list[Alert]:
        if base is None or abs(base.net) < NET_BASE_MIN_BN:
            return []
        pct = (s.net - base.net) / abs(base.net)
        if pct >= NET_PCT:
            return self._fire(now, "NET_UP",
                              f"net GEX {base.net:+.3f} -> {s.net:+.3f}bn ({pct:+.0%} in 10 min)",
                              key="up")
        if pct <= -NET_PCT:
            return self._fire(now, "NET_DOWN",
                              f"net GEX {base.net:+.3f} -> {s.net:+.3f}bn ({pct:+.0%} in 10 min)",
                              key="down")
        return []

    def _magnet(self, s: Sample, base: Sample | None, now: float) -> list[Alert]:
        near = [(k, v) for k, v in s.ladder.items()
                if abs(k - s.price) <= NEAR_RANGE and v >= MAGNET_MIN_M]
        if not near or base is None:
            return []
        k, v = max(near, key=lambda kv: kv[1])
        if not growing(k, v, base):
            return []
        b = base.ladder.get(k, 0.0)
        return self._fire(now, "MAGNET_GROW",
                          f"magnet {k:.0f} grew {b:+.0f}M -> {v:+.0f}M in 10 min "
                          f"({k - s.price:+.1f} from price)", key=f"{k:.0f}")

    def _minute_closes(self, s: Sample, now: float) -> list[Alert]:
        bucket = int(s.t // 60)
        out: list[Alert] = []
        if self.bucket is None:
            self.bucket = bucket
        elif bucket != self.bucket:
            close = self.last_price
            if self.prev_close is not None and close is not None:
                for k, v in pits_near(s):
                    if (self.prev_close - k) * (close - k) < 0:
                        direction = "down" if close < k else "up"
                        out += self._fire(now, "PIT_CLOSE_THROUGH",
                                          f"minute close {close:.2f} through pit {k:.0f} "
                                          f"({v:+.0f}M), going {direction}", key=f"{k:.0f}")
            self.prev_close = close
            self.bucket = bucket
        return out

    def _entry(self, s: Sample, base: Sample | None, now: float) -> list[Alert]:
        status = self._entry_status(s, base)
        if status["ready"]:
            state = "ready"
        elif all(status["checks"].values()):
            state = "blocked"
        else:
            state = "none"
        prev, self.prev_entry = self.prev_entry, state
        if state == prev or state == "none":
            return []
        if state == "ready":
            return self._fire(now, "ENTRY_READY", status["detail"], key="ready")
        return self._fire(now, "ENTRY_BLOCKED",
                          "conditions met but " + ", ".join(status["blockers"]),
                          key="blocked")

    def _entry_status(self, s: Sample, base: Sample | None) -> dict:
        checks = {"net_up": False, "shape_improved": False, "magnet_band": False}
        blockers: list[str] = []
        magnet_k = None
        detail = ""
        if base is not None:
            if abs(base.net) >= NET_BASE_MIN_BN:
                checks["net_up"] = (s.net - base.net) / abs(base.net) >= NET_PCT
            bp, bn = shape(base)
            cp, cn = shape(s)
            checks["shape_improved"] = (cp - bp) + (bn - cn) >= SHAPE_STEP
            above = [(k, v) for k, v in s.ladder.items()
                     if s.price + MAGNET_BAND[0] <= k <= s.price + MAGNET_BAND[1]
                     and v >= MAGNET_MIN_M and growing(k, v, base)]
            if above:
                magnet_k, mv = max(above, key=lambda kv: kv[1])
                checks["magnet_band"] = True
                detail = (f"price {s.price:.2f} {magnet_k - s.price:.1f} below growing magnet "
                          f"{magnet_k:.0f} ({mv:+.0f}M)")
        if s.flip is not None and abs(s.flip - s.price) < FLIP_ZONE:
            blockers.append("within 0.5 of flip")
        sandwich_wall = any(v >= MAGNET_MIN_M and abs(k - s.price) < SANDWICH_ZONE
                            for k, v in s.ladder.items())
        sandwich_pit = any(v <= -PIT_MIN_M and abs(k - s.price) < SANDWICH_ZONE
                           for k, v in s.ladder.items())
        if sandwich_wall and sandwich_pit:
            blockers.append("sandwiched between wall and pit")
        ready = all(checks.values()) and not blockers
        return {"checks": checks, "blockers": blockers, "ready": ready,
                "magnet": magnet_k, "detail": detail}


def parse(frame: dict) -> Sample:
    t = datetime.fromisoformat(frame["written_at"]).timestamp()
    ladder = {float(b["strike"]): float(b.get("total") or 0.0) / 1e6
              for b in frame.get("ladder") or []}
    flip = frame.get("flip")
    return Sample(
        t=t,
        price=float(frame.get("price") or 0.0),
        net=float(frame.get("net_gex") or 0.0),
        flip=float(flip) if flip is not None else None,
        ladder=ladder,
    )


def shape(s: Sample) -> tuple[int, int]:
    near = [v for k, v in s.ladder.items() if abs(k - s.price) <= SHAPE_RANGE]
    return sum(v > 0 for v in near), sum(v < 0 for v in near)


def regime_of(pos: int, neg: int) -> str:
    if neg > 0 and neg >= REGIME_RATIO * max(pos, 1):
        return "strongly_negative"
    if pos > 0 and pos >= REGIME_RATIO * max(neg, 1):
        return "strongly_positive"
    return "mixed"


def growing(k: float, v: float, base: Sample) -> bool:
    b = base.ladder.get(k, 0.0)
    diff = v - b
    return diff >= MAGNET_MIN_M and (b <= 0 or diff / b >= GROW_PCT)


def magnet_above(s: Sample) -> tuple[float, float] | None:
    near = [(k, v) for k, v in s.ladder.items()
            if abs(k - s.price) <= NEAR_RANGE and v >= MAGNET_MIN_M]
    return max(near, key=lambda kv: kv[1]) if near else None


def pit_below(s: Sample) -> tuple[float, float] | None:
    near = [(k, v) for k, v in s.ladder.items()
            if abs(k - s.price) <= NEAR_RANGE and v <= -PIT_MIN_M]
    return min(near, key=lambda kv: kv[1]) if near else None


def pits_near(s: Sample) -> list[tuple[float, float]]:
    return [(k, v) for k, v in s.ladder.items()
            if abs(k - s.price) <= NEAR_RANGE and v <= -PIT_MIN_M]
