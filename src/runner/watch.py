"""Live signal feed — prints ScalpMasterV3 signals as they fire, with reasoning.

Usage:
    python -m src.runner.main watch                    # live feed, updates as the day runs
    python -m src.runner.main watch --replay           # print the latest session at once
    python -m src.runner.main watch --replay --date 2026-10-05   # a specific past day
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pandas as pd

from src.data.brief_state import BriefState, load_brief_state, signal_alignment
from src.data.gexfocus import PREMIUM_SIDE_KEYS
from src.engine.edge_stats import EdgeStats
from src.logging_config import get_logger

logger = get_logger(__name__)

# Historical edge table (built by scripts/build_edge_stats.py)
_EDGE = EdgeStats()

# ANSI colors
C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "red": "\033[91m", "yellow": "\033[93m",
    "blue": "\033[94m", "cyan": "\033[96m", "grey": "\033[90m", "white": "\033[97m",
    "bg_green": "\033[42m", "bg_red": "\033[41m", "bg_yellow": "\033[43m",
    "bg_blue": "\033[44m",
}

SIG_COLOR = {
    "CALL_FADE": C["green"], "PUT_FADE": C["red"],
    "CALL_BREAKOUT": C["blue"], "PUT_BREAKOUT": C["yellow"],
    # Confirmed (held) range breaks — bright variants so they stand out.
    "CALL_BREAKOUT_CONFIRMED": C["cyan"], "PUT_BREAKOUT_CONFIRMED": C["cyan"],
}

SIGNAL_MAX_AGE_MIN = 5.0
"""Live mode: do not emit signals whose bar is older than this.

The detector re-runs over the WHOLE session's bars on every poll (it needs the
full history for the indicators). Without a recency gate, bars hours old get
handed back as "signals" whenever the rolling bar window shifts and a
confirmed-breakout condition re-satisfies — so the feed and the audit log fill
with premarket / stale bar timestamps written in real time. Historical replay
(live=False) is unaffected and still shows every signal.
"""

LIVE_WINDOW_MIN = 2.0
"""A signal whose bar is within this many minutes of now is tagged LIVE.

Anything older was re-derived from a past bar on a later poll — shown for
awareness only, never as a fresh entry.
"""


def gex_alignment(stype: str, ctx: dict) -> dict | None:
    """Compare the signal direction against the LIVE gamma structure.

    The signal card's `regime` field is the PRICE regime (trending_up etc),
    which is a different thing from the GEX regime. A card could therefore say
    "Regime-aligned (PUT_BREAKOUT in trending_down)" while the gamma ladder was
    strongly positive — the exact contradiction that made the output look
    inconsistent.

    Returns None when there is no usable GEX, otherwise:
        shape_pos / shape_neg   counts within +/-5 of spot
        label                   "positive" | "negative" | "mixed"
        verdict                 "agrees" | "conflicts" | "neutral"
        note                    one line explaining the relationship
    """
    gex = ctx.get("gex") or {}
    ladder = gex.get("ladder") or []
    spot = gex.get("gex_spot") or ctx.get("gex_spot")
    if not ladder or not isinstance(spot, (int, float)) or gex.get("_stale"):
        return None

    near = [b for b in ladder
            if isinstance(b.get("strike"), (int, float))
            and abs(b["strike"] - spot) <= 5.0
            and isinstance(b.get("total"), (int, float))]
    if not near:
        return None

    n_pos = sum(1 for b in near if b["total"] > 0)
    n_neg = sum(1 for b in near if b["total"] < 0)
    if n_pos >= 3 * max(1, n_neg):
        label = "positive"
    elif n_neg >= 3 * max(1, n_pos):
        label = "negative"
    else:
        label = "mixed"

    is_call = "CALL" in stype.upper()
    is_fade = "FADE" in stype.upper()

    # Positive gamma dampens, so it favours FADES and works against
    # BREAKOUTS in either direction. Negative gamma amplifies, so it favours
    # breakouts. The fade direction itself matters less than breakout vs fade.
    if label == "mixed":
        verdict = "neutral"
        note = (f"shape {n_pos}pos/{n_neg}neg — mixed, no gamma edge "
                f"either way")
    elif label == "positive":
        # positive gamma: fades agree, breakouts conflict
        agrees = is_fade
        verdict = "agrees" if agrees else "conflicts"
        note = (f"shape {n_pos}pos/{n_neg}neg (positive, dampening) — "
                + ("fade fits the pin" if agrees
                   else f"{stype} fights the dealer bid; dampened gamma "
                        "caps breakouts"))
    else:  # negative gamma: breakouts agree, fades conflict
        agrees = not is_fade
        verdict = "agrees" if agrees else "conflicts"
        note = (f"shape {n_pos}pos/{n_neg}neg (negative, amplifying) — "
                + ("breakout fits the acceleration" if agrees
                   else f"{stype} fights the dealer selling"))

    return {"shape_pos": n_pos, "shape_neg": n_neg, "label": label,
            "verdict": verdict, "note": note}


def gex_asymmetry(ctx: dict) -> dict | None:
    """Sum gamma above vs below spot to expose direction skew.

    A ladder can be "9 pos / 1 neg" on count and still be 8:1 weighted to one
    side. Count alone missed that; this is the check that would have blocked a
    PUT breakout taken into +24bn of overhead gamma.
    """
    gex = ctx.get("gex") or {}
    ladder = gex.get("ladder") or []
    spot = gex.get("gex_spot") or ctx.get("gex_spot")
    if not ladder or not isinstance(spot, (int, float)) or gex.get("_stale"):
        return None

    above = sum(b["total"] for b in ladder
                if isinstance(b.get("strike"), (int, float))
                and isinstance(b.get("total"), (int, float))
                and spot < b["strike"] <= spot + 9)
    below = sum(b["total"] for b in ladder
                if isinstance(b.get("strike"), (int, float))
                and isinstance(b.get("total"), (int, float))
                and spot - 9 <= b["strike"] < spot)

    denom = max(abs(above), abs(below), 1.0)
    ratio = above / denom
    if ratio >= 0.6:
        skew, phrase = "up", "heavily loaded ABOVE"
    elif ratio <= -0.6:
        skew, phrase = "down", "heavily loaded BELOW"
    else:
        skew, phrase = "balanced", "balanced"
    return {"above": above, "below": below, "ratio": ratio,
            "skew": skew, "phrase": phrase}


# NET GEX rate-of-change thresholds (bn/min). A move is "out of fuel" when the
# derivative of net gamma rolls over — the LEVEL alone cannot show this.
VELOCITY_FADE = -0.25
VELOCITY_BUILD = 0.25


def gex_velocity_read(stype: str, ctx: dict) -> tuple[bool, str] | None:
    """Turn NET GEX rate-of-change into a 'fuel' line for THIS signal.

    Velocity is the *derivative* of NET GEX: it says whether dealer gamma is
    being CREATED (a move igniting) or BLED OFF (a move losing its driver),
    which the level alone cannot show. This is the tell missed on 2026-11-02:
    the 10:30 top printed velocity +0.039 → +0.001 → −0.018 (bn/min) while
    price stalled at the 700 wall — the fuel was gone minutes before the fade.

    Polarity is direction-aware: a bleeding driver starves a BREAKOUT but is
    exactly what a FADE wants. Returns None when there is no usable reading,
    else (is_favorable, text).
    """
    gex = ctx.get("gex") or {}
    if gex.get("_stale", True):
        return None
    vel = gex.get("gex_velocity")
    if not isinstance(vel, (int, float)) or isinstance(vel, bool):
        return None
    samples = gex.get("gex_velocity_samples") or 0
    window = gex.get("gex_velocity_window") or 0
    if samples < 3 or window < 60:
        return None

    is_fade = "FADE" in stype.upper()
    if vel <= VELOCITY_FADE:
        # Driver bleeding off: a breakout loses fuel, a fade gains it.
        tail = ("the extreme is losing its driver — fade edge improving"
                if is_fade else
                "the move is losing its driver — tighten, do not add")
        return (is_fade, f"Fuel fading: NET GEX {vel:+.2f}bn/min — dealer gamma "
                         f"bleeding off; {tail}")
    if vel >= VELOCITY_BUILD:
        tail = ("the move is accelerating — a fade gets run over"
                if is_fade else "the move has a driver")
        return (not is_fade, f"Fuel building: NET GEX {vel:+.2f}bn/min — new "
                             f"gamma arriving; {tail}")
    return (True, f"Fuel flat: NET GEX {vel:+.2f}bn/min — no ignition either way")


def explain_setup(stype: str, ctx: dict,
            gex_snapshot: dict | None = None) -> tuple[str, list[str]]:
    """Verdict + reasons. Baseline logic, then the experimental gates.

    The baseline verdict is regime/momentum-driven. Under
    `SCORING_PROFILE=experimental` two extra gates are applied on top (see
    `_apply_experimental`), so the card's TAKE/SKIP reflects the proposed
    thesis instead of only the score changing.
    """
    verdict, reasons = _explain_core(stype, ctx, gex_snapshot)
    if ctx.get("scoring_profile") == "experimental":
        verdict, reasons = _apply_experimental(stype, ctx, verdict, reasons)
    return verdict, reasons


def explain(stype: str, ctx: dict, gex_snapshot: dict | None = None):
    """New signals expose one final action; legacy records retain their setup output."""
    if ctx.get("decision_policy") == "momentum_v1":
        from src.engine.decision import decide, decision_reasons

        final = ctx.get("final_decision") or decide(stype, ctx)
        return final["verdict"], decision_reasons(final)
    setup, reasons = explain_setup(stype, ctx, gex_snapshot)
    if ctx.get("decision_policy") != "risk_v2":
        return setup, reasons
    from src.engine.veto import final_action

    final = final_action(stype, ctx, setup_verdict=setup)
    reasons.insert(0, (final["verdict"] == "TAKE", f"Final entry: {final['reason']}"))
    return final["verdict"], reasons


def _apply_experimental(stype: str, ctx: dict, verdict: str,
                        reasons: list) -> tuple[str, list]:
    """The two experimental gates, applied to the baseline verdict.

    1. Extended entry on a BREAKOUT → SKIP. The measured "last candle": a
       breakout fired >= 1.5 ATR from the mean returned -5.6 bps vs +2.8 not
       extended. Fades are exempt — fading an extreme is the point.
    2. Pinning gamma on a BREAKOUT → downgrade one level. Breakouts need
       amplifying (negative-shape) gamma; mixed/positive caps them
       (-12.4 vs -2.2 bps measured).
    """
    from src.engine.scoring import EXTENSION_STRONG_ATR

    is_breakout = "BREAKOUT" in stype
    is_fade = "FADE" in stype
    ext = ctx.get("entry_extension_atr")
    gex = ctx.get("gex") or {}
    shape = gex.get("gex_shape") if not gex.get("_stale", True) else None

    if is_breakout and isinstance(ext, (int, float)) and not isinstance(ext, bool) \
            and ext >= EXTENSION_STRONG_ATR:
        reasons.append((False,
                        f"Entry already {ext:.1f}x ATR from the mean — this is the "
                        f"last candle of the move (measured −5.6 vs +2.8 bps)"))
        if ctx.get("decision_policy") == "risk_v2":
            return ("SKIP" if verdict == "SKIP" else "CAUTION"), reasons
        return "SKIP", reasons

    if (ctx.get("decision_policy") != "risk_v2" and is_breakout
            and shape in ("mixed", "positive") and verdict == "TAKE"):
        reasons.append((False,
                        f"Pinning gamma ({shape} shape) caps breakouts "
                        f"(measured −12.4 bps) — held to CAUTION"))
        return "CAUTION", reasons

    if is_fade and shape == "negative" and verdict in ("TAKE", "CAUTION"):
        reasons.append((False,
                        "Fade in amplifying (negative) gamma — counter to the "
                        "dealer reflex; held to CAUTION"))
        return "CAUTION", reasons

    return verdict, reasons


def _explain_core(stype: str, ctx: dict,
                  gex_snapshot: dict | None = None) -> tuple[str, list[str]]:
    """Return (verdict, reasons) — regime-aware, momentum-only.

    Core rule: only regime-ALIGNED breakouts carry a real directional edge.
    Chop, counter-trend, and fades are noise.

    - CALL_BREAKOUT + trending_up  → aligned (buyers in control, momentum up)
    - PUT_BREAKOUT + trending_down → aligned (sellers in control, momentum down)
    - anything else → SKIP (chop / counter-trend / no edge)

    Aligned signals use a data-driven verdict. Exit guide: 2×ATR stop, 60-min max.
    """
    is_call = "CALL" in stype
    is_breakout = "BREAKOUT" in stype
    is_fade = "FADE" in stype
    regime = ctx.get("regime", "choppy")
    session = ctx.get("session", "")
    at_level = ctx.get("at_level")
    score = ctx.get("score", 0)
    tier = ctx.get("tier", "C")
    above_vwap = ctx.get("above_vwap")

    reasons: list[tuple[bool, str]] = []

    # ── Volume gate: a signal into a dying tape has no fuel. This is the one
    #    factor that forces SKIP regardless of regime, because the tick-quality
    #    work showed the failing calls share exactly this signature. ──
    vol_skip = ctx.get("volume_skip_reason")
    if vol_skip:
        reasons.append((False, vol_skip))
        return "SKIP", reasons

    # ── Fades: mean-reversion edge ONLY in a range; counter-trend in a trend ──
    if is_fade:
        if regime == "choppy":
            reasons.append((True, "Fade in a RANGE — mean reversion works here (measured +$0.02–0.03/share @30min)"))
            reasons.append((True, "Fade the EXTREME: CALL_FADE at RSI<30/support · PUT_FADE at RSI>70/resistance"))
            reasons.append((False, "Only in balance — small size, exit fast, don't hold against a breakout"))
            return "CAUTION", reasons
        if regime in ("trending_up", "trending_down"):
            reasons.append((False, f"Fade AGAINST a {regime} trend — counter-trend trap (measured −$0.06 to −$0.08/share)"))
            return "SKIP", reasons
        reasons.append((False, "Transitioning — no clean range to fade"))
        return "SKIP", reasons

    # ── Alignment: regime OR momentum agrees with the breakout direction ──
    mstate = str(ctx.get("momentum", "")).strip()
    mom_aligned = (is_call and mstate == "building up") or (not is_call and mstate == "building down")
    reg_aligned = (is_call and regime == "trending_up") or (not is_call and regime == "trending_down")
    aligned = reg_aligned or mom_aligned

    if is_breakout and not aligned:
        if regime == "choppy":
            reasons.append((False, "Chop — no trend AND no momentum building (coin flip ~41%)"))
        elif regime == "transitioning":
            reasons.append((False, "Transitioning — trend just broke, no confirmation yet"))
        else:
            reasons.append((False, f"Counter-trend breakout — against the {regime} momentum"))
        return "SKIP", reasons

    # ── ALIGNED breakout (regime and/or momentum) — the real edge ──
    if reg_aligned and mom_aligned:
        reasons.append((True, "Regime AND momentum aligned — strongest setup (measured +$0.05–0.06/share)"))
    elif mom_aligned:
        reasons.append((True, "Momentum building — clean push out of chop (measured +$0.063/share @30min)"))
    else:
        reasons.append((True, f"Regime-aligned ({stype} in {regime}) — measured +$0.038/share"))
    reasons.append((True, "Exit: ▶ stop 2×ATR · 60-min max · same-day only"))

    # Level boost
    if at_level is True:
        reasons.append((True, "At a FRESH supply/demand level — edge boost (~1.8×)"))
    elif at_level is False:
        reasons.append((False, "Open space — no level confluence"))

    # VWAP
    if above_vwap is not None:
        vwap_ok = (is_call and above_vwap) or (not is_call and not above_vwap)
        reasons.append((vwap_ok, "Aligned with VWAP" if vwap_ok else "Against VWAP"))

    # Score
    if tier == "A":
        reasons.append((True, f"Score {score} — tier A"))
    elif tier == "B":
        reasons.append((True, f"Score {score} — tier B"))
    else:
        reasons.append((False, f"Score {score} — tier C"))

    # ── GEX alignment: the gamma structure, which the price regime hides ──
    # When replaying a stored signal, `gex_snapshot` carries the ladder as it
    # was at detection time. Without it the card would read live state and a
    # 10:00 signal would show 13:30's gamma.
    gex_for_display = ctx
    if gex_snapshot:
        gex_for_display = {"gex": {
            "_stale": False,
            "gex_spot": gex_snapshot.get("price"),
            "ladder": gex_snapshot.get("ladder") or [],
        }}
    align = gex_alignment(stype, gex_for_display)
    if align is not None:
        if align["verdict"] == "agrees":
            reasons.append((True, f"GEX agrees: {align['note']}"))
        elif align["verdict"] == "conflicts":
            reasons.append((False, f"GEX conflicts: {align['note']}"))
        else:
            reasons.append((False, align["note"]))

    # ── Asymmetry: count can be balanced while the weight is not ──
    asym = gex_asymmetry(gex_for_display)
    if asym is not None:
        above_bn = asym["above"] / 1e9
        below_bn = asym["below"] / 1e9
        if not is_fade and asym["skew"] == "up" and not is_call:
            reasons.append(
                (False, f"GEX skew: {above_bn:+.1f}bn above vs "
                        f"{below_bn:+.1f}bn below — a PUT fights the load"))
        elif not is_fade and asym["skew"] == "down" and is_call:
            reasons.append(
                (False, f"GEX skew: {above_bn:+.1f}bn above vs "
                        f"{below_bn:+.1f}bn below — a CALL fights the load"))
        elif asym["skew"] != "balanced":
            reasons.append(
                (True, f"GEX skew: {above_bn:+.1f}bn above vs "
                       f"{below_bn:+.1f}bn below — {asym['phrase']}"))

    # ── Fuel: the rate of change of NET GEX. A move whose driver is bleeding
    #    off is the recurring "gave it back" trap — the level still looks fine
    #    while the fuel is gone. Surface it as a first-class reason. ──
    vel_read = gex_velocity_read(stype, ctx)
    if vel_read is not None:
        vel_ok, vel_text = vel_read
        reasons.append((vel_ok, vel_text))

    # Verdict: momentum-aligned is the strongest setup (measured +$0.063/share).
    pos_count = sum(1 for p, _ in reasons if p)
    neg_count = sum(1 for p, _ in reasons if not p)
    if mom_aligned:
        verdict = "TAKE"
    elif tier == "A" or (tier == "B" and pos_count >= neg_count):
        verdict = "TAKE"
    else:
        verdict = "CAUTION"

    # A GEX conflict on a breakout downgrades TAKE -> CAUTION. The detector
    # measures momentum only; when the gamma ladder says the trade fights the
    # dealer book, that is material and must not be silently ignored.
    if verdict == "TAKE" and align is not None \
            and align["verdict"] == "conflicts" and not is_fade:
        verdict = "CAUTION"

    # A breakout whose gamma fuel is bleeding off also downgrades TAKE ->
    # CAUTION: the driver is leaving. Fades are exempt — a bleeding driver is
    # exactly what a fade wants, so the polarity is already handled above.
    if (verdict == "TAKE" and not is_fade and vel_read is not None
            and vel_read[0] is False):
        verdict = "CAUTION"

    return verdict, reasons


def _freshness_tag(bar_ts) -> tuple[str, float | None]:
    """Classify a signal as LIVE or RE-DERIVED by how old its bar is.

    Returns (tag, age_minutes). LIVE means the bar just closed (within the
    live polling window); anything older was re-discovered on a later poll
    and is informational only — never a fresh entry.
    """
    if bar_ts is None:
        return f"{C['dim']}○ UNKNOWN{C['reset']}", None
    # Bar timestamps are naive ET (from _standardize_df); compare in ET.
    now_et = pd.Timestamp.now(tz="US/Eastern").tz_localize(None)
    try:
        age = (now_et - pd.Timestamp(bar_ts)).total_seconds() / 60.0
    except Exception:
        return f"{C['dim']}○ UNKNOWN{C['reset']}", None
    if age <= LIVE_WINDOW_MIN:
        return f"{C['bg_green']}{C['white']} ● LIVE {C['reset']}", age
    return f"{C['bg_yellow']}{C['white']} ○ RE-DERIVED {C['reset']}", age


# ---------------------------------------------------------------------------
# Power-hour card — the last-hour pin/vacuum watch (see src/engine/power_hour.py)
# ---------------------------------------------------------------------------
_POWER_HOUR_TRACKER = None


def _power_hour_tracker():
    """One process-wide tracker is enough; it is keyed by symbol+date."""
    global _POWER_HOUR_TRACKER
    if _POWER_HOUR_TRACKER is None:
        from src.engine.power_hour import PowerHourTracker

        _POWER_HOUR_TRACKER = PowerHourTracker(max_snapshots=1500)
    return _POWER_HOUR_TRACKER


def _power_hour_bar(ts) -> bool:
    """True when an ET bar time falls inside the last-hour watch window."""
    from src.engine.power_hour import in_window

    try:
        stamp = pd.Timestamp(ts)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("America/New_York")
        else:
            stamp = stamp.tz_convert("America/New_York")
        return bool(stamp.weekday() < 5 and in_window(stamp))
    except (ValueError, TypeError):
        return False


def _power_hour_card(symbol, df, gex_ctx, *, now=None):
    """Build the specialized card record, or None when there is nothing to say.

    Live-only, inside the last hour, and only when the pin/vacuum geometry is
    present and has changed. It is a WATCH card: no TAKE/SKIP and it never
    authorizes an entry — the trader reads the geometry.
    """
    from src.config import settings

    if not settings.signal_power_hour or df is None or df.empty:
        return None
    if not gex_ctx or gex_ctx.get("_stale"):
        return None
    ladder = gex_ctx.get("ladder") or []
    if not ladder:
        return None

    clock = pd.Timestamp.now(tz="America/New_York") if now is None else pd.Timestamp(now)
    if clock.tzinfo is None:
        clock = clock.tz_localize("America/New_York")
    else:
        clock = clock.tz_convert("America/New_York")

    price = float(df["close"].iloc[-1])

    def _last(col, positive=False):
        if col not in df.columns:
            return None
        value = df[col].iloc[-1]
        if pd.isna(value) or (positive and value <= 0):
            return None
        return float(value)

    vwap = _last("vwap")
    atr = _last("atr5", positive=True)
    above_vwap = None
    if "above_vwap" in df.columns and pd.notna(df["above_vwap"].iloc[-1]):
        above_vwap = bool(df["above_vwap"].iloc[-1])

    bn = [{"strike": b["strike"], "total": b["total"] / 1e9}
          for b in ladder if isinstance(b, dict)
          and isinstance(b.get("strike"), int | float)
          and isinstance(b.get("total"), int | float)]

    tracker = _power_hour_tracker()
    read = tracker.assess(symbol=symbol, now=clock, price=price, ladder=bn,
                          target=vwap, target_kind="vwap", atr=atr,
                          above_vwap=above_vwap)
    if not read.active or not tracker.should_emit(symbol, clock, read):
        return None

    verdict = "RELEASE" if read.releasing else "WATCH"
    ctx = {
        "decision_policy": "power_hour",
        "signal_stream": "power_hour",
        "setup_kind": "power_hour",
        "regime": gex_ctx.get("gex_regime"),
        "power_hour": read.as_dict(),
        "entry_decision": "WATCH",
        "entry_reason": read.summary(),
        "final_decision": {
            "policy": "power_hour", "verdict": verdict,
            "entry_decision": "WATCH", "stream": "power_hour",
            "validation": "unvalidated", "reason": read.summary(),
            "direction": read.direction,
        },
        "gex": gex_ctx,
    }
    return {
        "symbol": symbol,
        "time": clock.strftime("%H:%M"),
        "bar_ts": clock.floor("s"),
        "generated_at": datetime.now(UTC),
        "type": "POWER_HOUR",
        "price": price,
        "ctx": ctx,
    }


def _power_hour_visible_only(signal) -> bool:
    """After 15:00 ET (weekday) the only NEW card is the power-hour card."""
    from src.config import settings

    ctx = signal.get("ctx") or {}
    if ctx.get("signal_stream") == "power_hour":
        return True
    if not (settings.signal_power_hour and settings.signal_power_hour_suppress):
        return True
    return not _power_hour_bar(signal.get("bar_ts"))


def _visible_signal(signal):
    """Research still collects/audits, but does not crowd the main live feed."""
    from src.config import settings

    ctx = signal.get("ctx") or {}
    if ctx.get("signal_stream") == "power_hour":
        return True
    if not _power_hour_visible_only(signal):
        return False
    return (settings.signal_show_research or ctx.get("decision_policy") != "momentum_v1"
            or ctx.get("signal_stream") != "research")


def _legacy_analysis(st, ctx, *, symbol, profile, eligible):
    """Frozen research comparison, not an input to momentum_v1's action."""
    from src.engine.price_gamma import assess
    from src.engine.scoring import score_signal

    price_ctx = {k: v for k, v in ctx.items() if k not in ("gex", "gex_score_eligible")}
    pre = score_signal(st, price_ctx, profile=profile)
    ctx["price_score_breakdown"] = pre.breakdown
    ctx["gex_score_eligible"] = eligible
    active = score_signal(st, ctx, profile=profile)
    s_base = score_signal(st, ctx, profile="baseline")
    s_exp = score_signal(st, ctx, profile="experimental")
    ctx.update(baseline_score=pre.total, gex_score_adjustment=active.total-pre.total,
               score_breakdown=active.breakdown, score=active.total, tier=active.tier,
               score_baseline_profile=s_base.total, tier_baseline_profile=s_base.tier,
               score_experimental_profile=s_exp.total, tier_experimental_profile=s_exp.tier)
    for name, score in (("baseline", s_base), ("experimental", s_exp)):
        reference = {**ctx, "decision_policy": "risk_v2", "scoring_profile": name,
                     "score": score.total, "tier": score.tier}
        ctx[f"verdict_{name}"] = explain(st, reference)[0]
        ctx[f"setup_verdict_{name}"] = explain_setup(st, reference)[0]
    ctx["price_gamma_candidate"] = assess(
        st, ctx, price_breakdown=s_base.breakdown, symbol=symbol).as_dict()
    ctx["verdict"] = ctx[f"verdict_{profile}"]
    ctx["setup_verdict"] = ctx[f"setup_verdict_{profile}"]


def _confirmed_signal(symbol: str, w, atr, *, as_of=None):
    """Build a Signal for a held range break that completed on the last bar.

    Entry is the completed bar's CLOSE as a price reference, not a guaranteed
    fill. Live callers supply as_of; a bar beginning T is not closed until
    T+1 minute. Replay callers supply completed historical bars.
    """
    from src.engine.confirmed_breakout import CONFIRM_BARS, LOOKBACK, confirmed_breakout
    from src.engine.types import Signal, SignalType

    if w is None or w.empty:
        return None
    stamp = pd.Timestamp(w.index[-1])
    if pd.isna(stamp):
        return None
    stamp = (stamp.tz_localize("America/New_York") if stamp.tzinfo is None
             else stamp.tz_convert("America/New_York"))
    closed_at = stamp + pd.Timedelta(minutes=1)
    if as_of is not None:
        clock = pd.Timestamp(as_of)
        clock = (clock.tz_localize("America/New_York") if clock.tzinfo is None
                 else clock.tz_convert("America/New_York"))
        if pd.isna(clock) or closed_at > clock:
            return None
    if isinstance(w.index, pd.DatetimeIndex) and len(w) >= LOOKBACK + CONFIRM_BARS:
        recent = w.index[-(LOOKBACK + CONFIRM_BARS):]
        if not (recent[1:] - recent[:-1] == pd.Timedelta(minutes=1)).all():
            return None
    cb = confirmed_breakout(w, atr=atr if atr and atr > 0 else None)
    if cb is None:
        return None
    stype = (SignalType.CALL_BREAKOUT_CONFIRMED if cb.direction == "up"
             else SignalType.PUT_BREAKOUT_CONFIRMED)
    ts = stamp.tz_convert("UTC")
    snapshot = cb.as_dict()
    from src.engine.signal_detector import HIGH_VOL_FACTOR, VOL_MA_PERIOD

    if "volume" in w and len(w) >= VOL_MA_PERIOD:
        average = float(w["volume"].iloc[-VOL_MA_PERIOD:].mean())
        snapshot["volume_ratio"] = float(w["volume"].iloc[-1]) / average if average > 0 else None
        snapshot["high_volume"] = (snapshot["volume_ratio"] > HIGH_VOL_FACTOR
                                   if snapshot["volume_ratio"] is not None else None)
    break_stamp = pd.Timestamp(w.index[cb.break_index])
    break_stamp = (break_stamp.tz_localize("America/New_York") if break_stamp.tzinfo is None
                   else break_stamp.tz_convert("America/New_York"))
    snapshot.update(
        break_bar_ts=break_stamp.isoformat(),
        confirmation_bar_ts=stamp.isoformat(), confirmed_at=closed_at.isoformat(),
        closed_bar_guard=as_of is not None, entry_reference="completed_bar_close",
        setup_kind="range_breakout_confirmed",
    )
    return Signal(
        symbol=symbol, timestamp=ts.to_pydatetime(), signal_type=stype,
        entry_price=float(w["close"].iloc[-1]),
        indicator_snapshot={"confirmed_breakout": snapshot})


def format_power_hour(ts: str, price: float, ctx: dict) -> str:
    """Terminal rendering for the specialized last-hour card (WATCH, no TAKE)."""
    read = ctx.get("power_hour") or {}
    geo = read.get("geometry") or {}
    verdict = (ctx.get("final_decision") or {}).get("verdict", "WATCH")
    vcolor = (C["bg_red"] if verdict == "RELEASE" else C["bg_yellow"]) + C["white"]
    direction = str(read.get("direction") or "").upper()
    lines = [
        f"{C['grey']}──────────────────────────────────────────────────────{C['reset']}",
        f" {C['bg_yellow']}{C['white']} POWER HOUR {C['reset']} "
        f"{C['white']}{ts}{C['reset']} @ {C['white']}{price:.2f}{C['reset']}   "
        f"{vcolor} {verdict} {C['reset']}   "
        f"{C['dim']}WATCH gauge — not a TAKE/SKIP{C['reset']}",
    ]
    if direction and geo.get("pin") is not None:
        lines.append(f"   {C['cyan']}↳{C['reset']} {direction} release · "
                     f"pin {geo['pin']:.0f} ({geo.get('pin_bn', 0):+.1f}bn)")
    bits = []
    if geo.get("target") is not None:
        bits.append(f"target {geo.get('target_kind') or 'ref'} {geo['target']:.2f}")
    if geo.get("release_points") is not None:
        bits.append(f"{geo['release_points']}pts")
    if geo.get("support_bn") is not None:
        bits.append(f"gap {geo['support_bn']:+.1f}bn")
    if geo.get("wall_bn") is not None:
        bits.append(f"wall {geo['wall_bn']:+.1f}bn")
    if read.get("pin_delta_pct") is not None:
        bits.append(f"pin \u0394 {read['pin_delta_pct'] * 100:+.0f}%")
    if bits:
        lines.append(f"   {C['grey']}·{C['reset']} " + " · ".join(bits))
    for reason in read.get("reasons", []):
        lines.append(f"   {C['grey']}·{C['reset']} {reason}")
    return "\n".join(lines)


def format_signal(ts: str, stype: str, price: float, ctx: dict, bar_ts=None) -> str:
    """Render one signal as a clean block."""
    if ctx.get("signal_stream") == "power_hour":
        return format_power_hour(ts, price, ctx)
    verdict, reasons = explain(stype, ctx)
    vcolor = {"TAKE": C["bg_green"] + C["white"], "CAUTION": C["bg_yellow"] + C["white"],
              "SKIP": C["bg_red"] + C["white"]}[verdict]
    scolor = SIG_COLOR.get(stype, C["white"])

    tag, age = _freshness_tag(bar_ts)
    age_str = ""
    if age is not None:
        age_str = f" {C['dim']}(bar {ts} ET · {age:.0f}m old){C['reset']}" if age > LIVE_WINDOW_MIN else f" {C['dim']}(bar {ts} ET){C['reset']}"

    lines = [
        f"{C['grey']}──────────────────────────────────────────────────────{C['reset']}",
        f" {tag}  {scolor}{C['bold']}{stype:<14}{C['reset']}"
        f" @ {C['white']}{price:.2f}{C['reset']}   {vcolor} {verdict} {C['reset']}",
        (f" {C['dim']}regime={ctx.get('regime')}  tier={ctx.get('tier')}  "
         f"score={ctx.get('score')}  session={ctx.get('session','')}{C['reset']}")
        + (f"  {age_str}" if age_str else ""),
    ]
    if ctx.get("decision_policy") == "momentum_v1":
        lines[2] = (f" policy=momentum_v1 · {ctx.get('signal_stream', 'main')} · "
                    "UNVALIDATED · legacy points do not choose this action")
    for positive, r in reasons:
        mark = f"{C['green']}+{C['reset']}" if positive else f"{C['red']}−{C['reset']}"
        lines.append(f"   {mark} {r}")

    if (ctx.get("decision_policy") != "momentum_v1" and "baseline_score" in ctx
            and (ctx.get("gex") or {}).get("_score_enabled") is not None):
        vendor = (ctx.get("gex") or {}).get("_provider", "vendor")
        lines.append(f"   {vendor} score: baseline {ctx['baseline_score']} "
                     f"{ctx.get('gex_score_adjustment', 0):+d} → {ctx.get('score')} "
                     "(experimental; no hard gate)")

    # Advisory: how does this signal sit vs the morning brief? (never flips verdict)
    brief: BriefState | None = ctx.get("brief")
    if brief is not None:
        agrees, note = signal_alignment(stype, brief)
        if note:
            mark = f"{C['green']}~{C['reset']}" if agrees else f"{C['yellow']}~{C['reset']}"
            lines.append(f"   {mark} {note} {C['dim']}(brief — advisory){C['reset']}")

    # Advisory: Gamma Exposure structure (live-only; never flips a verdict).
    gex: dict | None = ctx.get("gex")
    if gex is not None and ctx.get("decision_policy") != "momentum_v1":
        lines.append(f"   {C['dim']}γ {_format_gex(stype, gex)}{C['reset']}")
    return "\n".join(lines)


def format_release_alert(entry: dict) -> str:
    """Render a late-session release alert for the scrolling feed.

    Deliberately framed as ATTENTION, never an entry. The alert reports the
    volume abnormality, the pin compression/extension, and the ladder's
    lid/spring orientation; the trader decides the direction.
    """
    w = entry.get("watch") or {}
    geo = w.get("geometry") or {}
    lines = [
        f"{C['grey']}──────────────────────────────────────────────────────{C['reset']}",
        f" {C['bg_yellow']}{C['white']} ⚠ RELEASE WATCH {C['reset']}  "
        f"{C['white']}{entry.get('time')}{C['reset']} @ "
        f"{C['white']}{entry.get('price'):.2f}{C['reset']}   "
        f"{C['dim']}attention only — no direction{C['reset']}",
    ]
    if w.get("volume_multiple_p99") is not None:
        lines.append(
            f"   {C['yellow']}▲{C['reset']} volume {w['volume_multiple_p99']:.1f}x p99 "
            f"({w.get('volume_multiple_median', 0):.0f}x median) — abnormal "
            f"vs session extremes")
    if w.get("compression_ratio") is not None:
        lines.append(
            f"   {C['grey']}·{C['reset']} tape compressed: range "
            f"{w['compression_ratio']:.2f} of recent avg")
    if w.get("extension_atr") is not None:
        lines.append(
            f"   {C['grey']}·{C['reset']} price extended {w['extension_atr']:.1f}x ATR "
            f"from the pin anchor")
    if geo:
        if geo.get("boundary") is not None:
            lines.append(
                f"   {C['grey']}·{C['reset']} boundary {geo['boundary']:.2f} "
                f"({geo.get('boundary_distance')} away, price "
                f"{geo.get('boundary_side')})")
        if geo.get("orientation"):
            lines.append(f"   {C['grey']}·{C['reset']} ladder: {geo['orientation']}")
        if geo.get("spring_direction"):
            lines.append(
                f"   {C['cyan']}↳{C['reset']} {C['grey']}spring points "
                f"{str(geo['spring_direction']).upper()} — context, not a call. "
                f"Watch which side of the boundary price closes through.{C['reset']}")
    return "\n".join(lines)


def _format_gex(stype: str, gex: dict) -> str:
    """One-line human-readable GEX context for a signal (advisory)."""
    is_call = "CALL" in stype
    regime = gex.get("gex_regime", "neutral")
    provider = gex.get("_provider", "yfinance")
    age = gex.get("_freshness_seconds")
    freshness = f"data age {age:.0f}s" if age is not None else "data age unknown"
    status = "STALE/UNKNOWN" if gex.get("_stale", True) else "recent feeds"
    net = gex.get("gex_net")
    units = gex.get("_units", "legacy units")
    exposure = f"{net:+.3f} {units}" if net is not None else "N/A"
    parts = [f"{provider} GEX {regime} ({exposure})", f"{status}, {freshness}"]
    if provider == "yfinance":
        parts.append("fallback — local model estimate")
    ratio = gex.get("gex_ratio")
    if ratio is not None:
        parts.append(f"ratio {ratio:.2f}")
    parts.append(gex.get("_scope", "expiry unknown"))

    if gex.get("gex_flip") is not None:
        side = "above" if gex.get("above_gamma_flip") else "below"
        parts.append(f"{side} flip {gex['gex_flip']:.2f}")
    else:
        parts.append(f"flip unavailable ({gex.get('gex_flip_status', 'unknown')})")

    if is_call and gex.get("near_call_wall"):
        parts.append(f"⚠ AT call wall {gex['gex_call_wall']:.2f} — pinning risk")
    elif not is_call and gex.get("near_put_wall"):
        parts.append(f"⚠ AT put wall {gex['gex_put_wall']:.2f} — pinning risk")
    else:
        walls = []
        if gex.get("gex_call_wall") is not None:
            walls.append(f"call {gex['gex_call_wall']:.2f}")
        if gex.get("gex_put_wall") is not None:
            walls.append(f"put {gex['gex_put_wall']:.2f}")
        if walls:
            parts.append("walls " + " / ".join(walls))

    # Regime alignment note: positive gamma → mean-reverting (fades favoured);
    # negative gamma → trending (breakouts favoured).
    aligned = (regime == "negative" and "BREAKOUT" in stype) or (
        regime == "positive" and "FADE" in stype
    )
    if regime in ("positive", "negative") and not gex.get("_stale", True):
        parts.append("model favors this setup" if aligned else "model cautions on this setup")

    if provider == "gexfocus":
        parts.append(f"NDF={gex.get('ndf')} FEP={gex.get('fep')} "
                     f"({'stale/unavailable' if gex.get('_flow_stale', True) else 'recent stream'})")
        parts.append("vendor model; experimental score input, not a standalone trigger")
    else:
        parts.append("current context — advisory, not a trade trigger")
    return "  ".join(parts)


def _format_tui_signal(ts: str, stype: str, price: float, ctx: dict, bar_ts=None,
                       max_width: int = 80, width: int = 78) -> list[str]:
    """Signal card for the TUI — returns a list of rendered lines.

    Layout mirrors the GEX dashboard: a rule, a bold header row with time and
    price, then dim metadata rows. No competing colours.
    """
    if ctx.get("signal_stream") == "power_hour":
        return format_power_hour(ts, price, ctx).splitlines()
    vd, reasons = explain(stype, ctx)
    ctx["verdict"] = vd

    vcolor = {"TAKE": C["bg_green"] + C["white"],
              "CAUTION": C["bg_yellow"] + C["white"],
              "SKIP": C["bg_red"] + C["white"]}.get(vd, "")
    scolor = SIG_COLOR.get(stype, C["white"])

    if ctx.get("decision_policy") == "momentum_v1":
        final = ctx.get("final_decision") or {}
        stream = ctx.get("signal_stream", final.get("stream", "main"))
        m_tier = ctx.get("tier", "C")
        m_score = ctx.get("score", 0)
        out = [f"{C['grey']}{'─' * width}{C['reset']}",
               f" {ts}  {stype} @ {price:.2f}   {vcolor} {vd} {C['reset']}  "
               f"{C['grey']}{m_score} legacy pts {m_tier}{C['reset']}",
               f"   momentum_v1 · {stream} · UNVALIDATED · frozen decision"]
        for positive, text in reasons:
            mark = "+" if positive else "−"
            out.extend(f"   {mark} {chunk}" for chunk in _wrap_plain(text, width-8))
        return out

    tag = "● LIVE" if bar_ts is not None and "LIVE" in _freshness_tag(bar_ts)[0] else "○ OLD"

    tier = ctx.get("tier", "C")
    score = ctx.get("score", 0)
    adj = ctx.get("gex_score_adjustment", 0)
    base = ctx.get("baseline_score", score)
    regime = ctx.get("regime", "?")
    mom = ctx.get("momentum", "")
    session = ctx.get("session", "")

    # ── header row: tag · time · type · price · verdict · score ──
    score_bit = f"{base}→{score} {tier}" if adj else f"{score} {tier}"
    header = (
        f" {C['grey']}{tag}{C['reset']}  {C['white']}{ts}{C['reset']}  "
        f"{scolor}{C['bold']}{stype}{C['reset']}  "
        f"{C['white']}@ {price:.2f}{C['reset']}   {vcolor} {vd} {C['reset']}  "
        f"{C['grey']}{score_bit}{C['reset']}"
    )

    out = [f"{C['grey']}{'─' * width}{C['reset']}", header]

    # ── row 2: regime · momentum · session ──
    meta = [f"{C['grey']}reg{C['reset']} {C['white']}{regime}{C['reset']}"]
    if mom:
        meta.append(f"{C['grey']}mom{C['reset']} {C['white']}{mom}{C['reset']}")
    if session:
        meta.append(f"{C['grey']}{session}{C['reset']}")
    out.append("   " + "  ".join(meta))

    # ── row 2b: entry decision — the gates collapsed to one glance ──
    entry = ctx.get("entry_decision")
    if entry:
        col = {"GO": C['green'], "WAIT": C['yellow'], "NO": C['red']}.get(
            entry, C['grey'])
        out.append(f"   {col}ENTRY: {entry}{C['reset']} "
                   f"{C['grey']}{ctx.get('entry_reason', '')}{C['reset']}")

    # ── row 2c: structural vetoes — the "would I take this by eye?" check ──
    vetoes = ctx.get("vetoes")
    if vetoes:
        for v in vetoes:
            sev = v.get("severity")
            if sev == "veto":
                mark, col = "⛔ VETO", C['red']
            elif sev == "warn":
                mark, col = "⚠ CAUTION", C['yellow']
            elif sev == "ok":
                mark, col = "✓ CLEAR", C['green']
            else:
                continue
            out.append(f"   {col}{mark}{C['reset']} {C['grey']}{v.get('text','')}{C['reset']}")

    # ── row 3: GEX structure ──
    gex = ctx.get("gex") or {}
    if gex:
        gex_reg = gex.get("gex_regime", "?")
        flip = gex.get("gex_flip")
        ndf = gex.get("ndf")
        stale = gex.get("_stale", True)
        flow_stale = gex.get("_flow_stale", True)
        reg_color = C['green'] if gex_reg == "positive" else (C['red'] if gex_reg == "negative" else C['grey'])

        g = [f"{C['grey']}gex{C['reset']} {reg_color}{gex_reg}{C['reset']}"]
        if flip is not None:
            side = "▲" if gex.get("above_gamma_flip") else "▼"
            g.append(f"{C['grey']}flip {C['white']}{side}{flip:.2f}{C['reset']}")
        if ndf is not None and not flow_stale:
            ndf_color = C['green'] if ndf > 0 else C['red']
            g.append(f"{C['grey']}ndf{C['reset']} {ndf_color}{ndf/1e6:+.0f}M{C['reset']}")
        if stale:
            g.append(f"{C['yellow']}stale{C['reset']}")
        out.append("   " + "  ".join(g))

    # ── row 3b: early pull — the leading read (growth of the level) ──
    pull = ctx.get("early_pull") or {}
    if pull.get("direction") in ("up", "down"):
        col = C['green'] if pull["direction"] == "up" else C['red']
        mode = pull.get("mode", "?")
        out.append(f"   {col}▲ PULL {pull['direction'].upper()}{C['reset']} "
                   f"{C['grey']}({mode}){C['reset']} {C['white']}{pull.get('note','')}{C['reset']}")

    # ── row 3c: amplifier exhaustion — the reversal tell ──
    hint = ctx.get("exhaustion_hint")
    if hint:
        col = C['green'] if "UP" in hint else C['red']
        out.append(f"   {C['bg_yellow']}{C['white']} ⟳ {hint} {C['reset']}")

    # ── rows 4+: the full factor list with green + / red − ──
    for pos, r in reasons:
        mark = f"{C['green']}+{C['reset']}" if pos else f"{C['red']}−{C['reset']}"
        chunks = _wrap_plain(r, width - 8)
        if not chunks:
            continue
        out.append(f"   {mark} {C['grey']}{chunks[0]}{C['reset']}")
        for extra in chunks[1:]:
            out.append(f"     {C['grey']}{extra}{C['reset']}")

    # ── final row: GEX score adjustment, when it fired ──
    if adj and gex:
        direction = "fade" if "FADE" in stype else "breakout"
        out.append(
            f"   {C['cyan']}↳{C['reset']} {C['grey']}gex score {adj:+d} "
            f"({direction} × {gex.get('gex_regime','?')} gamma){C['reset']}")

    # ── A/B row: baseline vs experimental profile on the SAME signal ──
    sb = ctx.get("score_baseline_profile")
    se = ctx.get("score_experimental_profile")
    if sb is not None and se is not None:
        vb = ctx.get("verdict_baseline", "?")
        ve = ctx.get("verdict_experimental", "?")
        tb = ctx.get("tier_baseline_profile", "?")
        te = ctx.get("tier_experimental_profile", "?")
        flip = "" if vb == ve else f"  {C['yellow']}⟵ verdict flips{C['reset']}"
        out.append(
            f"   {C['grey']}A/B  base {C['white']}{sb} {tb}{C['reset']} "
            f"{C['grey']}{vb}{C['reset']}   vs   "
            f"exp {C['white']}{se} {te}{C['reset']} {C['grey']}{ve}{C['reset']}{flip}")

    return out


def _wrap_plain(text: str, width: int) -> list[str]:
    """Wrap plain text to width, preserving no markup."""
    import textwrap

    return textwrap.wrap(text, width=max(10, width)) or [""]


def _pick_target_day(df: pd.DataFrame, day: str | None) -> pd.Timestamp | None:
    """Return the normalized session date to replay.

    - `day` given (YYYY-MM-DD): the most recent session on or before that date.
      (If the exact date has no bars — weekend/holiday — the prior session is
      used, so backfilling a request doesn't silently show the wrong day.)
    - `day` omitted: the last session present in the data.
    """
    if df.empty:
        return None
    days = df.index.normalize()
    if day is None:
        return days[-1]
    target = pd.Timestamp(day).normalize()
    eligible = days[days <= target]
    if len(eligible) == 0:
        return None
    return eligible[-1]


def _load_cached_day(day: str) -> pd.DataFrame:
    """Scan the Parquet cache (.cache/) for bars on `day`.

    Sessions fetched live on the day itself live in the cache (keyed by
    symbol_interval_start_end) — they are absent from the Databento CSV when
    the CSV export predates that session. Read every cache file, keep only
    those containing the requested session, and return that day's bars
    (preferring richer files when several cover the same day).

    Returns an empty DataFrame if no cache file covers the day.
    """
    import glob
    from pathlib import Path

    day_ts = pd.Timestamp(day).normalize()
    best = pd.DataFrame()
    for path in glob.glob(str(Path(".cache") / "*.parquet")):
        try:
            df = pd.read_parquet(path)
        except Exception:
            continue
        if df.empty or not isinstance(df.index, pd.DatetimeIndex):
            continue
        slice_day = df.loc[df.index.normalize() == day_ts]
        if len(slice_day) > len(best):
            best = slice_day
    return best


def _prepend_warmup(df: pd.DataFrame, symbol: str, day: str) -> pd.DataFrame:
    """Prefix earlier sessions so indicator windows are primed at 09:30.

    `df` holds the target day's bars (from the CSV or cache). If it starts at
    09:30 with no prior history, the detector's first ~100 bars are consumed as
    warm-up and morning signals are missed. Pull the preceding sessions (from
    the Databento CSV, then the cache) and prepend just enough bars to cover
    the warm-up window, without duplicating the target day.
    """
    target = pd.Timestamp(day).normalize()

    # Only bother if the frame doesn't already extend before the target day.
    if not df.empty and df.index[0].normalize() < target:
        return df

    prior = pd.DataFrame()
    try:
        from src.data.databento import available, load_range

        if available():
            start = (target - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
            prev = (target - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            prior = load_range(symbol, start, prev)
    except Exception:
        prior = pd.DataFrame()

    # Fall back to any cached sessions before the target day.
    if prior.empty:
        prior = _load_prior_cached(target)

    if prior.empty:
        return df

    prior = prior.loc[prior.index.normalize() < target]
    if prior.empty:
        return df

    combined = pd.concat([prior, df])
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    # Keep the last ~500 bars: enough warm-up plus the full target session.
    return combined.tail(500)


def _load_prior_cached(target: pd.Timestamp, max_days: int = 10) -> pd.DataFrame:
    """Collect cached bars from the sessions immediately before `target`."""
    import glob
    from pathlib import Path

    frame = pd.DataFrame()
    for path in glob.glob(str(Path(".cache") / "*.parquet")):
        try:
            df = pd.read_parquet(path)
        except Exception:
            continue
        if df.empty or not isinstance(df.index, pd.DatetimeIndex):
            continue
        keep = df.loc[df.index.normalize() < target]
        if not keep.empty:
            frame = keep if frame.empty else pd.concat([frame, keep])
    if frame.empty:
        return frame
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    days = sorted({d for d in frame.index.normalize().unique()})
    keep_days = set(days[-max_days:])
    return frame.loc[frame.index.normalize().isin(keep_days)]


def _fetch_gex(symbol: str) -> dict | None:
    """Fetch a live Gamma Exposure snapshot for `symbol` (advisory context).

    Pulls the nearest-expiry option chain via yfinance, computes the GEX
    profile, and returns signal-ready flags from `gamma_context`.

    This is a local model using daily OI and potentially delayed quotes, not
    measured dealer inventory. It must not be presented as historical context.

    Returns None (silently) if the chain is unavailable — GEX is advisory
    and must never break the signal feed.
    """
    try:
        import yfinance as yf

        from src.data.options import YFinanceChainProvider
        from src.engine.gamma import compute_gex, gamma_context, live_spot

        chain = YFinanceChainProvider().get_chain(symbol)
        if chain.empty:
            return None

        ticker = yf.Ticker(symbol)
        spot = live_spot(symbol)
        if spot is None:
            return None
        exps = ticker.options
        expiry = exps[0] if exps else "unknown"

        profile = compute_gex(chain, symbol, expiry, spot)
        ctx = gamma_context(profile, spot)
        ctx["gex_spot"] = round(spot, 2)
        ctx["gex_net"] = round(profile.net_gex, 3)
        ctx["gex_flip"] = round(profile.gamma_flip, 2) if profile.gamma_flip else None
        ctx["gex_call_wall"] = round(profile.call_wall, 2) if profile.call_wall else None
        ctx["gex_put_wall"] = round(profile.put_wall, 2) if profile.put_wall else None
        ctx["_provider"] = "yfinance"
        ctx["_fetched_at"] = datetime.now(UTC).isoformat()
        ctx["_scope"] = f"expiry {expiry}"
        logger.info("gex_snapshot", symbol=symbol, **{k: v for k, v in ctx.items()})
        return ctx
    except Exception:
        logger.warning("gex_fetch_failed", symbol=symbol, exc_info=True)
        return None


_GEX_FALLBACK_CACHE: dict = {}


def _get_gex_context(symbol: str, spot: float) -> dict | None:
    """Prefer quota-limited FlashAlpha; label fallback estimates explicitly."""
    from src.data.flashalpha import get_gex_context, snapshot_context

    ctx = get_gex_context(symbol, spot)
    if ctx is not None and not ctx["_stale"]:
        return ctx
    # Prefer a marked-stale vendor snapshot over silently substituting a model.
    if ctx is not None:
        return ctx
    now = datetime.now(UTC)
    cached = _GEX_FALLBACK_CACHE.get(symbol)
    if cached is None or (now - cached[0]).total_seconds() >= 900:
        cached = (now, _fetch_gex(symbol))
        _GEX_FALLBACK_CACHE[symbol] = cached
    if cached[1] is None:
        return None
    return snapshot_context(cached[1], spot, now=now)


LIVE_SCAN_BARS = 8


async def _load_today(
    symbol: str,
    live: bool = False,
    alert_seen: set | None = None,
    day: str | None = None,
    gexfocus=None,
    collect: bool = False,
    replay_bars=None,
    replay_gex_override=None,
    decision_policy=None,
    live_cache: dict | None = None,
):
    """Load 1-min data with 100-bar warm-up for the target session.

    `collect` enables roadmap step #1: forward-return labels and feature
    snapshots are written for every signal found this poll. It is off for
    replay and for the historical backtest so those paths stay pure.

    When live=True, fetch Webull bars (whole-frame yfinance fallback) instead
    of the local Databento file, so the feed shows the current session.

    day: YYYY-MM-DD string selecting a past session to replay (default: the
         latest session available). Local Databento history takes priority;
         yfinance is used only when the local file doesn't reach the date.

    alert_seen: set of 'state_date' keys to avoid duplicate momentum alerts
                across polls (only fires once per state-transition per day).

    live_cache: optional per-feed dict supplied by the live watch/TUI. On the
                first poll it records the full-scan state (regime history and
                primed flag); later polls scan only the last LIVE_SCAN_BARS
                bars and reuse cached regimes. This is a pure optimisation:
                direct callers (tests/replay) leave it None and keep the full
                historical scan.
    """
    from src.config import settings
    from src.data.databento import available, load_range
    from src.data.history import fetch_cached
    from src.engine.context import add_all_context
    from src.engine.indicators import calc_atr
    from src.engine.levels import detect_levels, level_confluence
    from src.engine.momentum import momentum_state
    from src.engine.regime import detect_regime
    from src.engine.signal_detector import SignalDetector
    from src.engine.volume_profile import build_volume_profile, profile_context

    policy = decision_policy or (settings.signal_policy if live else "risk_v2")
    if policy not in ("momentum_v1", "risk_v2"):
        raise ValueError("Unknown decision policy")

    if alert_seen is None:
        alert_seen = set()

    if live and (replay_bars is not None or replay_gex_override is not None):
        raise ValueError("Historical inputs cannot be injected into live watch")
    if replay_gex_override is not None and day is None:
        raise ValueError("Historical GEX requires an explicit session date")

    if replay_bars is not None:
        if day is None:
            raise ValueError("Replay bars require an explicit session date")
        df = replay_bars.copy()
    elif live:
        from src.data.bars import fetch_live_bars

        df = await fetch_live_bars(symbol)
    elif day is not None:
        # Historical replay. Priority:
        #   1. local Databento CSV (deep 1-min history)
        #   2. the Parquet cache (sessions fetched live on the day itself)
        #   3. yfinance (only reaches back ~5 days for 1-min bars)
        #
        # We load the target day PLUS preceding sessions as warm-up so the
        # indicator windows (EMA/BB/RSI/regime all need ~100 bars) are primed
        # before 09:30 — otherwise the first ~100 minutes are eaten as warm-up
        # and morning signals are never evaluated.
        df = pd.DataFrame()
        try:
            if available():
                df = load_range(symbol, day, day)
        except Exception:
            df = pd.DataFrame()
        if df.empty:
            df = _load_cached_day(day)
        if df.empty:
            start = (
                pd.Timestamp(day) - pd.Timedelta(days=4)
            ).strftime("%Y-%m-%d")
            df = await fetch_cached(symbol, start, day, "1m")

        if not df.empty:
            df = _prepend_warmup(df, symbol, day)
    else:
        from zoneinfo import ZoneInfo

        # ET session date, never UTC: after 19:00 ET the UTC date is tomorrow.
        now_et = datetime.now(ZoneInfo("America/New_York"))
        end = now_et.strftime("%Y-%m-%d")
        start = (now_et - timedelta(days=4)).strftime("%Y-%m-%d")
        df = await fetch_cached(symbol, start, end, "1m")

    if df.empty:
        return None, [], [], []

    try:
        df = add_all_context(df)
    except Exception:
        pass
    # Retain causal session history for the NEW location map. The scan still
    # trims for speed, but a 100-bar rolling profile is not a session profile.
    location_bars = df.copy() if policy == "momentum_v1" else None
    # Enrich BEFORE trimming: 490 minutes cannot warm a 50x15m trend.
    df = df.tail(490).copy()

    # 5-min ATR for level detection / trail basis
    try:
        from src.engine.timeframe import resample_ohlcv

        d5 = resample_ohlcv(df, "5min")
        d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
        df["atr5"] = d5["a5"].reindex(df.index, method="ffill").fillna(0.0)
    except Exception:
        df["atr5"] = 0.0

    today = _pick_target_day(df, day)
    if today is None:
        return None, [], [], []

    live_state = None
    if live and live_cache is not None:
        if (live_cache.get("symbol") != symbol.upper()
                or live_cache.get("day") != today):
            live_cache.clear()
            live_cache["symbol"] = symbol.upper()
            live_cache["day"] = today
            live_cache["primed"] = False
        live_state = live_cache

    # Publish the session volume profile for the GEX window (live only; the
    # replay path must not overwrite today's shared state). The profile is
    # session-to-date and only changes with a new bar, so don't rebuild it on
    # every 15 s poll while the same bar is still forming.
    if live:
        vp_bar = df.index[-1]
        if live_state is None or live_state.get("vp_bar") != vp_bar:
            vp_bars = location_bars.copy() if location_bars is not None else df.copy()
            latest_atr = float(df["atr5"].iloc[-1])
            if latest_atr > 0:
                vp_bars.attrs["profile_bin_size"] = max(.01, latest_atr/10)
                _write_vp_state(symbol, vp_bars, today)
            if live_state is not None:
                live_state["vp_bar"] = vp_bar

    # Morning brief for this session — advisory only (missing = no-op).
    brief = load_brief_state(day=today.strftime("%Y-%m-%d"), require_fresh=False)

    det = SignalDetector()
    out = []
    momentum_log = []
    release_log = []
    last = {}
    pattern_events = set()
    prior_mstate = None
    # Regime-lag tracking. The regime label drives the largest score weight but
    # flips minute-to-minute (2026-10-29: choppy->trending_up in 5 min flipped
    # a SKIP to a TAKE at the same price). Recording dwell + flip count per
    # signal lets the outcome collector MEASURE whether freshness matters
    # before any weight is changed.
    prior_regime_label = None
    regime_dwell = 0
    regime_history: list[tuple[int, str]] = []

    # Current advisory snapshot, cached and quota-limited independently of polls.
    # Never fetch today's options data during historical replay.
    gex_ctx = None
    if live:
        if gexfocus is not None:
            # Keep unavailable GEXfocus visible, rather than disguising an outage
            # with a different provider/model. It contributes zero score points.
            gex_ctx = gexfocus.context(symbol, float(df["close"].iloc[-1]))
        else:
            gex_ctx = await asyncio.to_thread(
                _get_gex_context, symbol, float(df["close"].iloc[-1]))

    replay_gex = None
    if not live:
        from pathlib import Path
        from src.data.gex_replay import ArchiveGexReplay

        replay_gex = replay_gex_override or ArchiveGexReplay(
            Path("data") / f"gex_archive_{symbol.upper()}_{today:%Y-%m-%d}.jsonl",
            defaults={"_score_enabled": settings.gexfocus_score_enabled,
                      "_gex_points": settings.gexfocus_gex_points,
                      "_flow_points": settings.gexfocus_flow_points,
                      "_ladder_enabled": settings.gexfocus_ladder_enabled,
                      "_structure_enabled": settings.gexfocus_structure_enabled,
                      "_velocity_points": settings.gexfocus_velocity_points},
        )

    # Live incremental scan: the first poll primes a per-feed regime cache;
    # subsequent polls only need the recent bars (a signal older than
    # SIGNAL_MAX_AGE_MIN is skipped anyway). Regime dwell/flip context still
    # uses the cached session history so stored signal inputs are unchanged.
    scan_start = 100
    cached_regimes = None
    regime_order = None
    previous_forming = None
    if live_state is not None:
        cached_regimes = live_state.setdefault("regimes", {})
        regime_order = live_state.setdefault("regime_order", [])
        previous_forming = live_state.get("forming_ts")
        if live_state.get("primed"):
            scan_start = max(100, len(df) - LIVE_SCAN_BARS)

    # One evaluation clock per poll: a current forming candle cannot become
    # 'closed' halfway through scanning this same frame.
    confirmation_clock = pd.Timestamp.now(tz="America/New_York") if live else None
    for i in range(scan_start, len(df)):
        w = df.iloc[i-99:i+1]
        if replay_gex is not None:
            gex_ctx = replay_gex.at(df.index[i] + pd.Timedelta(minutes=1),
                                    price=float(df["close"].iloc[i]))
        # Defined outside the try so the release watch below can rely on them
        # even if momentum detection throws.
        base = df.index[i].strftime("%H:%M")
        a5 = float(df["atr5"].iloc[i]) if "atr5" in df.columns else 0.0

        # Regime once per bar: reused by the signal branch and the dwell tracker.
        bar_stamp = df.index[i]
        if cached_regimes is not None:
            # Recompute the current forming bar, and the bar that was forming
            # last poll (now completed) so its final close is reflected.
            if (bar_stamp in cached_regimes
                    and bar_stamp != df.index[-1]
                    and bar_stamp != previous_forming):
                cur_regime = cached_regimes[bar_stamp]
            else:
                try:
                    cur_regime = detect_regime(w).value
                except Exception:
                    cur_regime = None
                cached_regimes[bar_stamp] = cur_regime
            if bar_stamp not in regime_order:
                regime_order.append(bar_stamp)
                regime_order.sort()
            pos = regime_order.index(bar_stamp)
            dwell = 0
            j = pos - 1
            while j >= 0 and cached_regimes.get(regime_order[j]) == cur_regime:
                dwell += 1
                j -= 1
            regime_dwell = dwell
            recent = [cached_regimes.get(regime_order[j])
                      for j in range(max(0, pos - 29), pos + 1)]
            regime_flips_30m = sum(1 for a, b in zip(recent, recent[1:]) if a != b)
        else:
            try:
                cur_regime = detect_regime(w).value
            except Exception:
                cur_regime = None
            if cur_regime == prior_regime_label:
                regime_dwell += 1
            else:
                regime_dwell = 0
                prior_regime_label = cur_regime
            regime_history.append((i, cur_regime))
            if len(regime_history) > 400:
                del regime_history[:-400]
            # Flips within the last 30 bars (30 min) — a flickering label is a
            # different signal from a stable one, and this is how we'll prove it.
            recent = [r for idx, r in regime_history if idx > i - 30]
            regime_flips_30m = sum(1 for a, b in zip(recent, recent[1:]) if a != b)

        # ── momentum-state early alert (every bar, not just on signals) ──
        try:
            oa = w["open"].values; ha = w["high"].values; la = w["low"].values; ca = w["close"].values

            # compute ema9 from closes
            ema = ca[-1] if len(ca) < 9 else pd.Series(ca).ewm(span=9, adjust=False).mean().iloc[-1]

            mstate, mdet = momentum_state(oa, ha, la, ca, a5 if a5 > 0 else 0.5, ema9=float(ema))
            mstate_compact = mstate.replace("_", " ")

            # fire alert when transition occurs
            alert_key = f"{mstate}_{df.index[i].strftime('%Y-%m-%d')}"

            if df.index[i].normalize() == today and mstate != prior_mstate and alert_key not in alert_seen:
                prior_mstate = mstate
                alert_seen.add(alert_key)
                squeeze_tag = "⚠ SQUEEZE " if "squeeze" in mstate else ""
                arrow = {"building_up": "▲ BUYERS BUILDING",
                          "building_down": "▼ SELLERS BUILDING",
                          "consolidation_squeeze": "◆ COILING — expansion imminent",
                          "consolidation": "─ balanced",
                          "reversal_up_weak": "↻ up-reversal attempt",
                          "reversal_down_weak": "↺ down-reversal attempt",
                          }.get(mstate, mstate_compact)
                momentum_log.append({
                    "time": base, "state": mstate, "tag": squeeze_tag,
                    "arrow": arrow,
                    "swH": mdet.get('swing_high', 0),
                    "swL": mdet.get('swing_low', 0),
                    "conv": mdet.get('conviction', 0),
                })
        except Exception:
            mstate = "consolidation"
            mdet = {}

        # ── late-session release watch (bar-anchored, NOT a signal) ──
        # The 2026-10-29 716->704 collapse produced no detector signal at all,
        # so this must run on every bar, not inside the signal branch. It is an
        # ATTENTION alert only: it flags an at-risk pin and reports the ladder
        # geometry, and never states a direction.
        if live and df.index[i].normalize() == today:
            try:
                from src.engine.late_release import is_late_session, release_watch

                if is_late_session(df.index[i]):
                    rw = release_watch(
                        df.iloc[: i + 1], gex_ctx, ts=df.index[i],
                        atr=a5 if a5 > 0 else None)
                    release_key = f"release_{df.index[i].strftime('%Y-%m-%d_%H:%M')}"
                    if rw.active and release_key not in alert_seen:
                        alert_seen.add(release_key)
                        release_log.append({
                            "time": base, "watch": rw.as_dict(),
                            "price": float(df["close"].iloc[i]),
                        })
            except Exception:
                pass

        candidates = list(det.evaluate(w, symbol))
        if policy == "momentum_v1":
            from src.engine.momentum_setups import detect_price_setups

            pattern_clock = (confirmation_clock if live else
                             pd.Timestamp(df.index[i]) + pd.Timedelta(minutes=1))
            for price_signal in detect_price_setups(w, symbol, as_of=pattern_clock, atr=a5):
                event = price_signal.indicator_snapshot["event_id"]
                stamp = pd.Timestamp(price_signal.timestamp).tz_convert("America/New_York")
                bar_stamp = pd.Timestamp(df.index[i])
                bar_stamp = (bar_stamp.tz_localize("America/New_York") if bar_stamp.tzinfo is None
                             else bar_stamp.tz_convert("America/New_York"))
                if stamp == bar_stamp and event not in pattern_events:
                    candidates.append(price_signal)
                    pattern_events.add(event)
        # Confirmed breakouts: a held range break (N closes beyond the prior
        # range high/low). Emitted as their own signal type so they flow through
        # the same scoring/verdict/audit/outcome path. Additive — the detector's
        # own signals are unchanged.
        try:
            cb_sig = _confirmed_signal(symbol, w, a5, as_of=confirmation_clock)
            if cb_sig is not None:
                candidates.append(cb_sig)
        except Exception:
            pass

        for s in candidates:
            st = s.signal_type.value
            if i - last.get(st, -999) < 3:
                continue
            last[st] = i
            if df.index[i].normalize() != today:
                continue
            # Live: skip stale bars. A signal is only actionable when its bar is
            # current — otherwise the whole session's history re-emits as "new".
            if live:
                try:
                    age_min = (pd.Timestamp.now(tz="US/Eastern").tz_localize(None)
                               - df.index[i]).total_seconds() / 60.0
                    if age_min > SIGNAL_MAX_AGE_MIN:
                        continue
                except Exception:
                    pass
            row = df.iloc[i]
            regime = cur_regime or detect_regime(w).value
            vp = build_volume_profile(w)
            pctx = profile_context(vp, float(s.entry_price))
            ctx = {"regime": regime,
                   "decision_policy": policy,
                   "entry_require_gex": settings.entry_require_gex,
                   "entry_min_room_r": settings.entry_min_room_r,
                   "entry_price": float(s.entry_price),
                   "execution_reference_price": (float(df["close"].iloc[-1]) if live
                                                 else float(row["close"])),
                   "setup_kind": ("range_breakout_confirmed" if "CONFIRMED" in st
                                  else "squeeze_breakout" if "BREAKOUT" in st else "mean_reversion_fade"),
                   "indicator_snapshot": getattr(s, "indicator_snapshot", {}),
                   "regime_dwell": regime_dwell,
                   "regime_flips_30m": regime_flips_30m,
                   "scoring_profile": getattr(settings, "scoring_profile", "baseline"),
                   "htf_score_eligible": getattr(settings, "htf_score_enabled", False),
                   "bars_provider": df.attrs.get("bars_provider", "historical"),
                   "momentum": mstate.replace("_", " "),
                   "momentum_sw_hi": mdet.get("swing_high", 0.0),
                   "momentum_sw_lo": mdet.get("swing_low", 0.0),
                   "conviction": mdet.get("conviction", 0.0),
                   "squeeze": mdet.get("squeeze", False),
                   "brief": brief,
                   }
            indicator_snapshot = getattr(s, "indicator_snapshot", {})
            if policy == "momentum_v1":
                ctx["setup_kind"] = indicator_snapshot.get("setup_kind", ctx["setup_kind"])
                ctx["signal_stream"] = ("main" if ctx["setup_kind"] in (
                    "price_range_breakout", "price_pullback_continuation") else "research")
                floors = settings.entry_gamma_min_by_symbol
                ctx["entry_min_gamma"] = next(
                    (v for k, v in floors.items() if k.upper() == symbol.upper()), None)
                ctx["entry_max_age_seconds"] = settings.entry_max_age_seconds
                ctx["entry_max_extension_atr"] = settings.entry_max_extension_atr
                ctx["entry_gex_max_age_seconds"] = settings.gexfocus_max_age_seconds
            volume_snapshot = indicator_snapshot.get("confirmed_breakout", indicator_snapshot)
            ctx["volume_strength_pass"] = volume_snapshot.get("high_volume")
            ctx["volume_ratio"] = volume_snapshot.get("volume_ratio")
            for c in ["session", "above_vwap", "above_prior_close", "htf_15m_trend",
                      "htf_5m_trend", "htf_5m_ready", "htf_15m_ready",
                      "fast_trend", "fast_trend_run", "tf2_bias"]:
                if c in df.columns:
                    v = row.get(c)
                    if c.startswith("above") or c.endswith("_ready"):
                        ctx[c] = bool(v)
                    elif c == "fast_trend_run":
                        ctx[c] = int(v) if v == v else 0
                    else:
                        ctx[c] = v
            ctx.update({f"vp_{k}": v for k, v in pctx.items()})
            if (gex_ctx is not None and (not live or _current_signal_bar(df.index[i]))
                    and _gex_session_bar(df.index[i])):
                # Do not attach this poll's options state to an older signal.
                # A copy also isolates per-signal scoring mutations.
                from copy import deepcopy

                ctx["gex"] = deepcopy(gex_ctx)

            from src.engine.entry_geometry import structural_stop

            stop_clock = (confirmation_clock if live else
                          pd.Timestamp(df.index[i]) + pd.Timedelta(minutes=1))
            ctx["entry_as_of"] = str(stop_clock)
            stop_data = structural_stop(w, st, as_of=stop_clock)
            ctx["entry_stop"] = stop_data["stop"] if stop_data else None
            ctx["entry_stop_data"] = stop_data
            if policy == "momentum_v1" and ctx.get("signal_stream") == "main":
                from src.engine.momentum_setups import post_trigger_state

                ctx["trigger_price"] = float(s.entry_price)
                ctx.update(post_trigger_state(
                    df, trigger_bar=df.index[i], as_of=stop_clock, stop=ctx["entry_stop"],
                    direction="up" if st.startswith("CALL_") else "down",
                    include_observed_forming=live))

            # Tick-quality gate: is the tape behind this signal dying? Built
            # from validated 1-min bars, so it works without verified tick
            # side semantics. It only ever downgrades a verdict to SKIP.
            #
            # The still-forming final bar must be excluded live. Its volume is
            # only partial, so the gate reads it as "dying" (a completed 1-min
            # bar can show "volume 2% of avg" mid-bar) and forces a false SKIP
            # on a live signal — observed 2026-11-02, when every
            # CALL_BREAKOUT_CONFIRMED inside a +5pt rally was skipped this way.
            # Completed bars only; replay is unaffected (not live).
            try:
                from src.data.tick_quality import (
                    drop_forming_bar, skip_reason, volume_health)

                health_bars = drop_forming_bar(w) if live else w
                health = volume_health(health_bars)
                ctx["volume_health"] = health.as_dict()
                if live and len(health_bars) != len(w):
                    ctx["volume_health"]["excluded_forming_bar"] = str(w.index[-1])
                health_type = st
                if policy == "momentum_v1" and "CONTINUATION" in st:
                    health_type = "CALL_BREAKOUT" if "CALL" in st else "PUT_BREAKOUT"
                reason = skip_reason(health_type, health)
                if reason:
                    ctx["volume_skip_reason"] = reason
            except Exception:
                pass

            # Early pull: is the book building a directional pull, and how far
            # is price from it? A LEADING read (growth of the level), meant to
            # fire before the lagging price regime confirms. Hypothesis; logged
            # and shown, not asserted.
            try:
                from src.engine.early_pull import pull_read

                pr = pull_read(ctx.get("gex") or {}) if policy != "momentum_v1" else None
                if pr is not None:
                    ctx["early_pull"] = pr.as_dict()
            except Exception:
                pass

            # Amplifier exhaustion: the negative levels that were driving a
            # move FILLING (with the opposite side growing) = a reversal tell.
            # The trader's own observation, made automatic.
            try:
                from src.engine.exhaustion import exhaustion_read, exit_hint

                ex = exhaustion_read(ctx.get("gex") or {}) if policy != "momentum_v1" else None
                if ex is not None:
                    ctx["exhaustion"] = ex.as_dict()
                    hint = exit_hint(ex.direction, ex)
                    if hint:
                        ctx["exhaustion_hint"] = hint
            except Exception:
                pass

            # Supply/demand level confluence
            try:
                if a5 > 0:
                    lw = df.iloc[max(0, i - 239) : i + 1]
                    levels = detect_levels(
                        lw["high"].values, lw["low"].values, a5, min_reversal_atr=1.0
                    )
                    at_level, _ = level_confluence(
                        levels, float(s.entry_price), "CALL" in st, 0.5 * a5
                    )
                    ctx["at_level"] = bool(at_level)
            except Exception:
                pass

            # Entry extension: how far price has already run from its EMA9, in
            # 5-min ATR. The measured "last candle" effect — extended entries
            # returned ~8 bps worse for breakouts. Feeds the experimental gate.
            try:
                ema9_now = float(pd.Series(w["close"].values)
                                 .ewm(span=9, adjust=False).mean().iloc[-1])
                if a5 and a5 > 0:
                    ctx["entry_extension_atr"] = round(
                        abs(float(ctx["execution_reference_price"] if policy == "momentum_v1"
                                  else row["close"]) - ema9_now) / a5, 3)
                    if policy == "momentum_v1":
                        ctx["entry_extension_anchor"] = ema9_now
                        ctx["entry_atr"] = a5
            except Exception:
                pass

            from src.engine.veto import discretionary_vetoes

            ctx["vetoes"] = ([v.as_dict() for v in discretionary_vetoes(st, ctx)]
                              if policy != "momentum_v1" else [])
            profile = getattr(settings, "scoring_profile", "baseline")
            gex_now = ctx.get("gex") or {}
            eligible = bool(
                ((live and _current_signal_bar(df.index[i]))
                  or (not live and gex_now.get("_replay_valid") is True))
                and gex_now and gex_now.get("_stale") is False)
            try:
                _legacy_analysis(st, ctx, symbol=symbol, profile=profile, eligible=eligible)
            except Exception:
                if policy != "momentum_v1":
                    raise
                ctx["legacy_analysis_unavailable"] = True
                logger.warning("legacy_research_unavailable", symbol=symbol, signal_type=st)
            try:
                if policy == "momentum_v1":
                    from src.engine.decision import decide
                    from src.engine.entry_geometry import price_risk
                    from src.engine.location import location_context

                    _, _, price_r = price_risk(st, ctx)
                    try:
                        ctx["location"] = location_context(
                            location_bars, st, as_of=stop_clock,
                            entry=ctx["execution_reference_price"], risk=price_r,
                            atr=a5, gex=ctx.get("gex"), min_gamma=ctx["entry_min_gamma"])
                    except Exception:
                        # An advisory profile outage must not become an untested veto.
                        ctx["location"] = {"advisory_only": True, "status": "unavailable"}
                        logger.warning("location_context_unavailable", symbol=symbol)
                    final = decide(st, ctx)
                else:
                    from src.engine.veto import final_action

                    final = final_action(st, ctx)
                ctx["final_decision"] = final
                ctx["entry_decision"] = final["entry_decision"]
                ctx["entry_reason"] = final["reason"]
                ctx["verdict"] = final["verdict"]
            except Exception:
                if policy == "momentum_v1":
                    # A failed decision must never fall back to a legacy TAKE.
                    logger.exception("momentum_decision_failed", symbol=symbol, signal_type=st)
                    ctx["final_decision"] = {
                        "policy": policy, "verdict": "CAUTION", "entry_decision": "WAIT",
                        "reason": "decision inputs unavailable", "evidence": [],
                        "stream": ctx.get("signal_stream"), "validation": "unvalidated"}
                    ctx.update(verdict="CAUTION", entry_decision="WAIT",
                               entry_reason="decision inputs unavailable")

            # Bar time (minute start) vs generation time (when the
            # detector actually produced this). A signal re-derived from an
            # older bar during a later poll must not masquerade as live.
            bar_ts = df.index[i]
            signal_record = {
                "symbol": symbol,
                "time": bar_ts.strftime("%H:%M"),
                "bar_ts": bar_ts,
                "generated_at": datetime.now(UTC),
                "type": st,
                "price": (ctx["execution_reference_price"] if ctx.get("signal_stream") == "main"
                          else float(s.entry_price)),
                "ctx": ctx,
                # The forward window this signal will be labelled against.
                # Kept on the record so the collector can slice the exact
                # same bars without re-deriving the detector's index.
                "_bars": df,
                "_index": i,
                "_atr": float(a5) if a5 and a5 > 0 else None,
            }
            reference = pd.Timestamp(signal_record["generated_at"])
            if not live:
                reference = pd.Timestamp(bar_ts) + pd.Timedelta(minutes=1)
                if reference.tzinfo is None:
                    reference = reference.tz_localize("America/New_York")
                reference = reference.tz_convert("UTC")
            ctx["detected_at"] = reference.isoformat()
            ctx["evaluated_at"] = signal_record["generated_at"].isoformat()
            ctx["snapshot_origin"] = "live" if live else "historical_replay"
            ctx["snapshot_version"] = 2
            ctx["outcome_window_anchor"] = str(
                reference.tz_convert("America/New_York").floor("min").tz_localize(None))
            ctx["outcome_definition"] = "next_30_complete_minutes_after_detection_minute"
            ctx["entry_price"] = signal_record["price"]
            ctx["outcome_atr"] = signal_record["_atr"]
            out.append(signal_record)

    if live_state is not None:
        live_state["primed"] = True
        live_state["forming_ts"] = df.index[-1]
        if regime_order is not None and len(regime_order) > 390:
            drop = regime_order[:-390]
            for old_ts in drop:
                cached_regimes.pop(old_ts, None)
            del regime_order[:-390]

    # ── Power-hour card: the last-hour pin/vacuum watch. Additive — it never
    # touches the momentum policy, and the tracker's should_emit gate keeps it
    # to a handful of cards rather than one per poll.
    if live and policy == "momentum_v1":
        try:
            card = _power_hour_card(symbol, df, gex_ctx)
            if card is not None:
                out.append(card)
        except Exception:
            logger.warning("power_hour_failed", symbol=symbol)

    # Roadmap step #1: label every signal with its forward return / MFE / MAE.
    # Additive only — never changes a verdict, never blocks the feed. When the
    # session is unavailable (replay, tests, DB error) this is a no-op.
    if collect and live:
        await _collect_outcomes(out, symbol=symbol, bars=df)
    return today, out, momentum_log, release_log


def _gex_session_bar(bar_ts) -> bool:
    """Vendor intraday gamma is not a premarket/after-hours signal input."""
    stamp = pd.Timestamp(bar_ts)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("America/New_York")
    return bool(stamp.weekday() < 5 and 929 <= stamp.hour * 100 + stamp.minute < 1600)


def _live_extended_open(now=None) -> bool:
    """True during the weekday Webull extended-hours window (04:00-20:00 ET).

    Outside it the live feed would only re-scan unchanged last-session bars;
    the GEX publisher keeps running independently, so the signal poll can idle.
    """
    stamp = pd.Timestamp.now(tz="America/New_York") if now is None else pd.Timestamp(now)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("America/New_York")
    else:
        stamp = stamp.tz_convert("America/New_York")
    if stamp.weekday() >= 5:
        return False
    minutes = stamp.hour * 60 + stamp.minute
    return 4 * 60 <= minutes < 20 * 60


def _current_signal_bar(bar_ts, *, now=None) -> bool:
    """Only a bar from the last two minutes can create a live snapshot.

    Naive pipeline timestamps are ET. This also rejects future/weekend bars,
    so starting watch on a closed weekend cannot manufacture live signals.
    """
    try:
        stamp = pd.Timestamp(bar_ts)
        stamp = (stamp.tz_localize("America/New_York") if stamp.tzinfo is None
                 else stamp.tz_convert("America/New_York"))
        clock = pd.Timestamp.now(tz="America/New_York") if now is None else pd.Timestamp(now)
        clock = (clock.tz_localize("America/New_York") if clock.tzinfo is None
                 else clock.tz_convert("America/New_York"))
        return bool(stamp.weekday() < 5 and 0 <= (clock - stamp).total_seconds() <= 120)
    except (ValueError, TypeError):
        return False


async def _collect_outcomes(signals: list[dict], *, symbol=None, bars=None) -> None:
    """Persist feature snapshots and forward-return labels for this poll.

    Freeze first detection inputs. Resolve pending labels from new bars,
    independently of whether the detector still fires on the original bar.
    """
    if not signals and (bars is None or symbol is None):
        return
    try:
        from src.data.outcome_collector import collect_outcome
        from src.db.database import get_async_session_factory
        from src.db.repository import SignalFeatureRepository
        from src.data.outcome_collector import resolve_pending_outcomes
    except Exception:  # pragma: no cover - import guard
        return

    feature_repo = SignalFeatureRepository()
    try:
        factory = get_async_session_factory()
        async with factory() as session:
            for s in signals:
                # The power-hour card is a display/attention surface, not a
                # scorable setup: never write a feature or an outcome for it.
                if (s.get("ctx") or {}).get("signal_stream") == "power_hour":
                    continue
                # Re-derived old signals may be displayed for awareness, but
                # cannot create/overwrite detection snapshots or labels.
                if not _current_signal_bar(s["bar_ts"]):
                    continue
                ctx = s.get("ctx") or {}
                try:
                    verdict = ctx.get("verdict")
                    feature = feature_repo.to_feature(
                        symbol=s["symbol"], signal_type=s["type"],
                        bar_ts=_naive_utc(s["bar_ts"]), ctx=ctx, verdict=verdict,
                    )
                    stored = await feature_repo.upsert(session, feature)
                    # Already captured: only the separate resolver may update
                    # its outcome, using the frozen entry/ATR, not this poll.
                    if stored is not feature:
                        continue
                except Exception:
                    logger.warning("feature_capture_failed", symbol=s.get("symbol"))
                try:
                    bars = s.get("_bars")
                    index = s.get("_index")
                    if bars is not None and index is not None:
                        await collect_outcome(
                            session, symbol=s["symbol"], signal_type=s["type"],
                            bar_ts=_naive_utc(s["bar_ts"]), entry_price=s["price"],
                            bars=bars, entry_index=index, atr=s.get("_atr"),
                        )
                except Exception:
                    logger.warning("outcome_capture_failed", symbol=s.get("symbol"))
            if bars is not None and symbol is not None:
                await resolve_pending_outcomes(session, symbol=symbol, bars=bars)
            await session.commit()
    except Exception:
        logger.warning("outcome_collection_unavailable")


def _naive_utc(bar_ts):
    """Normalise a bar timestamp to naive-UTC for DB storage.

    Bar timestamps are naive ET; the DB stores naive UTC to match the Signal
    table. Converting here keeps the outcome and feature rows joinable to the
    signal rows on the same key.
    """
    try:
        stamp = pd.Timestamp(bar_ts)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("America/New_York")
        return stamp.tz_convert("UTC").tz_localize(None).to_pydatetime()
    except Exception:
        return bar_ts


def _spawn_watch_window(symbol: str, poll: int, tui: bool) -> None:
    """Try to open a new terminal window running watch. Best-effort."""
    import subprocess as _subprocess
    import os as _os
    import sys as _sys

    tui_flag = ["--tui"] if tui else []
    cmd = (
        [_sys.executable, "-m", "src.runner.main", "watch",
         "--symbol", symbol, "--poll", str(poll)]
        + tui_flag
    )
    # Build a shell command that holds the window open
    cmd_str = " ".join(f"'{c}'" if " " in c else c for c in cmd)
    shell_line = f"{cmd_str}; echo 'Press Enter to close…'; read"

    # Try common terminal emulators
    for term in [
        ["gnome-terminal", "--", "bash", "-c", shell_line],
        ["xterm", "-e", "bash", "-c", shell_line],
        ["alacritty", "-e", "bash", "-c", shell_line],
        ["kitty", "bash", "-c", shell_line],
        ["konsole", "-e", "bash", "-c", shell_line],
    ]:
        try:
            _subprocess.Popen(
                term, stdout=_subprocess.DEVNULL, stderr=_subprocess.DEVNULL,
                start_new_session=True, cwd=_os.getcwd())
            print(f"Spawned: {' '.join(term[:2])}")
            return
        except FileNotFoundError:
            continue
    print("Could not spawn a terminal window. Run without --window.\n"
          "Supported: gnome-terminal, xterm, alacritty, kitty, konsole.")


async def watch(symbol: str = "SPY", poll: int = 15, replay: bool = False,
                replay_date: str | None = None, tui: bool = False,
                window: bool = False):
    """Own the vendor task lifecycle; replay never opens live connections.

    When `window` is True, spawn a new terminal window and return immediately.
    """

    # ── window mode: spawn and return ──
    if window and not replay:
        _spawn_watch_window(symbol, poll, tui)
        return
    from src.config import settings
    from src.data.gex_provider import build_provider

    # Ensure the outcome/feature tables exist before the collector writes to
    # them. Only `pipeline` used to call this, so a live `watch` silently failed
    # every outcome write (the collector swallows DB errors by design). Idempotent
    # (CREATE TABLE IF NOT EXISTS), and skipped for pure replay.
    if not replay:
        try:
            from src.db.database import init_db

            await init_db()
        except Exception:
            logger.warning("watch_db_init_failed")

    provider = None
    publisher = None
    if not replay:
        provider = build_provider(settings, on_symbol=symbol)
        if provider.name != "none":
            await provider.start(symbol)
            # Give a streaming provider a few seconds to receive its first
            # message before the first poll reads context().
            if provider.name == "gexfocus":
                await asyncio.sleep(4)
            print(f"GEX: {provider.name} started ({provider.status}).")
            # Publish the stream data to the dashboard on a faster cadence than
            # the signal poll, without touching yfinance. The WebSocket already
            # refreshes every ~2-3s; this just relays it to the shared file.
            publisher = asyncio.create_task(
                _publish_gex_loop(symbol, provider, interval=1), name="gex_publish")
        else:
            provider = None
    try:
        if tui and not replay:
            await _watch_tui(symbol, poll, gexfocus=provider)
        else:
            await _watch_feed(symbol, poll, replay, replay_date, gexfocus=provider)
    finally:
        if publisher is not None:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
        if provider is not None:
            await provider.close()


MULTI_WARMUP_SECONDS = 4.0   # wait for the first stream message (0 in tests)


async def watch_multi(symbols, poll: int = 15, tui: bool = False):
    """One process, ONE `ws/ndf-multi` socket, a signal feed per symbol.

    The vendor allows one multi socket per KEY carrying up to eight tickers, so
    this replaces N `watch` processes (each with its own socket) with a single
    process. Every symbol keeps its own feed, state file, archive and signal
    audit; only the transport is shared. `tui` is ignored beyond the first
    symbol: the in-place dashboard cannot show several tickers at once.
    """
    from src.config import settings
    from src.data.gex_provider import build_provider

    syms = [s.strip().upper() for s in symbols if s and s.strip()]
    if not syms:
        print("multi-symbol watch: no symbols given.")
        return None
    try:
        from src.db.database import init_db

        await init_db()
    except Exception:
        logger.warning("watch_db_init_failed")

    provider = build_provider(settings, on_symbol=None, multi_ws=True)
    if provider.name != "gexfocus":
        print(f"multi-symbol watch needs the gexfocus provider (got '{provider.name}'). "
              "Set GEX_PROVIDER=gexfocus and GEXFOCUS_API_KEY in .env.")
        return None
    started = await provider.start_many(syms)
    if not started:
        print("No supported symbols to watch "
              "(supported: SPX NDX SPY QQQ AAPL MSFT AMZN GOOGL META NVDA TSLA).")
        return None
    skipped = [s for s in syms if s not in started]
    print(f"multi-symbol watch · {provider.name} · ONE multi socket · "
          f"{', '.join(started)}"
          + (f"   (skipped: {', '.join(skipped)} — not streamable)" if skipped else ""))
    print("→ data/gex_live_<SYM>.json + archive per symbol · Ctrl+C to stop")
    await asyncio.sleep(MULTI_WARMUP_SECONDS)  # first stream message

    tasks = []
    for s in started:
        tasks.append(asyncio.create_task(_publish_gex_loop(s, provider, interval=1),
                                         name=f"gex_publish_{s}"))
        tasks.append(asyncio.create_task(
            _watch_feed(s, poll, False, None, gexfocus=provider, tag=s),
            name=f"feed_{s}"))
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await provider.close()
    return started


async def _publish_gex_loop(symbol: str, provider, interval: int = 1) -> None:
    """Relay the provider's stream data to the shared dashboard file.

    Runs faster than the signal poll but reads only the provider's in-memory
    state — no yfinance, no REST, no WebSocket reconnection. The dashboard
    therefore sees fresh NDF/FEP/flip even while signals poll on 1-min bars.

    When the provider has no context (stream rejected, market closed), a
    heartbeat is still written so the dashboard can distinguish "watch is
    alive but GEX is unavailable" from "watch is not running at all".
    """
    while True:
        try:
            ctx = provider.context(symbol)
            if ctx is not None:
                _write_gex_state(symbol, ctx)
                _archive_gex_frame(symbol, ctx)
            else:
                _write_gex_heartbeat(symbol, getattr(provider, "status", ""))
            await _archive_weekly_context(symbol, provider)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(interval)


_weekly_archive_last: dict[tuple[str, str], float] = {}


async def _archive_weekly_context(symbol, provider):
    """Independent cache only; expiry maps never enter live scoring contexts."""
    reader = getattr(provider, "weekly_snapshot", None)
    if not callable(reader):
        return
    import time
    from copy import deepcopy

    from src.config import settings
    from src.data.weekly_gex_store import WeeklyGexStore

    path = settings.gexfocus_weekly_cache
    key = (symbol, path)
    now = time.monotonic()
    if now-_weekly_archive_last.get(key, -float("inf")) < 5:
        return
    snapshot = deepcopy(reader(symbol))
    if snapshot is None:
        return
    _weekly_archive_last[key] = now
    await asyncio.to_thread(WeeklyGexStore(path).capture, symbol, **snapshot)


# One archive file per symbol per day, sampled every 5s independently of the
# faster live publisher. This is a sampled archive, not every vendor event.
# A 6.5h session is ~4,700 rows, roughly 2MB.
_ARCHIVE_EVERY = 5.0      # seconds between archived frames
_archive_last: dict[str, float] = {}
# A dead feed made the publisher re-append the SAME snapshot every 5 s (3,921
# identical stale frames by 12:19 on 2026-12-17). Keep an unchanged stale frame
# at most once a minute: enough to show the outage, not enough to bury the day.
_ARCHIVE_STALE_EVERY = 60.0
_archive_sig: dict[str, tuple] = {}

# Roadmap step #2: fields the vendor already sends but the code discarded.
# Kept in one place so the live state file, the archive and the feature
# snapshot all log the identical set — a factor that exists in one path but
# not another is how the threshold_long bug happened.
_FLOW_KEYS = (
    "buy_premium", "sell_premium", "net_call_premium", "net_put_premium",
    "net_premium_0dte", "net_call_premium_0dte", "net_put_premium_0dte",
    *PREMIUM_SIDE_KEYS, "ndf_filtered", "gex_positive",
    "threshold_long", "threshold_short",
    "gex_calls", "gex_puts", "delta_exposure",
    "vanna_exposure", "charm_exposure", "max_gamma_strike",
    "call_wall_gamma", "put_wall_gamma",
    "_greeks_delta", "_greeks_vanna", "_greeks_charm",
)


def _FLOW_FIELDS(gex_ctx: dict) -> dict:
    """The previously-discarded vendor fields, as a flat dict for logging."""
    return {key: gex_ctx.get(key) for key in _FLOW_KEYS}


def _archive_stable_view(value):
    """Copy of a GEX context without wall-clock age counters (for stale dedupe)."""
    if isinstance(value, dict):
        return {k: _archive_stable_view(v) for k, v in value.items()
                if not str(k).endswith("_seconds")}
    if isinstance(value, list):
        return [_archive_stable_view(v) for v in value]
    return value


def _archive_gex_frame(symbol: str, gex_ctx: dict) -> None:
    """Append the live GEX frame to a daily JSONL archive.

    The shared state file is OVERWRITTEN every tick, so it only ever holds
    the latest frame — everything the dashboard displayed earlier in the day
    was lost. Vendor history is a separate source, not the exact state this
    process observed. Its 3000-record response limit is not a retention limit.

    This keeps a full session of NDF/FEP/flip/ladder on disk, independent of
    the vendor cap. The vendor pushes ~30 NDF records/minute (one every ~2s);
    at `_ARCHIVE_EVERY` = 5s we sample the faster live publisher, ~4,700 rows
    for a 6.5h session (~2MB).
    """
    import json
    import time
    from datetime import datetime
    from pathlib import Path

    now = time.time()
    if now - _archive_last.get(symbol, 0.0) < _ARCHIVE_EVERY:
        return
    _archive_last[symbol] = now

    # Collapse a frozen feed: the same stale snapshot every 5 s is 1,000s of
    # identical rows that carry no information. One row a minute keeps the gap
    # visible to the window and to any later study. The signature must ignore
    # age counters such as `_freshness_seconds`: those tick on every poll even
    # when the snapshot is identical, which previously defeated the collapse
    # and appended stale rows every 5 s (TSLA 2026-12-18 after the close).
    import json as _json

    stale_now = bool(gex_ctx.get("_stale", True))
    if stale_now:
        try:
            sig = _json.dumps(_archive_stable_view(gex_ctx), sort_keys=True, default=str)
        except Exception:      # noqa: BLE001 - a marker must never block the archive
            sig = repr(sorted(gex_ctx.keys()))
        prev = _archive_sig.get(symbol)
        if prev and prev[0] == sig and now - prev[1] < _ARCHIVE_STALE_EVERY:
            return
        _archive_sig[symbol] = (sig, now)
    else:
        # Live frames always archive; clearing the signature makes the first
        # stale frame after a freeze visible even if it matches an earlier one.
        _archive_sig.pop(symbol, None)

    try:
        from zoneinfo import ZoneInfo

        captured = datetime.now(ZoneInfo("America/New_York"))
        day = captured.strftime("%Y-%m-%d")
        path = Path("data") / f"gex_archive_{symbol.upper()}_{day}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        ladder = gex_ctx.get("_greeks", {}).get("gex", {}).get("bars") or []
        record = {
            "ts": captured.isoformat(),
            "schema_version": 3,
            # Complete normalized scoring inputs/settings. Raw multi-Greek maps
            # are deliberately omitted; scorers use ladder + scalar context.
            "scoring_context": {k: v for k, v in gex_ctx.items() if k != "_greeks"},
            # Keep off-hours observations, explicitly marked rather than
            # presenting a repeated closing map as a new live strike map.
            "regular_hours": (captured.weekday() < 5
                              and 930 <= captured.hour * 100 + captured.minute < 1600),
            "data_as_of": gex_ctx.get("_data_as_of"),
            "ladder_as_of": gex_ctx.get("_ladder_as_of"),
            "flow_as_of": gex_ctx.get("_flow_as_of"),
            "stale": gex_ctx.get("_stale", True),
            "ladder_stale": gex_ctx.get("_ladder_stale", True),
            "flow_stale": gex_ctx.get("_flow_stale", True),
            "price": gex_ctx.get("gex_spot"),
            "net_gex": gex_ctx.get("gex_net"),
            "regime": gex_ctx.get("gex_regime"),
            # Structure near price. `regime` is only the sign of net gamma and
            # can say "positive" over a strongly negative local ladder.
            "shape_regime": gex_ctx.get("gex_shape"),
            "flip": gex_ctx.get("gex_flip"),
            "ndf": gex_ctx.get("ndf"),
            "fep": gex_ctx.get("fep"),
            "threshold_long": gex_ctx.get("threshold_long"),
            "threshold_short": gex_ctx.get("threshold_short"),
            "velocity": gex_ctx.get("gex_velocity"),
            # Roadmap step #2: the same WebSocket frame also carries premium
            # splits, 0DTE flow and the Greek exposures. Logging them here
            # costs nothing and gives the factor analysis real columns to test.
            **_FLOW_FIELDS(gex_ctx),
            "ladder": [{"strike": b.get("strike"), "total": b.get("total")}
                       for b in ladder
                       if isinstance(b.get("strike"), (int, float))
                       and isinstance(b.get("total"), (int, float))],
        }
        from src.data.archive_io import archive_lock

        with archive_lock(path.parent):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, allow_nan=False, default=str) + "\n")
    except Exception:
        pass


def _write_gex_heartbeat(symbol: str, status: str) -> None:
    """Write a minimal state file when no GEX context is available.

    Marks the payload unavailable so the dashboard shows the real reason
    rather than a stale timestamp from a previous session.
    """
    import json
    import os
    import tempfile
    from datetime import datetime, timezone
    from pathlib import Path

    try:
        state = Path("data") / f"gex_live_{symbol.upper()}.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "symbol": symbol.upper(),
            "written_at": datetime.now(timezone.utc).isoformat(),
            "provider": "none",
            "stale": True,
            "flow_stale": True,
            "available": False,
            "status": status or "no GEX context",
            "price": None, "net_gex": None, "regime": "unknown",
            "flip": None, "ndf": None, "fep": None, "ladder": [],
        }
        fd, tmp = tempfile.mkstemp(dir=str(state.parent), suffix=".json")
        try:
            with open(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, allow_nan=False, default=str)
            os.replace(tmp, str(state))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass


async def _watch_feed(symbol: str = "SPY", poll: int = 15, replay: bool = False,
                      replay_date: str | None = None, *, gexfocus=None, tag: str | None = None):
    """Live signal feed — shows both momentum alerts and signal verdicts.

    `tag` prefixes every live line so several symbols can share one process
    (multi-symbol watch); with tag=None the output is byte-identical to before.
    """
    emit = (lambda text: print(f"{C['cyan']}{tag}{C['reset']} {text}")) if tag else print
    # Silence structlog so the feed output is clean
    import logging as _logging

    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    if replay:
        day = replay_date
        status = f"Replaying {symbol} — {day}…" if day else f"Replaying {symbol} — latest session…"
        print(f"{C['dim']}  {status}{C['reset']}")
        target, signals, _, _ = await _load_today(symbol, day=day)
        if target is None:
            print(f"No data for {symbol}." + (f" (nothing on or before {day})" if day else ""))
            return
        if day is not None and target.strftime("%Y-%m-%d") != day:
            print(f"{C['yellow']}  ⚠ No data for {day} — showing the most recent session on file "
                  f"({target.strftime('%b %d, %Y')}).{C['reset']}")
        if not signals:
            print(f"No signals for {symbol} on {target.strftime('%b %d, %Y')}.")
            return
        print(f"\n{C['bold']}{'='*56}{C['reset']}")
        print(f"{C['bold']}  {symbol} — {target.strftime('%b %d, %Y')} — {len(signals)} signals{C['reset']}")
        print(f"{C['dim']}  Momentum alerts fire inline every time directional control shifts.{C['reset']}")
        print(f"{C['bold']}{'='*56}{C['reset']}")
        for s in signals:
            print(format_signal(s["time"], s["type"], s["price"], s["ctx"], s.get("bar_ts")))
        print()
        return

    emit(f"{C['bold']}Live signal feed — {symbol}{C['reset']}  (Ctrl+C to stop)")
    emit(f"{C['dim']}Polling every {poll}s. Momentum alerts + curated signals.{C['reset']}")
    seen = set()
    alert_seen: set[str] = set()
    live_cache: dict = {}
    poll_n = 0
    while True:
        try:
            if not _live_extended_open():
                poll_n += 1
                if poll_n * poll >= 60:
                    poll_n = 0
                    now_et = pd.Timestamp.now(tz="US/Eastern").strftime("%H:%M:%S")
                    vendor_status = f" · GEX: {gexfocus.status}" if gexfocus else ""
                    emit(f"  {C['dim']}(market closed — watching… {now_et} ET{vendor_status}){C['reset']}")
                await asyncio.sleep(poll)
                continue
            today, signals, momentum_log, release_log = await _load_today(
                symbol, live=True, alert_seen=alert_seen, gexfocus=gexfocus,
                collect=True, live_cache=live_cache)
            # Emit momentum transitions in the scrolling feed
            for m in momentum_log:
                color = C.get({'building_up': 'green', 'building_down': 'red',
                               'consolidation_squeeze': 'yellow'}.get(m['state'], 'grey'))
                emit(f"{C['dim']}  {m['time']}  {color}{m['tag']}{m['arrow']}  "
                     f"swH={m['swH']:.2f} swL={m['swL']:.2f}  "
                     f"conv={m['conv']:+.2f}{C['reset']}")
            for rl in release_log:
                emit(format_release_alert(rl))
            fresh = 0
            if signals:
                # Emit chronologically so late-arriving re-derived signals
                # don't appear above newer ones.
                signals = sorted(signals, key=lambda s: s.get("bar_ts") or pd.Timestamp.min)
                for s in signals:
                    key = (s["time"], s["type"])
                    if key in seen:
                        continue
                    seen.add(key)
                    _audit_gexfocus(s)
                    if _visible_signal(s):
                        fresh += 1
                        emit(format_signal(s["time"], s["type"], s["price"], s["ctx"],
                                           s.get("bar_ts")))
            if fresh:
                emit(f"  {C['dim']}({fresh} new curated signal{'s' if fresh != 1 else ''}){C['reset']}")
                poll_n = 0
            else:
                # quiet heartbeat every ~60s instead of spamming each poll
                poll_n += 1
                if poll_n * poll >= 60:
                    poll_n = 0
                    now_et = pd.Timestamp.now(tz="US/Eastern").strftime("%H:%M:%S")
                    vendor_status = f" · GEX: {gexfocus.status}" if gexfocus else ""
                    emit(f"  {C['dim']}(watching… {now_et} ET — no new signals{vendor_status}){C['reset']}")
        except Exception:
            logger.warning("watch_error", exc_info=True)
        await asyncio.sleep(poll)


async def _watch_tui(symbol: str = "SPY", poll: int = 15, *, gexfocus=None):
    """Retro in-place dashboard with a dark canvas, boxed sections and scrolling.

    Keys:  ↑/k = newer signals · ↓/j = older · PgUp/PgDn = page · q or Ctrl+C = exit.
    """
    import os as _os
    import select as _select
    import sys as _sys
    import termios as _termios
    import tty as _tty

    import structlog as _structlog

    _structlog.configure(
        wrapper_class=_structlog.make_filtering_bound_logger(
            __import__("logging").CRITICAL))

    # Dark canvas + hidden cursor + alternate screen.
    BG = "\033[48;5;234m"          # dark grey background
    FG = "\033[38;5;252m"          # light foreground
    ENTER_ALT = "\033[?1049h"       # alternate screen buffer
    EXIT_ALT = "\033[?1049l"
    HIDE = "\033[?25l"
    SHOW = "\033[?25h"
    HOME = "\033[H"
    CLEAR = "\033[2J"
    RESET = "\033[0m"

    try:
        width = _os.get_terminal_size().columns
        rows = _os.get_terminal_size().lines
    except OSError:
        width, rows = 84, 30
    width = max(70, min(width, 110))
    rows = max(20, rows)

    seen: set = set()
    alert_seen: set[str] = set()
    live_cache: dict = {}
    signals_rolling: list[dict] = []
    momentum_rolling: list[dict] = []
    release_rolling: list[dict] = []
    scroll = 0

    def rule(label: str = "") -> str:
        if not label:
            return f"{BG}{C['cyan']}{'─' * width}{RESET}"
        pad = max(0, width - len(label) - 4)
        return f"{BG}{C['cyan']}{label}{RESET}{BG}{C['grey']} {'─' * pad}{RESET}"

    def build() -> str:
        nonlocal scroll
        now = pd.Timestamp.now(tz="US/Eastern").strftime("%H:%M:%S")
        out = [f"{BG}{C['bold']}{C['white']} WATCH · {symbol.upper()}{RESET}"
               f"{BG}{C['grey']}   {now} ET   poll {poll}s{RESET}"]

        out.append(rule("SIGNALS"))
        if not signals_rolling:
            out.append(f"{BG}  {C['grey']}waiting for the detector…{RESET}")
        else:
            # Render each signal as its own block so scrolling moves by SIGNAL,
            # not by line.
            cards: list[list[str]] = []
            for s in signals_rolling:
                block = _format_tui_signal(
                    s["time"], s["type"], s["price"], s["ctx"],
                    s.get("bar_ts"), width=width - 2)
                block.append(f"{BG}{C['grey']}{'─' * (width - 2)}{RESET}")
                cards.append(block)

            total = len(cards)
            scroll = max(0, min(scroll, max(0, total - 1)))
            avail = max(6, rows - 8)
            # Fill the visible area with whole cards starting at `scroll`.
            used = 0
            shown = 0
            for card in cards[scroll:]:
                if used + len(card) > avail and shown > 0:
                    break
                out.extend(card)
                used += len(card)
                shown += 1

            nav = f"{BG}  {C['grey']}signal {scroll + 1} of {total}{RESET}"
            if scroll > 0:
                nav += f"{BG}{C['cyan']}  ↑ newer (k){RESET}"
            if scroll + shown < total:
                nav += f"{BG}{C['cyan']}  ↓ older (j){RESET}"
            out.append(nav)

        if release_rolling:
            out.append(rule("⚠ RELEASE WATCH — attention only, no direction"))
            for rl in release_rolling[:3]:
                w = rl["watch"]
                geo = w.get("geometry") or {}
                head = (f"{BG}  {C['yellow']}{rl['time']}{RESET}{BG} "
                        f"{C['white']}{rl['price']:.2f}{RESET}{BG} "
                        f"{C['grey']}vol {w.get('volume_multiple_p99')}x p99"
                        f"  |  spring "
                        f"{str(geo.get('spring_direction','?')).upper()}{RESET}")
                out.append(head)
                or_ = geo.get("orientation")
                if or_:
                    out.append(f"{BG}    {C['grey']}{or_}{RESET}")

        if momentum_rolling:
            out.append(rule("MOMENTUM"))
            mom_colors = {"building_up": C['green'], "building_down": C['red'],
                          "consolidation_squeeze": C['yellow']}
            parts = []
            for m in momentum_rolling[:8]:
                clr = mom_colors.get(m["state"], C['grey'])
                parts.append(f"{C['grey']}{m['time']}{RESET}{BG} {clr}{m['arrow']}{RESET}")
            out.append(f"{BG}  " + f"{C['grey']}│{RESET}{BG} ".join(parts))

        out.append(rule())
        gex_status = f" · GEX {gexfocus.status}" if gexfocus else ""
        out.append(f"{BG}  {C['grey']}j/↓ older · k/↑ newer · g oldest · G newest · q quit{gex_status}{C['reset']}")
        return CLEAR + HOME + "\n".join(out)

    # Put the terminal in raw mode so we can read single keys.
    fd = _sys.stdin.fileno()
    old_settings = None
    interactive = False
    try:
        old_settings = _termios.tcgetattr(fd)
        _tty.setcbreak(fd)
        interactive = True
    except Exception:
        interactive = False

    _sys.stdout.write(ENTER_ALT + HIDE)
    _sys.stdout.flush()

    try:
        while True:
            today, signals, ml, rl_log = await _load_today(
                symbol, live=True, alert_seen=alert_seen, gexfocus=gexfocus,
                collect=True, live_cache=live_cache)
            for rl in rl_log:
                release_rolling.insert(0, rl)
            for s in signals:
                key = (s["time"], s["type"])
                if key in seen:
                    continue
                seen.add(key)
                if _visible_signal(s):
                    signals_rolling.insert(0, s)
                # Persist the signal so the desktop dashboard can render it.
                try:
                    _audit_gexfocus(s)
                except Exception:
                    pass
            seen_momentum = {(m["time"], m["arrow"]) for m in momentum_rolling}
            for m in ml:
                key = (m["time"], m["arrow"])
                if key not in seen_momentum:
                    momentum_rolling.insert(0, m)
                    seen_momentum.add(key)
            signals_rolling[:] = signals_rolling[:200]
            momentum_rolling[:] = momentum_rolling[:50]
            release_rolling[:] = release_rolling[:20]

            _sys.stdout.write(build())
            _sys.stdout.flush()

            # Poll stdin for keys without blocking the refresh cadence.
            waited = 0.0
            quit_now = False

            def clamp(v: int) -> int:
                return max(0, min(v, max(0, len(signals_rolling) - 1)))

            while waited < poll:
                if interactive:
                    ready, _, _ = _select.select([_sys.stdin], [], [], 0.2)
                    if ready:
                        ch = _sys.stdin.read(1)
                        moved = False
                        if ch == "q":
                            quit_now = True
                            break
                        if ch == "\x1b":  # arrow keys arrive as ESC [ A/B/5~/6~
                            seq = _sys.stdin.read(2)
                            if seq == "[A":
                                scroll = clamp(scroll - 1); moved = True
                            elif seq == "[B":
                                scroll = clamp(scroll + 1); moved = True
                            elif seq == "[5":
                                _sys.stdin.read(1)
                                scroll = clamp(scroll - 5); moved = True
                            elif seq == "[6":
                                _sys.stdin.read(1)
                                scroll = clamp(scroll + 5); moved = True
                        elif ch in ("j", "n"):
                            scroll = clamp(scroll + 1); moved = True
                        elif ch in ("k", "p"):
                            scroll = clamp(scroll - 1); moved = True
                        elif ch == "g":
                            scroll = clamp(len(signals_rolling) - 1); moved = True
                        elif ch == "G":
                            scroll = 0; moved = True
                        if moved:
                            _sys.stdout.write(build())
                            _sys.stdout.flush()
                else:
                    await asyncio.sleep(0.2)
                waited += 0.2
            if quit_now:
                break
    finally:
        if interactive and old_settings is not None:
            try:
                _termios.tcsetattr(fd, _termios.TCSADRAIN, old_settings)
            except Exception:
                pass
        _sys.stdout.write(SHOW + EXIT_ALT)
        _sys.stdout.flush()


def _audit_gexfocus(signal):
    """Paired baseline/default scores for later outcome evaluation; no secrets.

    Also serves as the signal log the Tkinter dashboard reads.
    """
    import json
    from pathlib import Path

    if not _current_signal_bar(signal.get("bar_ts")):
        return
    ctx = signal["ctx"]
    gex = ctx.get("gex") or {}

    if ctx.get("signal_stream") == "power_hour":
        power = ctx.get("power_hour") or {}
        record = {
            "symbol": signal.get("symbol"),
            "bar_ts": str(signal.get("bar_ts")),
            "generated_at": str(signal.get("generated_at")),
            "type": signal["type"], "price": signal["price"],
            "verdict": (ctx.get("final_decision") or {}).get("verdict", "WATCH"),
            "decision_policy": "power_hour",
            "setup_verdict": "power_hour",
            "entry_decision": "WATCH", "entry_reason": ctx.get("entry_reason"),
            "final_decision": ctx.get("final_decision"),
            "regime": ctx.get("regime"),
            "reasons": [[True, r] for r in power.get("reasons", [])],
            "power_hour": power,
            "gex_context": _snapshot_gex(gex),
        }
        try:
            path = Path("data/gex_signal_audit.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as file:
                file.write(json.dumps(record, allow_nan=False) + "\n")
        except (OSError, ValueError):
            logger.warning("gex_audit_write_failed")
        return

    # Verdict + factors are computed here so the dashboard can render the
    # same +/− breakdown the terminal shows.
    try:
        verdict, reasons = explain(signal["type"], ctx)
    except Exception:
        verdict, reasons = "?", []

    record = {
        "symbol": signal.get("symbol"),
        "bar_ts": str(signal.get("bar_ts")),
        "generated_at": str(signal.get("generated_at")),
        "type": signal["type"], "price": signal["price"],
        "bars_provider": ctx.get("bars_provider", "unknown"),
        "verdict": verdict,
        "regime": ctx.get("regime"),
        # How long the regime label had held when this fired, and how many
        # times it flipped in the prior 30 min. A fresh/flickering label is the
        # lag signature; recording it lets validation test the hypothesis.
        "regime_dwell": ctx.get("regime_dwell"),
        "regime_flips_30m": ctx.get("regime_flips_30m"),
        # Which scoring profile produced this card, so baseline and experimental
        # labels can be compared later without guessing from the weights.
        "scoring_profile": ctx.get("scoring_profile", "baseline"),
        "decision_policy": ctx.get("decision_policy"),
        "setup_verdict": ctx.get("setup_verdict"),
        "setup_verdict_baseline": ctx.get("setup_verdict_baseline"),
        "setup_verdict_experimental": ctx.get("setup_verdict_experimental"),
        "final_decision": ctx.get("final_decision"),
        "entry_decision": ctx.get("entry_decision"),
        "entry_reason": ctx.get("entry_reason"),
        "price_gamma_candidate": ctx.get("price_gamma_candidate"),
        "snapshot_version": ctx.get("snapshot_version"),
        "gex_score_eligible": ctx.get("gex_score_eligible"),
        # Full immutable decision inputs, not merely a display subset. This
        # provides a recovery source independent of the analysis database.
        "features": json.loads(json.dumps(ctx, default=str, allow_nan=False)),
        "entry_extension_atr": ctx.get("entry_extension_atr"),
        # Both profiles, always, so they can be compared on the same signals.
        "score_baseline_profile": ctx.get("score_baseline_profile"),
        "tier_baseline_profile": ctx.get("tier_baseline_profile"),
        "verdict_baseline": ctx.get("verdict_baseline"),
        "score_experimental_profile": ctx.get("score_experimental_profile"),
        "tier_experimental_profile": ctx.get("tier_experimental_profile"),
        "verdict_experimental": ctx.get("verdict_experimental"),
        "tier": ctx.get("tier"),
        "reasons": [[bool(p), r] for p, r in reasons],
        "baseline_score": ctx.get("baseline_score"), "score": ctx.get("score"),
        "adjustment": ctx.get("gex_score_adjustment"),
        "breakdown": ctx.get("score_breakdown"),
        "vendor": {k: gex.get(k) for k in (
            "_provider", "_data_as_of", "_stale", "_flow_as_of", "_flow_stale",
            "_units", "gex_net_raw", "gex_regime", "gex_flip", "ndf", "fep",
            "threshold_long", "threshold_short", "_status", *_FLOW_KEYS)},
        # Full GEX snapshot at detection time, so the card can be re-rendered
        # later from the record alone. Without this the dashboard recomputed
        # shape/skew from live state, so an old signal showed CURRENT gex and
        # the numbers changed on every restart.
        "gex_context": _snapshot_gex(gex, ctx),
    }
    try:
        path = Path("data/gex_signal_audit.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as file:
            file.write(json.dumps(record, allow_nan=False) + "\n")
    except (OSError, ValueError):
        logger.warning("gex_audit_write_failed")


def _snapshot_gex(gex: dict, ctx: dict | None = None) -> dict:
    """Freeze the GEX state that was used to score this signal.

    The dashboard re-renders cards from the audit log. If it instead read the
    live context, a 10:00 signal would display 13:30's ladder after a restart
    and the numbers would drift on every poll — useless as a record.

    This stores exactly what the card needs: the ladder plus the derived
    shape and skew, computed with the SAME helpers the card uses so the
    frozen values and the rendered values can never disagree.
    """
    if not gex:
        return {}
    ladder = [
        {"strike": b.get("strike"), "total": b.get("total"),
         "calls": b.get("calls"), "puts": b.get("puts")}
        for b in (gex.get("ladder") or [])
        if isinstance(b.get("strike"), (int, float))
    ]
    # A context dict with only the keys the helpers read.
    probe = {
        "gex": {
            "_stale": gex.get("_stale"),
            "gex_spot": gex.get("gex_spot"),
            "ladder": ladder,
        }
    }
    try:
        align = gex_alignment("CALL_BREAKOUT", probe) or {}
    except Exception:
        align = {}
    try:
        asym = gex_asymmetry(probe) or {}
    except Exception:
        asym = {}

    return {
        "as_of": gex.get("_data_as_of"),
        "price": gex.get("gex_spot"),
        "net_gex": gex.get("gex_net"),
        "regime": gex.get("gex_regime"),
        "shape": gex.get("gex_shape"),
        "shape_pos": align.get("shape_pos"),
        "shape_neg": align.get("shape_neg"),
        "flip": gex.get("gex_flip"),
        "ndf": gex.get("ndf"),
        "fep": gex.get("fep"),
        "velocity": gex.get("gex_velocity"),
        "above_bn": (asym.get("above") or 0) / 1e9 if asym else None,
        "below_bn": (asym.get("below") or 0) / 1e9 if asym else None,
        # Structural read at detection time: boundary side, first obstacle,
        # target beyond, and the 5-minute drift. Count-based shape cannot see
        # numbers moving while the sign split stays the same.
        "structure": ((ctx or {}).get("gex_structural")
                      or gex.get("_structural") or None),
        "ladder": ladder,
    }


def _write_vp_state(symbol: str, df, day) -> None:
    """Publish the session-so-far volume profile for the GEX window.

    The GEX window shows price/volume levels (POC, VAH/VAL, HVN) next to the
    gamma ladder so a level that is BOTH a gamma wall and a volume node can be
    told apart from a gamma wall with no traded volume behind it. The window
    reads only shared files, so watch publishes the profile here.

    Session-to-date RTH bars only; a profile spanning warm-up days would smear
    POC/VAH/VAL across prices that are no longer in play. Best-effort — a
    missing file simply omits the section.
    """
    import json
    import os
    import tempfile
    from datetime import datetime, timezone
    from pathlib import Path

    try:
        from src.engine.location import observed_profile
        from src.engine.momentum_setups import completed_bars, market_clock

        if df is None or df.empty or "volume" not in df.columns:
            return
        target = market_clock(day).normalize()
        closed = completed_bars(df, datetime.now(UTC))
        sess = closed[closed.index.normalize() == target]
        # Regular hours only. Premarket volume is thin, so including it places
        # POC/VAH/VAL on prints no regular-session participant treated as value.
        sess = sess.between_time("09:30", "15:59")
        if len(sess) < 5:
            return
        vp = observed_profile(sess, bin_size=df.attrs.get("profile_bin_size", .25))
        if vp is None:
            return
        hvn = vp["hvn"]
        price = float(sess["close"].iloc[-1])
        # Only the nearest nodes are useful next to the ladder; a busy session
        # can produce dozens and drown the panel.
        hvn = sorted(hvn, key=lambda p: abs(p - price))[:8]
        payload = {
            "symbol": symbol.upper(),
            "written_at": datetime.now(timezone.utc).isoformat(),
            "as_of": sess.index[-1].isoformat(),
            "bar_count": int(len(sess)),
            "price": price,
            "method": vp["method"], "approximate": True,
            "bin_size": vp["bin_size"],
            "poc": vp["poc"],
            "vah": vp["vah"],
            "val": vp["val"],
            "hvn": hvn,
            "lvn": vp["lvn"][:8],
        }
        path = Path("data") / f"vp_live_{symbol.upper()}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".json")
        try:
            with open(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, allow_nan=False, default=str)
            os.replace(tmp, str(path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass  # never break the signal feed for a dashboard file


def _write_gex_state(symbol: str, gex_ctx: dict) -> None:
    """Write the latest GEX context to a shared file for the dashboard.

    Atomic write (temp + rename) so the dashboard never reads a half-written
    file. Best-effort — a stale/missing file is detected by the reader.
    """
    import json
    import os
    import tempfile
    from datetime import datetime, timezone
    from pathlib import Path

    try:
        state = Path("data") / f"gex_live_{symbol.upper()}.json"
        state.parent.mkdir(parents=True, exist_ok=True)

        raw = gex_ctx.get("_greeks", {})
        gex_maps = raw.get("gex", {}) if isinstance(raw, dict) else {}
        bars = gex_maps.get("bars") or []

        payload = {
            "symbol": symbol.upper(),
            "written_at": datetime.now(timezone.utc).isoformat(),
            "provider": gex_ctx.get("_provider"),
            "stale": gex_ctx.get("_stale"),
            "flow_stale": gex_ctx.get("_flow_stale"),
            # Aggregate/flow stream and REST ladder have different clocks.
            # A fresh writer heartbeat is not fresh vendor data.
            "data_as_of": gex_ctx.get("_data_as_of"),
            "flow_as_of": gex_ctx.get("_flow_as_of"),
            "ladder_as_of": gex_ctx.get("_ladder_as_of", gex_maps.get("timestamp")),
            "ladder_stale": gex_ctx.get("_ladder_stale"),
            "ladder_poll_seconds": gex_ctx.get("_ladder_poll_seconds"),
            "price": gex_ctx.get("gex_spot"),
            "net_gex": gex_ctx.get("gex_net"),
            "regime": gex_ctx.get("gex_regime"),
            # Structure near price. `regime` is only the sign of net gamma and
            # can say "positive" over a strongly negative local ladder.
            "shape_regime": gex_ctx.get("gex_shape"),
            "flip": gex_ctx.get("gex_flip"),
            "ndf": gex_ctx.get("ndf"),
            "fep": gex_ctx.get("fep"),
            # The flow scorer requires BOTH thresholds; omitting them from the
            # shared file silently disabled the options_flow factor entirely
            # (its all(... is not None) guard never passed).
            "threshold_long": gex_ctx.get("threshold_long"),
            "threshold_short": gex_ctx.get("threshold_short"),
            "net_gex_velocity": gex_ctx.get("gex_velocity"),
            "net_gex_velocity_window": gex_ctx.get("gex_velocity_window"),
            # Roadmap step #2: the same frame's premium splits, 0DTE flow and
            # Greek exposures, so the dashboard and the feature snapshot can
            # both read them without a second API call.
            **_FLOW_FIELDS(gex_ctx),
            "status": gex_ctx.get("_status"),
            "ladder": [{"strike": b.get("strike"), "total": b.get("total"),
                         "calls": b.get("calls"), "puts": b.get("puts"),
                         "gross": b.get("gross")}
                       for b in bars if isinstance(b, dict)],
        }
        fd, tmp = tempfile.mkstemp(dir=str(state.parent), suffix=".json")
        try:
            with open(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, allow_nan=False, default=str)
            os.replace(tmp, str(state))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass  # never break the signal feed for a dashboard file
