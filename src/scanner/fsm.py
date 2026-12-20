"""Per-level Break -> Retest -> Reject / Hold state machine.

Structure (break, retest, rejection) runs on CLOSED 5m candles, so a setup is
confirmed at the candle close, never on an intrabar wick. The approach heads-up
runs on the live spot.

  WATCH --close through level--> BROKEN --touch retest zone, no rejection--> RETESTED
  BROKEN / RETESTED --rejection candle--> FIRED (BREAK_RETEST_REJECT | _HOLD)
  open break --close back through level +/- retest_pct--> INVALIDATED (back to WATCH)
"""

from __future__ import annotations

import pandas as pd

from src.scanner.models import (
    APPROACHING,
    BROKEN,
    CALL,
    EV_APPROACH,
    EV_BREAK,
    EV_EXPIRED,
    EV_INVALIDATED,
    EV_RETEST,
    EV_TARGET,
    HOLD,
    PUT,
    REJECT,
    RETESTED,
    Event,
    Level,
    ScannerConfig,
    Setup,
)
from src.scanner.ndf import conviction

WATCH = "WATCH"
FIRED = "FIRED"
ABOVE = "ABOVE"
BELOW = "BELOW"


class LevelTracker:
    def __init__(self, ticker: str, level: Level, cfg: ScannerConfig):
        self.ticker = ticker
        self.level = level
        self.cfg = cfg
        self.phase = WATCH
        # Which side of the level the last closed candle finished on. A break is a
        # CROSSING: a PUT break needs ABOVE -> close below, a CALL break BELOW -> above.
        # Without this, history that already sits on the far side would look broken.
        self.side: str | None = None
        self.direction: str | None = None
        self.approaching = False
        self.last_ts = None
        self.last_bar = None
        self.bars_in_phase = 0
        self.retests = 0
        self.retest_extreme: float | None = None
        self.fired_state: str | None = None
        self.next_target: float | None = None
        self._levels: list[Level] = []

    # -- entry points -----------------------------------------------------------
    def process_bars(self, bars5: pd.DataFrame, levels, ndf5, ndf15, emit=True) -> list[Event]:
        self._levels = levels
        out: list[Event] = []
        for ts, row in bars5.iterrows():
            self.last_ts = ts
            self.last_bar = row
            self._step(ts, row, ndf5, ndf15, emit, out)
        return out

    def process_spot(self, spot: float, ts, levels, ndf5, ndf15, emit=True) -> list[Event]:
        self._levels = levels
        out: list[Event] = []
        if self.phase != WATCH:
            return out
        dist = abs(spot - self.level.price) / self.level.price
        if not self.approaching and dist <= self.cfg.approach_pct:
            self.approaching = True
            if emit:
                out.append(
                    self._event(
                        EV_APPROACH,
                        ts,
                        spot,
                        f"{dist * 100:.2f}% from level",
                        self.current_setup(spot, ts, ndf5, ndf15),
                    )
                )
        elif self.approaching and dist > self.cfg.approach_rearm_pct:
            self.approaching = False
        return out

    def current_setup(self, spot: float, ts, ndf5, ndf15) -> Setup | None:
        if self.phase == WATCH and not self.approaching:
            return None
        if self.phase == WATCH:
            state, d = APPROACHING, None
        else:
            state = self.fired_state if self.phase == FIRED else self.phase
            d = self.direction
        ema_aligned = ema_stack = None
        if self.last_bar is not None:
            e9, e21 = float(self.last_bar["ema9"]), float(self.last_bar["ema21"])
            c = float(self.last_bar["close"])
            if not (pd.isna(e9) or pd.isna(e21)):
                ema_stack = "UP" if e9 > e21 else "DOWN"
                if d is not None:
                    ema_aligned = c < min(e9, e21) if d == PUT else c > max(e9, e21)
        px, tol = self.level.price, self.cfg.retest_pct
        target = invalidation = None
        if d is not None:
            target = self.next_target if self.phase == FIRED else self._target(d)
            invalidation = px * (1 + tol) if d == PUT else px * (1 - tol)
        return Setup(
            ticker=self.ticker,
            level=self.level,
            direction=d,
            setup_state=state,
            spot=float(spot),
            ts=ts,
            ema_aligned=ema_aligned,
            ema_stack=ema_stack,
            next_target_level=target,
            invalidation_level=invalidation,
            retest_extreme=self.retest_extreme,
            retests=self.retests,
            **conviction(d, ndf5, ndf15),
        )

    # -- internals --------------------------------------------------------------
    def _step(self, ts, row, ndf5, ndf15, emit, out) -> None:
        px, tol = self.level.price, self.cfg.retest_pct
        o, h, lo, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        e9, e21 = float(row["ema9"]), float(row["ema21"])
        if self.phase == WATCH:
            if self.side == ABOVE and c < px:
                self._begin(PUT, ts, c, emit, out)
            elif self.side == BELOW and c > px:
                self._begin(CALL, ts, c, emit, out)
            else:
                self.side = self._side_of(c) or self.side
            return

        d = self.direction
        self.bars_in_phase += 1
        reclaimed = c > px * (1 + tol) if d == PUT else c < px * (1 - tol)
        if reclaimed:
            self._reset(EV_INVALIDATED, ts, c, "closed back through the level", emit, out)
            return

        if self.phase == FIRED:
            tgt = self.next_target
            if tgt is not None and ((d == PUT and lo <= tgt) or (d == CALL and h >= tgt)):
                self._reset(EV_TARGET, ts, c, f"reached {tgt:g}", emit, out)
            elif self.bars_in_phase > self.cfg.fired_expiry_bars:
                self._reset(EV_EXPIRED, ts, c, "alert expired", emit, out)
            return

        if self.phase == RETESTED and self.bars_in_phase > self.cfg.retest_window_bars:
            self.phase, self.bars_in_phase = BROKEN, 0
            return
        if self.phase == BROKEN and self.bars_in_phase > self.cfg.break_window_bars:
            self._reset(EV_EXPIRED, ts, c, "no retest in time", emit, out)
            return

        rejects = self._rejects(d, o, c, e9, e21, px)
        zone = (h >= px * (1 - tol) and c < px) if d == PUT else (lo <= px * (1 + tol) and c > px)
        if zone:
            self.retests += 1
            self.bars_in_phase = 0
            if d == PUT:
                self.retest_extreme = max(h, self.retest_extreme or h)
            else:
                self.retest_extreme = min(lo, self.retest_extreme or lo)
            if rejects:
                self._fire(ts, c, ndf5, ndf15, emit, out)
            elif self.phase != RETESTED:
                self.phase = RETESTED
                if emit:
                    out.append(
                        self._event(
                            EV_RETEST,
                            ts,
                            c,
                            "touched the retest zone, no rejection yet",
                            self.current_setup(c, ts, ndf5, ndf15),
                        )
                    )
            return
        if self.phase == RETESTED and rejects:
            self._fire(ts, c, ndf5, ndf15, emit, out)

    def _side_of(self, c: float) -> str | None:
        if c > self.level.price:
            return ABOVE
        if c < self.level.price:
            return BELOW
        return None

    def _begin(self, d, ts, c, emit, out) -> None:
        self.phase, self.direction = BROKEN, d
        self.side = BELOW if d == PUT else ABOVE
        self.bars_in_phase, self.retests, self.retest_extreme = 0, 0, None
        self.approaching, self.next_target, self.fired_state = False, None, None
        if emit:
            side = "below" if d == PUT else "above"
            out.append(self._event(EV_BREAK, ts, c, f"closed {side} {self.level.price:g}"))

    def _fire(self, ts, c, ndf5, ndf15, emit, out) -> None:
        self.phase = FIRED
        self.fired_state = REJECT if self.direction == PUT else HOLD
        self.bars_in_phase = 0
        self.next_target = self._target(self.direction)
        if emit:
            out.append(
                self._event(
                    self.fired_state,
                    ts,
                    c,
                    f"{self.fired_state} at {self.level.price:g}",
                    self.current_setup(c, ts, ndf5, ndf15),
                )
            )

    def _reset(self, kind, ts, c, note, emit, out) -> None:
        self.phase, self.direction, self.fired_state = WATCH, None, None
        self.bars_in_phase, self.retests, self.retest_extreme = 0, 0, None
        self.next_target, self.approaching = None, False
        self.side = self._side_of(c) or self.side
        if emit:
            out.append(self._event(kind, ts, c, note))

    def _target(self, d) -> float | None:
        px, tol = self.level.price, self.cfg.retest_pct
        if d == PUT:
            below = [lv.price for lv in self._levels if lv.price < px * (1 - tol)]
            return max(below) if below else None
        above = [lv.price for lv in self._levels if lv.price > px * (1 + tol)]
        return min(above) if above else None

    def _event(self, kind, ts, spot, note="", setup=None) -> Event:
        return Event(
            kind=kind,
            ticker=self.ticker,
            level=self.level,
            spot=float(spot),
            ts=ts,
            setup=setup,
            note=note,
        )

    @staticmethod
    def _rejects(d, o, c, e9, e21, px) -> bool:
        if d == PUT:
            return c < o and c < px and c < min(e9, e21)
        return c > o and c > px and c > max(e9, e21)
