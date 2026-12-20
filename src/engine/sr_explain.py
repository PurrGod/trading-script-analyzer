"""Zone attribution: measured evidence for WHY a price zone mattered.

Facts (touches, volume, gamma ladder stats, pre-open confluence) are separated
from interpretation (dealer damping, order clustering). Nothing here claims a
level will hold again; it explains what happened and which mechanisms are
consistent with it.
"""

from __future__ import annotations

from datetime import datetime, time

import numpy as np
import pandas as pd


def _finite(v):
    return isinstance(v, int | float) and not isinstance(v, bool) and np.isfinite(v)


def touch_episodes(session: pd.DataFrame, price: float, tol: float) -> list[dict]:
    """Group consecutive zone-touching bars into episodes.

    Approach side comes from the close BEFORE the episode (session open for
    the first bar), so a gap into the zone still has a defined side.
    """
    if session.empty or not _finite(tol) or tol <= 0:
        return []
    lows, highs = session.low.to_numpy(), session.high.to_numpy()
    closes = session.close.to_numpy()
    inside = (lows <= price + tol) & (highs >= price - tol)
    episodes = []
    i = 0
    while i < len(session):
        if not inside[i]:
            i += 1
            continue
        start = i
        while i + 1 < len(session) and inside[i + 1]:
            i += 1
        ref = closes[start - 1] if start > 0 else float(session.open.iloc[0])
        episodes.append({"start": start, "end": i,
                         "from_above": bool(ref >= price),
                         "first_ts": session.index[start].isoformat(),
                         "last_ts": session.index[i].isoformat()})
        i += 1
    return episodes


def classify_episode(session: pd.DataFrame, ep: dict, price: float, *,
                     atr: float, tol: float, hold_atr: float = 0.5,
                     window: int = 6) -> str:
    """Symmetric close-based outcome, same definition as sr_levels scoring."""
    closes = session.close.to_numpy()
    edge = tol + hold_atr * atr
    for j in range(ep["start"], min(ep["end"] + window + 1, len(session))):
        if ep["from_above"]:
            if closes[j] >= price + edge:
                return "held"
            if closes[j] <= price - edge:
                return "broke"
        else:
            if closes[j] <= price - edge:
                return "held"
            if closes[j] >= price + edge:
                return "broke"
    return "chop"


def gamma_at_strike(rows: list[dict], strike: float, day: str) -> dict | None:
    """Session stats for one strike from watch's 5s archive records.

    Only RTH frames with a FRESH ladder are used; stale carryover (e.g. the
    prior session's end-of-day map before the open) is excluded. Units are
    dollar_gex_1pct (verified 2026-11-16: same-clock ladder sums equal the
    aggregate exactly; mapa_gamma declares the unit; BS dimensional check);
    totals are scaled to bn for display.
    """
    totals, stamps = [], []
    for rec in rows:
        try:
            ts = datetime.fromisoformat(str(rec.get("ts")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.date().isoformat() != day or not (time(9, 30) <= ts.time() < time(16, 0)):
            continue
        if rec.get("ladder_stale") is not False:
            continue
        for bar in rec.get("ladder") or []:
            if isinstance(bar, dict) and bar.get("strike") == strike \
                    and _finite(bar.get("total")):
                totals.append(float(bar["total"]))
                stamps.append(ts.isoformat())
    if not totals:
        return None
    arr = np.asarray(totals)
    signs = np.sign(arr)
    flips = int((signs[1:] != signs[:-1]).sum()) if len(signs) > 1 else 0
    return {"strike": strike, "frames": len(totals),
            "first_bn": round(totals[0] / 1e9, 3), "last_bn": round(totals[-1] / 1e9, 3),
            "min_bn": round(float(arr.min()) / 1e9, 3),
            "max_bn": round(float(arr.max()) / 1e9, 3),
            "median_bn": round(float(np.median(arr)) / 1e9, 3),
            "sign_flips": flips, "first_ts": stamps[0], "last_ts": stamps[-1],
            "units": "bn = dollar_gex_1pct / 1e9 (verified 2026-11-16), 5s sampling"}


def zone_evidence(session: pd.DataFrame, price: float, *, atr: float,
                  tol: float | None = None, archive_rows: list[dict] | None = None,
                  day: str | None = None, preopen_levels: list[dict] | None = None,
                  chain_rows: list[dict] | None = None) -> dict:
    """Compose measured evidence for one zone. Interpretation is added by the
    caller and must stay labelled as hypothesis."""
    tol = tol if tol and tol > 0 else 0.15 * atr
    eps = touch_episodes(session, price, tol)
    outcomes = [classify_episode(session, ep, price, atr=atr, tol=tol) for ep in eps]
    touch_idx = sorted({i for ep in eps for i in range(ep["start"], ep["end"] + 1)})
    vol_ratio = None
    if touch_idx and "volume" in session and session.volume.sum() > 0:
        touch_vol = float(session.volume.iloc[touch_idx].mean())
        sess_vol = float(session.volume.mean())
        vol_ratio = round(touch_vol / sess_vol, 2) if sess_vol > 0 else None
    confluence = []
    for lv in preopen_levels or []:
        if abs(lv["price"] - price) <= max(tol, 0.2 * atr):
            confluence.append({"price": lv["price"], "source": lv["source"],
                               "kind": lv["kind"]})
    gamma = gamma_at_strike(archive_rows or [], float(round(price)), day) if day else None
    # Nearest approach even when nothing touched: a level can be front-run.
    nearest = None
    if not session.empty:
        lows, highs = session.low.to_numpy(), session.high.to_numpy()
        gap = np.where(lows > price + tol, lows - (price + tol),
                       np.where(highs < price - tol, (price - tol) - highs, 0.0))
        i = int(gap.argmin())
        nearest = {"gap_points": round(float(gap[i]), 3),
                   "gap_atr": round(float(gap[i]) / atr, 3) if atr else None,
                   "ts": session.index[i].isoformat(),
                   "bar_low": float(lows[i]), "bar_high": float(highs[i])}
    return {"price": price, "zone": round(tol, 3), "atr_5m": round(atr, 3),
            "episodes": len(eps), "touch_bars": len(touch_idx),
            "outcomes": {k: outcomes.count(k) for k in ("held", "broke", "chop")},
            "episode_detail": [dict(ep, outcome=o) for ep, o in zip(eps, outcomes)],
            "touch_volume_vs_session": vol_ratio,
            "first_touch": eps[0]["first_ts"] if eps else None,
            "last_touch": eps[-1]["last_ts"] if eps else None,
            "nearest_approach": nearest,
            "preopen_confluence": confluence, "gamma": gamma,
            "options": chain_rows or []}
