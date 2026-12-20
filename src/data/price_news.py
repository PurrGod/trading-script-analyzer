"""Sharp intraday moves paired with temporally-coincident headlines.

Facts only. A "move" is an observed close-to-close change over a fixed bar
window, scaled by the session's completed-bar ATR. Headlines are matched by
publication time inside a window around the move. That is TIMING COINCIDENCE,
never proof of causation: RSS publication times lag the underlying event, a
headline printed after a move started cannot have triggered it, and plenty of
sharp moves are flow/positioning with no headline at all.

Inputs are the same Webull 5m RTH bars the context chart uses (ET-naive
timestamps are interpreted as ET). The last bar may still be forming: it is
excluded from the ATR estimate but its observed close may end a move.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _ts(value: Any) -> datetime:
    """Bar timestamp -> ET-aware datetime. Naive values are assumed ET."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


def detect_moves(
    bars: list,
    *,
    lookback: int = 3,
    min_atr: float = 0.5,
    atr_period: int = 14,
    max_moves: int = 6,
) -> list[dict[str, Any]]:
    """Find sharp close-to-close moves in chronological 5m bars.

    bars: sequence of (ts, open, high, low, close). A move triggers when
    |close[i] - close[i-lookback]| >= min_atr * ATR(atr_period, completed
    bars). Overlapping same-direction triggers merge into one episode ONLY
    while price keeps making new closing extremes — a slide that stops
    making new lows ends the episode even if price stays far below its
    start, so a bounce or later drift becomes its own episode instead of
    stretching the morning into one giant "move". Overlapping same-direction
    triggers without a new extreme are the sliding tail of the same move and
    are suppressed. The largest ``max_moves`` episodes by ATR multiple are
    returned, oldest first, with ISO ET start/end strings.
    """
    rows = [(_ts(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]))
            for b in bars]
    if len(rows) < lookback + 2:
        return []
    # ATR from completed bars only; the final bar may still be forming.
    completed = rows[:-1]
    trs = [max(cur[2] - cur[3], abs(cur[2] - prev[4]), abs(cur[3] - prev[4]))
           for prev, cur in zip(completed, completed[1:])]
    window = trs[-atr_period:]
    atr = sum(window) / len(window) if window else 0.0
    if atr <= 0:
        return []
    threshold = min_atr * atr

    episodes: list[dict[str, Any]] = []
    for i in range(lookback, len(rows)):
        delta = rows[i][4] - rows[i - lookback][4]
        if abs(delta) < threshold:
            continue
        direction = "down" if delta < 0 else "up"
        close = rows[i][4]
        if episodes:
            ep = episodes[-1]
            if i - lookback <= ep["_end_idx"]:
                # Trigger window overlaps the last episode.
                if ep["_dir"] == direction:
                    new_extreme = (close < ep["_min_close"] if direction == "down"
                                   else close > ep["_max_close"])
                    if new_extreme:
                        ep["_end_idx"] = i
                        ep["_min_close"] = min(ep["_min_close"], close)
                        ep["_max_close"] = max(ep["_max_close"], close)
                    # Without a new extreme this is the sliding tail of the
                    # same move, not a new episode.
                    continue
                # Opposite direction inside the window: a genuine reversal
                # (e.g. the bounce after a slide) starts its own episode.
        start_idx = i - lookback
        closes = [r[4] for r in rows[start_idx:i + 1]]
        episodes.append({"_start_idx": start_idx, "_end_idx": i, "_dir": direction,
                         "_min_close": min(closes), "_max_close": max(closes)})

    scored: list[tuple[float, dict[str, Any]]] = []
    for ep in episodes:
        s, e = ep["_start_idx"], ep["_end_idx"]
        net = rows[e][4] - rows[s][4]
        multiple = abs(net) / atr
        scored.append((multiple, {
            "start": rows[s][0].isoformat(),
            "end": rows[e][0].isoformat(),
            "direction": "down" if net < 0 else "up",
            "points": round(net, 2),
            "atr_multiple": round(multiple, 2),
            "low": round(min(r[3] for r in rows[s:e + 1]), 2),
            "high": round(max(r[2] for r in rows[s:e + 1]), 2),
        }))
    scored.sort(key=lambda sm: sm[0], reverse=True)
    kept = [m for _score, m in scored[:max_moves]]
    kept.sort(key=lambda m: m["start"])
    return kept


def correlate_moves(
    moves: list[dict[str, Any]],
    headlines: list[dict[str, Any]],
    *,
    window_minutes: float = 15.0,
    max_per_move: int = 3,
) -> list[dict[str, Any]]:
    """Attach headlines published within +/-window_minutes of each move.

    The window spans [move start - window, move end + window]. Headlines are
    ordered by proximity to the move START (the onset is what a catalyst
    would precede or coincide with). ``offset_min`` is publication minus
    start: negative means published before the move began. Unknown
    publication times are skipped — they cannot be placed on the timeline.
    """
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    for h in headlines:
        try:
            pub = datetime.fromisoformat(str(h.get("published") or ""))
            if pub.tzinfo is None:
                continue
            parsed.append((pub.astimezone(ET), h))
        except (TypeError, ValueError):
            continue

    out: list[dict[str, Any]] = []
    for m in moves:
        start, end = _ts(m["start"]), _ts(m["end"])
        lo = start.timestamp() - window_minutes * 60
        hi = end.timestamp() + window_minutes * 60
        near = [(pub, h) for pub, h in parsed if lo <= pub.timestamp() <= hi]
        near.sort(key=lambda ph: (abs(ph[0].timestamp() - start.timestamp()),
                                  -ph[0].timestamp()))
        attached = []
        for pub, h in near[:max_per_move]:
            offset = (pub.timestamp() - start.timestamp()) / 60.0
            attached.append({
                "title": h.get("title", ""),
                "source": h.get("source", ""),
                "published": h.get("published", ""),
                "published_et": pub.strftime("%Y-%m-%d %H:%M ET"),
                "offset_min": round(offset, 1),
            })
        out.append({**m, "headlines": attached})
    return out


def merge_headline_pool(
    pool: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    max_age_hours: float = 4.0,
    cap: int = 400,
) -> dict[str, dict[str, Any]]:
    """Retain recent headlines for move correlation, keyed by normalized title.

    Display ranking changes constantly; the pool keeps a story pairable with
    its coincident move after it drops off the ranked list. Returns a new
    dict pruned to ``max_age_hours`` and ``cap`` (newest publication first).
    Undated items are kept (they cannot be correlated, but may gain a date
    on a later fetch).
    """
    from datetime import UTC, datetime, timedelta

    merged = dict(pool)
    for h in rows:
        key = " ".join(str(h.get("title", "")).casefold().split())
        if key:
            merged[key] = dict(h)
    cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
    kept: list[tuple[str, dict[str, Any]]] = []
    for key, h in merged.items():
        try:
            pub = datetime.fromisoformat(str(h.get("published") or ""))
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=UTC)
            if pub < cutoff:
                continue
        except (TypeError, ValueError):
            pass
        kept.append((key, h))
    kept.sort(key=lambda kh: str(kh[1].get("published") or ""), reverse=True)
    return dict(kept[:cap])


def move_news(
    prices: dict[str, Any],
    headlines: list[dict[str, Any]],
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Detect + correlate for every symbol in a gathered prices payload.

    prices: {"bars": {SYMBOL: [bars...]}, ...} as produced by
    scripts.live_context.gather_prices. Returns episodes newest-end first,
    each tagged with its symbol. Never raises on a single bad symbol.
    """
    out: list[dict[str, Any]] = []
    for symbol, bars in (prices.get("bars") or {}).items():
        try:
            moves = detect_moves(bars, **{k: v for k, v in kwargs.items()
                                          if k in ("lookback", "min_atr",
                                                   "atr_period", "max_moves")})
            correlated = correlate_moves(
                moves, headlines,
                **{k: v for k, v in kwargs.items()
                   if k in ("window_minutes", "max_per_move")})
        except Exception:
            continue
        out.extend({"symbol": symbol, **m} for m in correlated)
    out.sort(key=lambda m: m["end"], reverse=True)
    return out


def price_since(bars: list, published: str | None) -> dict[str, Any] | None:
    """Move since the 5m bar containing a publication time, from observed bars.

    Reference is the OPEN of the bar that contains the publication time (the
    publication instant is not a traded price). ``pts`` is the latest observed
    close minus that open. Returns None if the time is unparseable or no bar
    contains it. Facts only: a number after a headline is not its cause.
    """
    if not bars or not published:
        return None
    try:
        pub = _ts(published)
        rows = [(_ts(b[0]), float(b[1]), float(b[4])) for b in bars]
    except (TypeError, ValueError, IndexError):
        return None
    containing = [r for r in rows if r[0] <= pub < r[0] + timedelta(minutes=5)]
    if not containing:
        return None
    start, open_px, _close = containing[-1]
    last = rows[-1][2]
    return {"bar_ts": start.strftime("%H:%M"), "ref_open": round(open_px, 2),
            "last": round(last, 2), "pts": round(last - open_px, 2)}

