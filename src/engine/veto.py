"""Entry risk gates. Gamma locations are not independent directional forecasts."""
from dataclasses import dataclass

import pandas as pd

from src.engine.entry_geometry import (
    MIN_GAMMA,
    MIN_ROOM_R,
    finite,
    gamma_room,
    price_risk,
)

MAGNET_MIN = MIN_GAMMA
OPPOSING_NEAR = 3.0  # legacy research cutoff only; live gates now use room/R
EXTENSION_ATR = 1.5


@dataclass(frozen=True)
class Veto:
    severity: str
    text: str

    def as_dict(self):
        return {"severity": self.severity, "text": self.text}


def discretionary_vetoes(signal_type, ctx, *, gex=None):
    gex = gex if gex is not None else ctx.get("gex") or {}
    out = []
    room = gamma_room(signal_type, ctx, gex=gex,
                      min_room_r=ctx.get("entry_min_room_r", MIN_ROOM_R))
    if room.state in ("blocked", "invalid"):
        text = (f"positive gamma at {room.obstacle:.2f}: {room.room_r:.2f}R available "
                f"< {ctx.get('entry_min_room_r', MIN_ROOM_R):.2f}R required"
                if room.state == "blocked" else "structural stop already lost")
        out.append(Veto("veto", text))
    elif room.state == "unknown":
        out.append(Veto("warn", room.reason.replace("_", " ")))
    shape = gex.get("gex_shape")
    if shape == "mixed":
        out.append(Veto("warn", "mixed strike counts — context, not proof of pinning"))
    if shape == "negative" and "FADE" in signal_type:
        out.append(Veto("warn", "negative gamma can amplify either direction — verify reversal"))
    ext = ctx.get("entry_extension_atr")
    if "BREAKOUT" in signal_type and finite(ext) and ext >= EXTENSION_ATR:
        out.append(Veto("warn", f"entry extended {ext:.1f}x ATR — wait for a retest"))
    ndf = gex.get("ndf")
    if (gex.get("_flow_stale") is False and finite(ndf) and abs(ndf) > 50e6
            and (ndf > 0) != ("CALL" in signal_type)):
        out.append(Veto("warn", f"flow conflicts: session NDF {ndf/1e6:+.0f}M (advisory)"))
    return out or [Veto("ok", "price risk and observed gamma room clear")]


def headline(vetoes):
    for severity, label in (("veto", "VETO"), ("warn", "CAUTION")):
        for v in vetoes:
            if v.severity == severity:
                return f"{label}: {v.text}"
    return "CLEAR"


def entry_decision(signal_type, ctx, gex=None, *, require_gex=None):
    require_gex = ctx.get("entry_require_gex", True) if require_gex is None else require_gex
    setup = ctx.get("setup_verdict", ctx.get("verdict"))
    if ctx.get("volume_skip_reason"):
        return "NO", ctx["volume_skip_reason"]
    if setup == "SKIP":
        return "NO", "setup SKIP"
    clock = ctx.get("entry_as_of")
    if require_gex and clock is not None:
        try:
            stamp = pd.Timestamp(clock)
            stamp = (stamp.tz_localize("America/New_York") if stamp.tzinfo is None
                     else stamp.tz_convert("America/New_York"))
        except (ValueError, TypeError):
            return "WAIT", "entry clock unavailable"
        if stamp.weekday() >= 5 or not 930 <= stamp.hour*100+stamp.minute < 1600:
            return "WAIT", "outside regular-hours gamma entry policy"
    entry, stop, risk = price_risk(signal_type, ctx, gex)
    if risk is not None and risk <= 0:
        return "NO", "structural stop already lost"
    if require_gex:
        room = gamma_room(signal_type, ctx, gex=gex,
                          min_room_r=ctx.get("entry_min_room_r", MIN_ROOM_R))
        if room.state == "blocked":
            return "NO", (f"positive gamma {room.obstacle:.2f}: only {room.room_r:.2f}R "
                          f"before obstacle; need {ctx.get('entry_min_room_r', MIN_ROOM_R):.2f}R")
        if room.state == "unknown":
            return "WAIT", room.reason.replace("_", " ")
    if risk is None:
        return "WAIT", "structural risk unavailable"
    extension = ctx.get("entry_extension_atr")
    if "BREAKOUT" in signal_type:
        if not finite(extension):
            return "WAIT", "entry extension unavailable"
        if extension >= EXTENSION_ATR:
            return "WAIT", f"entry extended {extension:.1f}x ATR — wait for a retest"
    if setup == "CAUTION":
        return "WAIT", "setup CAUTION"
    if setup == "TAKE":
        return "GO", ((f"price risk and gamma room pass ({room.room_r:.2f}R to obstacle)"
                       if room.room_r is not None else "price risk and observed gamma room pass")
                      if require_gex
                      else "price-only risk checks pass; gamma intentionally excluded")
    return "WAIT", "setup verdict unavailable"


def final_action(signal_type, ctx, *, setup_verdict=None, require_gex=None):
    raw = (setup_verdict if setup_verdict is not None
           else ctx.get("setup_verdict", ctx.get("verdict")))
    decision, reason = entry_decision(
        signal_type, {**ctx, "setup_verdict": raw}, require_gex=require_gex)
    required = ctx.get("entry_require_gex", True) if require_gex is None else require_gex
    if required:
        risk_data = gamma_room(
            signal_type, ctx, min_room_r=ctx.get("entry_min_room_r", MIN_ROOM_R)).as_dict()
    else:
        entry, stop, risk = price_risk(signal_type, ctx)
        risk_data = {"state": "price_only", "entry": entry, "stop": stop, "risk": risk}
    return {"verdict": {"GO": "TAKE", "WAIT": "CAUTION", "NO": "SKIP"}[decision],
            "entry_decision": decision, "reason": reason, "setup_verdict": raw,
            "policy": "risk_v2", "gamma_required": required, "risk": risk_data}
