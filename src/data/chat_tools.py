"""Local read-only tools for the MCP chat: our own ladder / history / heatmap.

These read the files the context window already writes — the live aggregate
map, the per-expiry gamma store, the session ladder archive, and the context
state log. Only the vanna/charm heatmap hits the vendor, once, on demand.
"""

from __future__ import annotations

import glob
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _live_path(symbol: str) -> Path:
    return Path("data") / f"gex_live_{symbol.upper()}.json"


def _archive_path(symbol: str) -> Path | None:
    files = sorted(glob.glob(f"data/gex_archive_{symbol.upper()}_*.jsonl"), reverse=True)
    return Path(files[0]) if files else None


def _state_log(day: str | None = None) -> Path:
    day = day or datetime.now(ET).date().isoformat()
    return Path("data") / f"context_state_{day}.jsonl"


def _iter_frames(symbol: str):
    """Yield (et, row) for RTH frames of the newest archive."""
    path = _archive_path(symbol)
    if path is None:
        return
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ts = row.get("ts")
        if ts is None:
            continue
        try:
            et = datetime.fromisoformat(str(ts))
        except ValueError:
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=ET)
        et = et.astimezone(ET)
        minutes = et.hour * 60 + et.minute
        if 9 * 60 + 30 <= minutes < 16 * 60:
            yield et, row


def _frames(symbol: str) -> list[dict]:
    out = []
    for et, row in _iter_frames(symbol):
        px = row.get("price")
        if px is None:
            continue
        out.append({"et": et, "t": et.strftime("%H:%M"), "spot": px,
                    "flip": row.get("flip"), "net": row.get("net_gex"),
                    "cw": row.get("call_wall_gamma"), "pw": row.get("put_wall_gamma"),
                    "mg": row.get("max_gamma_strike")})
    return out


def _frames_ladder(symbol: str) -> list[dict]:
    out = []
    for et, row in _iter_frames(symbol):
        px = row.get("price")
        lad = {b["strike"]: b["total"] for b in (row.get("ladder") or [])
               if isinstance(b, dict)
               and isinstance(b.get("strike"), int | float)
               and isinstance(b.get("total"), int | float)}
        if px is None or not lad:
            continue
        out.append({"et": et, "t": et.strftime("%H:%M"), "spot": px, "lad": lad})
    return out


def _recent(frames: list[dict], minutes: int) -> list[dict]:
    """Last `minutes` of the SESSION (anchored to the latest frame, not the wall
    clock), so an after-hours request still returns the final window."""
    if not frames:
        return []
    end = frames[-1]["et"]
    cut = end - timedelta(minutes=minutes)
    picked = [f for f in frames if f["et"] >= cut]
    return picked or frames[-1:]


def _downsample(frames: list[dict], target: int = 60) -> list[dict]:
    if len(frames) <= target:
        return frames
    step = len(frames) / target
    return [frames[int(i * step)] for i in range(target)]


# ── tools ─────────────────────────────────────────────────────────────────


def gex_overview(symbol: str) -> dict:
    """Current aggregate map: spot, net, flip, walls, max gamma, NDF, premiums,
    and the nearest strikes with their call/put split."""
    path = _live_path(symbol)
    if not path.exists():
        return {"error": f"no live map at {path}; is watch running?"}
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"error": "live map unreadable"}
    spot = d.get("price")
    ladder = [b for b in (d.get("ladder") or []) if isinstance(b, dict)
              and isinstance(b.get("total"), int | float)]
    near = []
    if isinstance(spot, int | float):
        near = sorted((b for b in ladder if abs(b["strike"] - spot) <= 8),
                      key=lambda b: -abs(b["total"]))[:12]

    def musd(key):
        v = d.get(key)
        return None if not isinstance(v, int | float) else round(v / 1e6, 1)

    net = d.get("net_gex")
    return {
        "symbol": symbol.upper(), "spot": spot,
        "net_gex_bn": None if not isinstance(net, int | float) else round(net, 2),
        "flip": d.get("flip"), "fep": d.get("fep"),
        "call_wall": d.get("call_wall_gamma"), "put_wall": d.get("put_wall_gamma"),
        "max_gamma_strike": d.get("max_gamma_strike"),
        "ndf_musd": musd("ndf"),
        "call_premium_musd": musd("net_call_premium"),
        "put_premium_musd": musd("net_put_premium"),
        "premium_0dte_musd": musd("net_premium_0dte"),
        "regime": d.get("regime"), "as_of": d.get("data_as_of"),
        "ladder_stale": d.get("ladder_stale"),
        "near_strikes": [{"strike": b["strike"], "total": b.get("total"),
                          "calls": b.get("calls"), "puts": b.get("puts")}
                         for b in near],
    }


def gex_history(symbol: str, minutes: int = 120) -> dict:
    """Session behaviour of spot / flip / net from the archive (downsampled)."""
    frames = _recent(_frames(symbol), int(minutes))
    if not frames:
        return {"error": "no archive frames for today"}
    series = [{"t": f["t"], "spot": round(f["spot"], 2),
               "flip": None if f["flip"] is None else round(f["flip"], 2),
               "net_bn": None if f["net"] is None else round(f["net"], 2)}
              for f in _downsample(frames)]
    spots = [f["spot"] for f in frames]
    flips = [f["flip"] for f in frames if f["flip"] is not None]
    return {
        "symbol": symbol.upper(), "window_min": int(minutes),
        "start": frames[0]["t"], "end": frames[-1]["t"],
        "spot_first": round(spots[0], 2), "spot_last": round(spots[-1], 2),
        "spot_min": round(min(spots), 2), "spot_max": round(max(spots), 2),
        "flip_first": round(flips[0], 2) if flips else None,
        "flip_last": round(flips[-1], 2) if flips else None,
        "series": series,
    }


def price_window(symbol: str, minutes: int = 120) -> dict:
    """Intraday price path (vendor spot, ~5s) for the window."""
    frames = _recent(_frames(symbol), int(minutes))
    if not frames:
        return {"error": "no archive frames for today"}
    spots = [f["spot"] for f in frames]
    step = max(1, len(frames) // 80)
    return {
        "symbol": symbol.upper(), "window_min": int(minutes),
        "start": frames[0]["t"], "end": frames[-1]["t"],
        "first": round(spots[0], 2), "last": round(spots[-1], 2),
        "min": round(min(spots), 2), "max": round(max(spots), 2),
        "change": round(spots[-1] - spots[0], 2),
        "series": [{"t": f["t"], "spot": round(f["spot"], 2)} for f in frames[::step]],
    }


def gamma_shifts(symbol: str, lookback_min: int = 60, window_min: int = 5,
                 threshold_bn: float = 0.1) -> dict:
    """Strikes whose |GEX| gained fast — the "red blinking outline" rule.

    A strike blinks when |gamma| grew by >= max(10% of that frame's max |GEX|,
    `threshold_bn` bn) versus ~`window_min` minutes earlier. This returns the
    strikes that fired over the lookback, with the time and price at the fire.
    Growth in |gamma| is a deal/positioning change; it is not a direction.
    """
    frames = _frames_ladder(symbol)
    window = int(lookback_min) + int(window_min) + 5
    frames = _recent(frames, window)
    if len(frames) < 2:
        return {"error": "not enough archive frames with a ladder"}

    def ref_index(i):
        target = frames[i]["et"] - timedelta(minutes=int(window_min))
        best, bd = None, None
        for j in range(i):
            dd = abs((frames[j]["et"] - target).total_seconds())
            if bd is None or dd < bd:
                bd, best = dd, j
        return best

    # one sample per minute (last frame of that minute)
    per_min: dict[str, int] = {}
    for i, f in enumerate(frames):
        per_min[f["t"]] = i
    idxs = sorted(per_min.values())

    events = []
    for i in idxs:
        ref = ref_index(i)
        if ref is None:
            continue
        fmax = max((abs(v) for v in frames[i]["lad"].values()), default=0.0)
        thr = max(0.1 * fmax, float(threshold_bn) * 1e9)
        for s, v in frames[i]["lad"].items():
            av = frames[ref]["lad"].get(s)
            if av is None:
                continue
            delta = abs(v) - abs(av)
            if delta >= thr and delta > 0:
                events.append({"strike": s, "delta_bn": round(delta / 1e9, 3),
                               "t": frames[i]["t"], "spot": round(frames[i]["spot"], 2),
                               "to_bn": round(v / 1e9, 3)})
    agg: dict = {}
    for e in events:
        a = agg.setdefault(e["strike"], {"strike": e["strike"], "max_delta_bn": 0.0,
                                         "count": 0, "last_t": None, "last_spot": None})
        a["max_delta_bn"] = max(a["max_delta_bn"], e["delta_bn"])
        a["count"] += 1
        a["last_t"], a["last_spot"] = e["t"], e["spot"]
    top = sorted(agg.values(), key=lambda x: -x["max_delta_bn"])[:10]
    recent = [e for e in events if e["t"] >= frames[-1]["t"]][-12:]
    spots = [f["spot"] for f in frames]
    return {
        "symbol": symbol.upper(), "window_min": int(window_min),
        "threshold_bn": float(threshold_bn),
        "rule": "blink = |GEX| grew by >= max(10% of frame max, threshold_bn) "
                "vs ~window_min earlier (the red-outline rule)",
        "spot_first": round(spots[0], 2), "spot_last": round(spots[-1], 2),
        "top_gainers": top, "recent": recent,
    }


def expiry_heatmap(symbol: str, scope: str = "0dte", greeks: str = "gamma",
                   shift_min: int = 15, db: str | None = None) -> dict:
    """Per-expiry exposure concentration by strike (gamma from our store;
    vanna/charm from one live vendor call), plus a NET gamma shift over
    `shift_min` minutes (endpoints only — fast spike/revert is `gamma_shifts`)."""
    from src.config import settings

    db = db or settings.gexfocus_weekly_cache
    scope = scope if scope in ("0dte", "week") else "0dte"
    greeks = greeks if greeks in ("gamma", "vanna", "charm", "all") else "gamma"
    today = datetime.now(ET).date().isoformat()

    def cols_of(exps):
        if scope == "0dte":
            return [exps.index(today)] if today in exps else []
        day = datetime.fromisoformat(today).date()
        fri = (day + timedelta(days=(4 - day.weekday()) % 7)).isoformat()
        return [i for i, e in enumerate(exps) if e <= fri]

    def summarize(exps, strikes, matrix):
        cols = cols_of(exps)
        if not cols or not matrix:
            return None
        pairs = []
        for i, s in enumerate(strikes):
            if i >= len(matrix):
                break
            vals = [matrix[i][c] for c in cols
                    if c < len(matrix[i]) and isinstance(matrix[i][c], int | float)]
            if vals:
                pairs.append((s, sum(vals)))
        pos = sorted([p for p in pairs if p[1] > 0], key=lambda x: -x[1])[:5]
        neg = sorted([p for p in pairs if p[1] < 0], key=lambda x: x[1])[:5]
        return {
            "top_positive": [{"strike": s, "bn": round(v / 1e9, 3)} for s, v in pos],
            "top_negative": [{"strike": s, "bn": round(v / 1e9, 3)} for s, v in neg],
            "net_bn": round(sum(v for _, v in pairs) / 1e9, 3),
        }, pairs

    out: dict = {"symbol": symbol.upper(), "scope": scope,
                 "unit": "dollar_gex_1pct (bn = raw/1e9)"}

    # gamma: from the local store (with a ~30m shift)
    if greeks in ("gamma", "all"):
        try:
            conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT observed_at, normalized FROM expiry_maps WHERE symbol=? "
                "ORDER BY observed_at DESC LIMIT 400", (symbol.upper(),)).fetchall()
            conn.close()
        except sqlite3.Error:
            rows = []
        if rows:
            latest = json.loads(rows[0]["normalized"])
            built = summarize(latest.get("expirations") or [], latest.get("strikes") or [],
                              latest.get("matrix") or [])
            if built:
                out["expirations"] = latest.get("expirations")
                out["gamma"] = built[0]
                older = None
                try:
                    t0 = datetime.fromisoformat(rows[0]["observed_at"])
                    horizon = int(shift_min) * 60
                    for r in rows[1:]:
                        age = (t0 - datetime.fromisoformat(r["observed_at"])).total_seconds()
                        if age >= horizon:
                            n = json.loads(r["normalized"])
                            older = summarize(n.get("expirations") or [],
                                              n.get("strikes") or [],
                                              n.get("matrix") or [])
                            break
                except (TypeError, ValueError):
                    older = None
                out["shift_min"] = int(shift_min)
                if older and older[0].get("net_bn") is not None:
                    omap = dict(older[1])
                    shifts = [{"strike": s, "delta_musd": round((v - omap[s]) / 1e6, 0)}
                              for s, v in built[1] if s in omap and abs(v - omap[s]) >= 1e8]
                    out["gamma_shift_musd"] = shifts[:8]
                else:
                    out["gamma_shift_musd"] = []
        else:
            out["gamma"] = None
            out["note"] = "no local gamma store rows"

    # vanna / charm: one live vendor call
    if greeks in ("vanna", "charm", "all"):
        for greek in (["vanna", "charm"] if greeks == "all" else [greeks]):
            live = _live_greek(symbol, greek)
            if not live:
                out[greek] = None
                out.setdefault("warnings", []).append(f"{greek} unavailable (live fetch failed)")
                continue
            exps, strikes, matrix = live
            built = summarize(exps, strikes, matrix)
            out[greek] = built[0] if built else None
            if built and "expirations" not in out:
                out["expirations"] = exps
    return out


def _live_greek(symbol: str, greek: str):
    """Fetch the live multi-expiry map once and return (expirations, strikes, matrix)."""
    import httpx

    from src.config import settings

    if not settings.gexfocus_api_key:
        return None
    key = "matrix" if greek == "gamma" else f"{greek}_matrix"
    url = settings.gexfocus_base_url.rstrip("/") + f"/trading/mapa_gamma/last/{symbol.lower()}"
    try:
        resp = httpx.get(url, headers={"x-api-key": settings.gexfocus_api_key}, timeout=12)
        if resp.status_code != 200:
            return None
        p = resp.json()
    except Exception:
        return None
    exps = p.get("expirations") or []
    strikes = p.get("strikes") or []
    matrix = p.get(key)
    if not exps or not strikes or not isinstance(matrix, list):
        return None
    return exps, strikes, matrix


def moves_news(hours: int = 3) -> dict:
    """Detected sharp moves today with their time-coincident headlines."""
    path = _state_log()
    if not path.exists():
        return {"error": "no state log for today"}
    cutoff = datetime.now(ET) - timedelta(hours=hours)
    moves: dict = {}
    for line in path.open(encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        for m in (d.get("move_news") or []):
            key = (m.get("symbol"), m.get("start"), m.get("end"))
            moves[key] = m
    out = []
    for m in moves.values():
        try:
            st = datetime.fromisoformat(str(m.get("start")))
        except ValueError:
            continue
        if st.tzinfo is None:
            st = st.replace(tzinfo=ET)
        if st.astimezone(ET) < cutoff:
            continue
        out.append({
            "symbol": m.get("symbol"), "start": m.get("start"), "end": m.get("end"),
            "points": m.get("points"), "atr_multiple": m.get("atr_multiple"),
            "direction": m.get("direction"),
            "headlines": [{"published": h.get("published"), "source": h.get("source"),
                           "title": h.get("title")}
                          for h in (m.get("headlines") or [])[:3]],
        })
    out.sort(key=lambda x: str(x["start"]))
    return {"moves": out[-8:]}


def build_digest(symbol: str) -> str:
    """One compact text block of current state, prepended to chat turns."""
    lines = []
    o = gex_overview(symbol)
    if "error" not in o:
        lines.append(
            f"LIVE {symbol.upper()}: spot {o.get('spot')} · net {o.get('net_gex_bn')}bn "
            f"· flip {o.get('flip')} · call wall {o.get('call_wall')} · put wall "
            f"{o.get('put_wall')} · max gamma {o.get('max_gamma_strike')} · "
            f"NDF {o.get('ndf_musd')}M · 0DTE prem {o.get('premium_0dte_musd')}M")
    h = gex_history(symbol, 60)
    if "error" not in h:
        lines.append(
            f"LAST 60m: spot {h['spot_first']}->{h['spot_last']} "
            f"(lo {h['spot_min']} hi {h['spot_max']}) · flip {h['flip_first']}->{h['flip_last']}")
    mv = moves_news(4)
    for m in (mv.get("moves") or [])[-3:]:
        head = (m.get("headlines") or [{}])[0].get("title", "")
        lines.append(f"MOVE {m.get('symbol')} {m.get('start','')[11:16]} "
                     f"{m.get('points')}pts ({m.get('direction')})"
                     + (f" ~ {head[:80]}" if head else ""))
    return "\n".join(lines)


# ── OpenAI tool schemas ─────────────────────────────────────────────────────


def local_tool_schemas() -> list[dict]:
    def tool(name, desc, props, required=None):
        return {"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props,
                           "required": required or []}}}

    return [
        tool("gex_overview",
             "Current aggregate GEX map: spot, net, flip, call/put walls, max "
             "gamma, NDF, premiums, and the nearest strikes with call/put split.",
             {"symbol": {"type": "string"}}, ["symbol"]),
        tool("gex_history",
             "Session behaviour of spot, gamma flip and net GEX over the last N "
             "minutes (how the ladder/walls migrated).",
             {"symbol": {"type": "string"}, "minutes": {"type": "integer"}}, ["symbol"]),
        tool("price_window",
             "Intraday price path (vendor spot) over the last N minutes.",
             {"symbol": {"type": "string"}, "minutes": {"type": "integer"}}, ["symbol"]),
        tool("gamma_shifts",
             "Strikes whose |GEX| gained fast — the 'red blinking outline' rule "
             "(>= max(10%% of frame max, threshold_bn bn) vs ~window_min earlier). "
             "Returns which strikes fired, when, and the price then.",
             {"symbol": {"type": "string"}, "lookback_min": {"type": "integer"},
              "window_min": {"type": "integer"}, "threshold_bn": {"type": "number"}},
             ["symbol"]),
        tool("expiry_heatmap",
             "Exposure concentration by strike for today's expiry (scope=0dte) or "
             "this week, plus a NET gamma shift over shift_min minutes (endpoints "
             "only — for fast moves use gamma_shifts). greeks=gamma|vanna|charm|all.",
             {"symbol": {"type": "string"},
              "scope": {"type": "string", "enum": ["0dte", "week"]},
              "greeks": {"type": "string",
                         "enum": ["gamma", "vanna", "charm", "all"]},
              "shift_min": {"type": "integer"}}, ["symbol"]),
        tool("moves_news",
             "Detected sharp price moves today with their time-coincident "
             "headlines (timing coincidence, not proven cause).",
             {"hours": {"type": "integer"}}),
    ]


def call_local(name: str, args: dict) -> dict:
    """Dispatch a local tool call. Returns {'error': ...} for unknown names."""
    try:
        if name == "gex_overview":
            return gex_overview(str(args.get("symbol", "")))
        if name == "gex_history":
            return gex_history(str(args.get("symbol", "")), int(args.get("minutes", 120)))
        if name == "price_window":
            return price_window(str(args.get("symbol", "")), int(args.get("minutes", 120)))
        if name == "gamma_shifts":
            return gamma_shifts(str(args.get("symbol", "")),
                                int(args.get("lookback_min", 60)),
                                int(args.get("window_min", 5)),
                                float(args.get("threshold_bn", 0.1)))
        if name == "expiry_heatmap":
            return expiry_heatmap(str(args.get("symbol", "")), str(args.get("scope", "0dte")),
                                  str(args.get("greeks", "gamma")),
                                  int(args.get("shift_min", 15)))
        if name == "moves_news":
            return moves_news(int(args.get("hours", 3)))
    except Exception as exc:  # never let a tool crash the chat loop
        return {"error": f"{name} failed: {str(exc)[:120]}"}
    return {"error": f"unknown tool {name}"}
