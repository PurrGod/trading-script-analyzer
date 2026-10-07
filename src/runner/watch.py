"""Live signal feed — prints ScalpMasterV3 signals as they fire, with reasoning.

Usage:
    python -m src.runner.main watch            # live feed, updates as the day runs
    python -m src.runner.main watch --replay   # print the whole day at once
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pandas as pd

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
}


def explain(stype: str, ctx: dict) -> tuple[str, list[str]]:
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
        reasons.append((True, f"Regime AND momentum aligned — strongest setup (measured +$0.05–0.06/share)"))
    elif mom_aligned:
        reasons.append((True, f"Momentum building — clean push out of chop (measured +$0.063/share @30min)"))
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

    # Verdict: momentum-aligned is the strongest setup (measured +$0.063/share).
    pos_count = sum(1 for p, _ in reasons if p)
    neg_count = sum(1 for p, _ in reasons if not p)
    if mom_aligned:
        verdict = "TAKE"
    elif tier == "A" or (tier == "B" and pos_count >= neg_count):
        verdict = "TAKE"
    else:
        verdict = "CAUTION"

    return verdict, reasons


def format_signal(ts: str, stype: str, price: float, ctx: dict) -> str:
    """Render one signal as a clean block."""
    verdict, reasons = explain(stype, ctx)
    vcolor = {"TAKE": C["bg_green"] + C["white"], "CAUTION": C["bg_yellow"] + C["white"],
              "SKIP": C["bg_red"] + C["white"]}[verdict]
    scolor = SIG_COLOR.get(stype, C["white"])

    lines = [
        f"{C['grey']}──────────────────────────────────────────────────────{C['reset']}",
        f" {C['bold']}{ts}{C['reset']}  {scolor}{C['bold']}{stype:<14}{C['reset']}"
        f" @ {C['white']}{price:.2f}{C['reset']}   {vcolor} {verdict} {C['reset']}",
        f" {C['dim']}regime={ctx.get('regime')}  tier={ctx.get('tier')}  "
        f"score={ctx.get('score')}  session={ctx.get('session','')}{C['reset']}",
    ]
    for positive, r in reasons:
        mark = f"{C['green']}+{C['reset']}" if positive else f"{C['red']}−{C['reset']}"
        lines.append(f"   {mark} {r}")
    return "\n".join(lines)


async def _load_today(symbol: str, live: bool = False, alert_seen: set | None = None):
    """Load today's 1-min data with 100-bar warm-up.

    When live=True, fetch fresh bars (yfinance, ~real-time) instead of the
    stale local Databento file, so the feed shows the *current* session.

    alert_seen: set of 'state_date' keys to avoid duplicate momentum alerts
                across polls (only fires once per state-transition per day).
    """
    from src.data.history import fetch_cached, _standardize_df
    from src.engine.context import add_all_context
    from src.engine.indicators import calc_atr
    from src.engine.levels import detect_levels, level_confluence
    from src.engine.momentum import momentum_state
    from src.engine.volume_profile import build_volume_profile, profile_context
    from src.engine.regime import detect_regime
    from src.engine.scoring import score_signal
    from src.engine.signal_detector import SignalDetector

    if alert_seen is None:
        alert_seen = set()

    if live:
        import asyncio
        import yfinance as yf

        raw = await asyncio.to_thread(
            lambda: yf.download(
                symbol, period="2d", interval="1m",
                auto_adjust=True, progress=False,
            )
        )
        df = _standardize_df(raw)
    else:
        end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start = (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%d")
        df = await fetch_cached(symbol, start, end, "1m")

    if df.empty:
        return None, []

    df = df.tail(490).copy()
    try:
        df = add_all_context(df)
    except Exception:
        pass

    # 5-min ATR for level detection / trail basis
    try:
        d5 = df.resample("5min").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}
        ).dropna()
        d5["a5"] = calc_atr(d5["high"].values, d5["low"].values, d5["close"].values, 14)
        df["atr5"] = d5["a5"].reindex(df.index, method="ffill").bfill()
    except Exception:
        df["atr5"] = 0.0

    today = df.index[-1].normalize()
    det = SignalDetector()
    out = []
    last = {}
    prior_mstate = None

    for i in range(100, len(df)):
        w = df.iloc[i-99:i+1]
        # ── momentum-state early alert (every bar, not just on signals) ──
        try:
            oa = w["open"].values; ha = w["high"].values; la = w["low"].values; ca = w["close"].values
            a5 = float(df["atr5"].iloc[i]) if "atr5" in df.columns else 0.0

            # compute ema9 from closes
            ema = ca[-1] if len(ca) < 9 else pd.Series(ca).ewm(span=9, adjust=False).mean().iloc[-1]

            mstate, mdet = momentum_state(oa, ha, la, ca, a5 if a5 > 0 else 0.5, ema9=float(ema))
            mstate_compact = mstate.replace("_", " ")

            # fire alert when transition occurs
            base = df.index[i].strftime("%H:%M")
            alert_key = f"{mstate}_{df.index[i].strftime('%Y-%m-%d')}"

            if df.index[i].normalize() == today and mstate != prior_mstate and alert_key not in alert_seen:
                prior_mstate = mstate
                alert_seen.add(alert_key)
                squeeze_tag = "⚠ SQUEEZE " if "squeeze" in mstate else ""
                arrow = {"building_up": f"▲ {C['green']}BUYERS BUILDING{C['reset']}",
                          "building_down": f"▼ {C['red']}SELLERS BUILDING{C['reset']}",
                          "consolidation_squeeze": f"{C['yellow']}◆ COILING — expansion imminent{C['reset']}",
                          "consolidation": f"{C['grey']}─ balanced{C['reset']}",
                          "reversal_up_weak": f"{C['yellow']}↻ up-reversal attempt{C['reset']}",
                          "reversal_down_weak": f"{C['yellow']}↺ down-reversal attempt{C['reset']}",
                          }.get(mstate, mstate_compact)
                print(f"{C['dim']}  {base}  {squeeze_tag}{arrow}  "
                      f"swH={mdet.get('swing_high',0):.2f} swL={mdet.get('swing_low',0):.2f}  "
                      f"conv={mdet.get('conviction',0):+.2f}{C['reset']}")
        except Exception:
            mstate = "consolidation"
            mdet = {}

        for s in det.evaluate(w, symbol):
            st = s.signal_type.value
            if i - last.get(st, -999) < 3:
                continue
            last[st] = i
            if df.index[i].normalize() != today:
                continue
            row = df.iloc[i]
            regime = detect_regime(w)
            vp = build_volume_profile(w)
            pctx = profile_context(vp, float(s.entry_price))
            ctx = {"regime": regime.value,
                   "momentum": mstate.replace("_", " "),
                   "momentum_sw_hi": mdet.get("swing_high", 0.0),
                   "momentum_sw_lo": mdet.get("swing_low", 0.0),
                   "conviction": mdet.get("conviction", 0.0),
                   "squeeze": mdet.get("squeeze", False),
                   }
            for c in ["session", "above_vwap", "above_prior_close", "htf_15m_trend"]:
                if c in df.columns:
                    v = row.get(c)
                    ctx[c] = bool(v) if c.startswith("above") else v
            ctx.update({f"vp_{k}": v for k, v in pctx.items()})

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

            qs = score_signal(st, ctx)
            ctx["score"] = qs.total
            ctx["tier"] = qs.tier
            out.append({
                "time": df.index[i].strftime("%H:%M"),
                "type": st,
                "price": float(s.entry_price),
                "ctx": ctx,
            })
    return today, out


async def watch(symbol: str = "SPY", poll: int = 15, replay: bool = False):
    """Live signal feed — shows both momentum alerts and signal verdicts."""
    # Silence structlog so the feed output is clean
    import logging as _logging
    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.CRITICAL))

    if replay:
        today, signals = await _load_today(symbol)
        if not signals:
            print(f"No signals for {symbol} today.")
            return
        print(f"\n{C['bold']}{'='*56}{C['reset']}")
        print(f"{C['bold']}  {symbol} — {today.strftime('%b %d, %Y')} — {len(signals)} signals{C['reset']}")
        print(f"{C['dim']}  Momentum alerts fire inline every time directional control shifts.{C['reset']}")
        print(f"{C['bold']}{'='*56}{C['reset']}")
        for s in signals:
            print(format_signal(s["time"], s["type"], s["price"], s["ctx"]))
        print()
        return

    print(f"\n{C['bold']}Live signal feed — {symbol}{C['reset']}  (Ctrl+C to stop)")
    print(f"{C['dim']}Polling every {poll}s. Momentum alerts + curated signals.{C['reset']}\n")
    seen = set()
    alert_seen: set[str] = set()
    poll_n = 0
    while True:
        try:
            today, signals = await _load_today(symbol, live=True, alert_seen=alert_seen)
            fresh = 0
            if signals:
                for s in signals:
                    key = (s["time"], s["type"])
                    if key in seen:
                        continue
                    seen.add(key)
                    fresh += 1
                    print(format_signal(s["time"], s["type"], s["price"], s["ctx"]))
            if fresh:
                print(f"  {C['dim']}({fresh} new curated signal{'s' if fresh != 1 else ''}){C['reset']}")
                poll_n = 0
            else:
                # quiet heartbeat every ~60s instead of spamming each poll
                poll_n += 1
                if poll_n * poll >= 60:
                    poll_n = 0
                    print(f"  {C['dim']}(watching… {datetime.now().strftime('%H:%M:%S')} — no new signals){C['reset']}")
        except Exception:
            logger.warning("watch_error", exc_info=True)
        await asyncio.sleep(poll)