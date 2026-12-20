"""Daily support/resistance levels from prior data + optional gamma context.

Every level carries its source, the timestamp of the inputs it came from, and
an advisory flag. Levels are zones, not guarantees: nothing here predicts a
reaction. Gamma levels are labelled with the vendor snapshot clock and stale
flag, because a pre-open ladder is the prior session's map, not current proof.

Strictly backward-looking: only bars strictly before `as_of` are used, so the
same builder serves the live window and the pre-open backtest without
lookahead.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.engine.levels import DEMAND, detect_levels
from src.engine.location import observed_profile

ADVISORY = "advisory_only: zones are order-cluster hypotheses, not predictions"


def _finite(v):
    return isinstance(v, int | float) and not isinstance(v, bool) and np.isfinite(v)


def atr_5m(bars: pd.DataFrame, period: int = 14) -> float | None:
    """Mean true range of the last `period` completed 5m bars."""
    if bars.empty or len(bars) < period + 1:
        return None
    tail = bars.tail(period + 1)
    high, low, close = tail.high.to_numpy(), tail.low.to_numpy(), tail.close.to_numpy()
    prev = close[:-1]
    tr = np.maximum(high[1:] - low[1:],
                    np.maximum(abs(high[1:] - prev), abs(low[1:] - prev)))
    value = float(tr.mean())
    return value if _finite(value) and value > 0 else None


def _rth(bars: pd.DataFrame) -> pd.DataFrame:
    minutes = bars.index.hour * 100 + bars.index.minute
    return bars.loc[(minutes >= 930) & (minutes < 1600)]


def build_levels(bars: pd.DataFrame, *, as_of, gex: dict | None = None,
                 min_gamma: float = 1e9, swing_sessions: int = 5,
                 max_swings: int = 8, expected_move: dict | None = None) -> dict:
    """Levels knowable strictly before `as_of` (ET-naive 5m OHLCV bars).

    Sources: prior RTH high/low/close, prior-day approximate OHLCV profile
    (POC/VAH/VAL), prior-day VWAP, floor pivots, confirmed swings over recent
    sessions, premarket extremes, the completed 15m opening range (only after
    09:45), round numbers, the option-implied expected-move band, and optional
    gamma strikes labelled with the snapshot clock.

    `expected_move` ({"points", "pct", "expiry", ...}) widens the round-number
    window to max(2%, 2x the implied 1-sigma move) and adds the +/-1-sigma band
    anchored on the prior close. It is a live-only input: no historical option
    chains exist locally, so the backtest runs without it.
    """
    as_of = pd.Timestamp(as_of)
    if as_of.tzinfo is not None:
        raise ValueError("as_of must be ET-naive")
    closed = bars.loc[bars.index < as_of]
    # After the close, the levels are FOR the next session: today's completed
    # RTH becomes the prior day, and today's premarket/opening range are stale.
    target = as_of.normalize()
    if as_of.hour * 100 + as_of.minute >= 1600:
        target += pd.Timedelta(days=1)
        while target.weekday() >= 5:
            target += pd.Timedelta(days=1)
    result = {"as_of": as_of.isoformat(), "target_session": target.date().isoformat(),
              "advisory": ADVISORY, "levels": [],
              "spot": None, "atr_5m": None, "prior_session": None,
              "inputs_last_bar": closed.index[-1].isoformat() if not closed.empty else None}
    if closed.empty:
        return result
    atr = atr_5m(closed)
    result["atr_5m"] = atr
    result["spot"] = float(closed.close.iloc[-1])
    tol = 0.15 * atr if atr else None
    levels: list[dict] = []

    def add(price, source, kind, *, strength=None, note=None, source_as_of=None):
        if not _finite(price) or price <= 0:
            return
        levels.append({"price": round(float(price), 2), "source": source,
                       "kind": kind, "zone": round(tol, 3) if tol else None,
                       "strength_atr": strength, "note": note,
                       "source_as_of": source_as_of or result["inputs_last_bar"]})

    rth = _rth(closed)
    prior_days = rth.loc[rth.index.normalize() < target]
    if not prior_days.empty:
        prior_date = prior_days.index[-1].normalize()
        prior = prior_days.loc[prior_days.index.normalize() == prior_date]
        result["prior_session"] = prior_date.date().isoformat()
        complete = len(prior) == 78 and prior.index[0].strftime("%H:%M") == "09:30"
        coverage = "complete_78_bars" if complete else "partial_observed_session"
        add(prior.high.max(), "prior_day", "resistance", note=coverage)
        add(prior.low.min(), "prior_day", "support", note=coverage)
        prior_close = float(prior.close.iloc[-1])
        add(prior_close, "prior_day", "pivot", note="prior close")
        vol = prior.volume.to_numpy(dtype=float)
        typical = (prior.high.to_numpy() + prior.low.to_numpy()
                   + prior.close.to_numpy()) / 3.0
        if vol.sum() > 0:
            add(float((typical * vol).sum() / vol.sum()), "prior_vwap", "pivot",
                note="prior session VWAP, execution benchmark")
        h, lo, c = float(prior.high.max()), float(prior.low.min()), prior_close
        pp = (h + lo + c) / 3.0
        rng = h - lo
        for price, kind, name in ((pp, "pivot", "PP"), (2 * pp - lo, "resistance", "R1"),
                                  (2 * pp - h, "support", "S1"),
                                  (pp + rng, "resistance", "R2"),
                                  (pp - rng, "support", "S2"),
                                  (h + 2 * (pp - lo), "resistance", "R3"),
                                  (lo - 2 * (h - pp), "support", "S3")):
            add(price, "floor_pivot", kind, note=f"floor pivot {name} (H/L/C arithmetic)")
        if expected_move and _finite(expected_move.get("points")):
            em = float(expected_move["points"])
            expiry = expected_move.get("expiry", "unknown expiry")
            add(prior_close + em, "expected_move", "resistance",
                note=f"+1σ implied move, {expiry} ATM straddle, anchor prior close")
            add(prior_close - em, "expected_move", "support",
                note=f"-1σ implied move, {expiry} ATM straddle, anchor prior close")
            result["expected_move"] = dict(expected_move)
        if atr:
            profile = observed_profile(prior, bin_size=max(0.01, atr / 10))
            if profile:
                for field, kind in (("poc", "pivot"), ("vah", "resistance"),
                                    ("val", "support")):
                    add(profile[field], "prior_profile", kind,
                        note=f"approximate OHLCV profile, {coverage}")
        window = rth.loc[rth.index.normalize() >= prior_date
                         - pd.Timedelta(days=swing_sessions * 2)].tail(swing_sessions * 78)
        if atr:
            for lv in detect_levels(window.high, window.low, atr)[:max_swings]:
                add(lv.price, "swing", "support" if lv.kind == DEMAND else "resistance",
                    strength=lv.strength, note="confirmed swing, 5m")

    today = closed.loc[closed.index.normalize() == target]
    minutes = today.index.hour * 100 + today.index.minute
    pre = today.loc[(minutes >= 400) & (minutes < 930)]
    if not pre.empty:
        add(pre.high.max(), "premarket", "resistance", note="observed premarket only")
        add(pre.low.min(), "premarket", "support", note="observed premarket only")
    opening = today.loc[(minutes >= 930) & (minutes < 945)]
    if len(opening) == 3 and opening.index[0].strftime("%H:%M") == "09:30":
        add(opening.high.max(), "opening_15m", "resistance")
        add(opening.low.min(), "opening_15m", "support")

    spot = result["spot"]
    step = 10.0 if spot > 300 else 5.0
    # On high-implied-move days a fixed 2% window can miss the round numbers
    # price actually reaches; scale it with the expected move when known.
    window = 0.02
    if expected_move and _finite(expected_move.get("pct")):
        window = max(window, 2.0 * float(expected_move["pct"]))
    first = int(np.floor(spot * (1 - window) / step))
    last = int(np.ceil(spot * (1 + window) / step))
    for k in range(first, last + 1):
        price = k * step
        if abs(price - spot) / spot <= window:
            add(price, "round_number", "pivot", note="psychological level, weakest source")

    if gex:
        stale = gex.get("ladder_stale") is not False
        clock = gex.get("ladder_as_of")
        rows = [r for r in gex.get("ladder") or []
                if isinstance(r, dict) and _finite(r.get("total"))
                and abs(r["total"]) >= min_gamma
                and _finite(r.get("strike"))
                and abs(r["strike"] - spot) / spot <= 0.03]
        # Keep only the strongest few of each sign near spot; the full ladder
        # would flood the table with strikes that are not reference levels.
        pos = sorted((r for r in rows if r["total"] > 0),
                     key=lambda r: -r["total"])[:3]
        neg = sorted((r for r in rows if r["total"] < 0),
                     key=lambda r: r["total"])[:3]
        for row in pos + neg:
            add(row.get("strike"), "gamma", "pivot",
                strength=None,
                note=("positive gamma (potential damping)" if row["total"] > 0
                      else "negative gamma (potential amplification)"),
                source_as_of=clock)
            levels[-1]["gamma_total"] = float(row["total"])
            levels[-1]["gamma_stale"] = stale

    # Merge same-zone duplicates, keeping the higher-priority source first.
    priority = {"prior_day": 0, "prior_profile": 1, "swing": 2, "premarket": 3,
                "opening_15m": 4, "prior_vwap": 5, "floor_pivot": 6,
                "expected_move": 7, "gamma": 8, "round_number": 9}
    levels.sort(key=lambda lv: (priority.get(lv["source"], 9), -abs(lv["price"] - spot)))
    merged: list[dict] = []
    merge_tol = 0.2 * atr if atr else 0.05
    for lv in levels:
        hit = next((m for m in merged if abs(m["price"] - lv["price"]) <= merge_tol), None)
        if hit is None:
            merged.append(lv)
        else:
            if lv["source"] not in hit["source"]:
                hit["source"] += "+" + lv["source"]
            # Keep gamma provenance even when the zone merges into a price
            # level, so the stale flag and snapshot clock are never lost.
            if "gamma_stale" in lv:
                hit["gamma_stale"] = lv["gamma_stale"]
                hit["gamma_total"] = lv.get("gamma_total")
                hit["gamma_as_of"] = lv.get("source_as_of")
    merged.sort(key=lambda lv: lv["price"])
    result["levels"] = merged
    return result


def display_levels(levels: list[dict], spot: float | None, atr: float | None,
                   *, enter_pct: float = 0.025, exit_pct: float = 0.035,
                   cluster_atr: float = 1.25, cap: int = 18,
                   previous=()) -> tuple[list[dict], set[float]]:
    """Condense the full level set for the context-window display.

    DISPLAY ONLY — never feeds scoring or the backtest. Three behaviors the
    trader asked for:
    - Cluster levels within ``cluster_atr``*ATR into one zone, keeping the
      most-sourced representative with merged source labels (29 raw rows
      became unreadable; confluence is the signal). Default 1.25 ATR: in a
      choppy session one ATR is a normal bounce, so levels closer than that
      describe the same zone. A cluster is anchored to its first level and
      never spans more than the tolerance, so a choppy range cannot collapse
      into one zone. Each zone reports its lo/hi span.
    - Hysteresis: a zone enters within ``enter_pct`` of spot and is RETAINED
      until it leaves ``exit_pct``, so a wall/POC being watched (650 gamma
      wall, 661/662 POC, 665 resistance) does not flicker out between
      refreshes just because price drifted or the engine re-derived it.
    - Cap at the ``cap`` nearest zones by distance.

    Returns (rows sorted by price, kept price set for the next call's
    ``previous``). Empty input -> ([], set()).
    """
    if not levels or not isinstance(spot, int | float) or spot <= 0:
        return [], set()
    tol = cluster_atr * atr if atr else 0.3
    ordered = sorted(levels, key=lambda lv: lv["price"])
    clusters: list[list[dict]] = []
    for lv in ordered:
        # Anchored to the cluster's FIRST level, not the previous one: chaining
        # let a run of levels 1 ATR apart collapse into one zone and hid the
        # real floor/ceiling (a 653.2 swing was merged into a "655.08" zone).
        if clusters and lv["price"] - clusters[-1][0]["price"] <= tol:
            clusters[-1].append(lv)
        else:
            clusters.append([lv])

    def source_count(lv: dict) -> int:
        return len(str(lv.get("source", "")).split("+"))

    zones: list[dict] = []
    for group in clusters:
        rep = max(group, key=lambda lv: (source_count(lv),
                                         lv.get("strength_atr") or 0))
        sources: list[str] = []
        for lv in group:
            for s in str(lv.get("source", "")).split("+"):
                if s and s not in sources:
                    sources.append(s)
        kinds = {lv.get("kind") for lv in group}
        zones.append({
            "price": rep["price"],
            "lo": min(lv["price"] for lv in group),
            "hi": max(lv["price"] for lv in group),
            "kind": rep["kind"] if len(kinds) == 1 else "zone",
            "dist": round(rep["price"] - spot, 2),
            "source": "+".join(sources[:4]),
            "strength_atr": rep.get("strength_atr"),
            "gamma_stale": any(lv.get("gamma_stale") for lv in group),
        })

    prev = {round(float(p), 2) for p in previous}
    kept = [z for z in zones
            if abs(z["dist"]) <= exit_pct * spot
            and (abs(z["dist"]) <= enter_pct * spot
                 or round(z["price"], 2) in prev)]
    kept.sort(key=lambda z: abs(z["dist"]))
    kept = kept[:cap]
    kept.sort(key=lambda z: z["price"])
    return kept, {round(z["price"], 2) for z in kept}


def score_session(levels: list[dict], session: pd.DataFrame, *, atr: float,
                  hold_atr: float = 0.5, window_bars: int = 6) -> list[dict]:
    """Score each level against one RTH session of 5m bars.

    touched: a bar's range intersected the level zone.
    held:    within `window_bars` bars of the touch (inclusive), a bar CLOSED
             `hold_atr` beyond the zone edge on the approach side first.
    broke:   a bar CLOSED `hold_atr` beyond the zone edge on the far side first.
    chop:    touched, neither close happened inside the window.
    Both outcomes use closes at the same distance on opposite sides, so the
    comparison is symmetric. A close back on the approach side is a rejection;
    a close through is a break. These are definitions to compare sources, not
    trade outcomes.
    """
    out = []
    tol = 0.15 * atr
    if session.empty:
        return [{"level": lv, "outcome": "no_session"} for lv in levels]
    opens = float(session.open.iloc[0])
    highs, lows, closes = (session[c].to_numpy() for c in ("high", "low", "close"))
    for lv in levels:
        p = lv["price"]
        touch = next((i for i in range(len(session))
                      if lows[i] <= p + tol and highs[i] >= p - tol), None)
        if touch is None:
            out.append({"level": lv, "outcome": "untouched"})
            continue
        from_above = opens >= p
        edge = hold_atr * atr + tol
        outcome = "chop"
        for j in range(touch, min(touch + window_bars + 1, len(session))):
            if from_above and closes[j] >= p + edge:
                outcome = "held"
                break
            if from_above and closes[j] <= p - edge:
                outcome = "broke"
                break
            if not from_above and closes[j] <= p - edge:
                outcome = "held"
                break
            if not from_above and closes[j] >= p + edge:
                outcome = "broke"
                break
        out.append({"level": lv, "outcome": outcome,
                    "first_touch": session.index[touch].isoformat()})
    return out
