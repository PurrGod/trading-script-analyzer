"""Step through historical GEX ladders with arrow keys.

Shows one frame at a time and redraws in place, so you can watch the ladder
evolve strike by strike instead of scrolling a long printed list.

Usage:
    python scripts/gex_replay.py --symbol QQQ --until 10:30
    python scripts/gex_replay.py --symbol QQQ --from 10:00 --to 11:00 --step 5

Navigation:
    ← / →      previous / next frame  (also h / l, or , / .)
    ← / →      with Shift: jump 5 frames
    Home / End  first / last frame
    s           toggle step size (1 / 5 / 15 minutes)
    +/-         widen / narrow the strike span
    q / Esc     quit

Pass --print to dump every frame instead of opening the interactive view.

Data source: GEXfocus `/trading/history/greeks/gex` (1-minute snapshots).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

ET = ZoneInfo("America/New_York")

CACHE = Path("/tmp/opencode")
BASE_DEFAULT = "https://apitrading.gexfocus.app"

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
RED, GREEN, YELLOW, CYAN, WHITE, GREY = (
    "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[37m", "\033[90m")
CLEAR = "\033[H\033[J"


_ANSI = __import__("re").compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_colour(text: str) -> str:
    """Remove escape sequences so piped or saved output stays readable."""
    return _ANSI.sub("", text)


# ── data ─────────────────────────────────────────────────────────────────────
def _cache_usable(cache: Path, date: str, max_age_s: float = 300) -> bool:
    """Past sessions are immutable; TODAY's keeps growing, so expire it."""
    if not cache.exists():
        return False
    if date != datetime.now(ET).strftime("%Y-%m-%d"):
        return True
    try:
        return (time.time() - cache.stat().st_mtime) < max_age_s
    except OSError:
        return False


def fetch(symbol: str, date: str) -> list[dict]:
    """Fetch 1-minute GEX snapshots, caching to avoid repeat API calls."""
    cache = CACHE / f"gex_hist_{symbol.lower()}_{date}.json"
    if _cache_usable(cache, date):
        return json.loads(cache.read_text())["data"]

    key = (os.environ.get("GEXFOCUS_API_KEY") or "").strip()
    base = (os.environ.get("GEXFOCUS_BASE_URL") or BASE_DEFAULT).strip()
    r = httpx.get(
        f"{base}/trading/history/greeks/gex",
        params={"ticker": symbol.lower(), "date": date, "limit": 3000},
        headers={"x-api-key": key}, timeout=60,
    )
    r.raise_for_status()
    payload = r.json()
    CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(payload))
    return payload["data"]


def _total(b: dict) -> float:
    t = b.get("total")
    return t if isinstance(t, (int, float)) else 0.0


def analyse(snap: dict, span: int, centre: float | None = None) -> dict:
    """Derive the ladder rows and the read for one snapshot.

    `centre` fixes which strikes are shown. Passing the session's mid-price
    keeps the ladder anchored between frames, so a strike lighting up is
    visible as a change in place instead of the whole display shifting.
    """
    spot = float(snap.get("spot") or 0)
    c = spot if centre is None else centre
    lo, hi = c - span, c + span
    bars = sorted([b for b in (snap.get("bars") or [])
                   if lo <= (b.get("strike") or 0) <= hi],
                  key=lambda b: b.get("strike") or 0, reverse=True)

    pos = [b for b in (snap.get("bars") or [])
           if _total(b) > 0 and lo <= (b.get("strike") or 0) <= hi]
    neg = [b for b in (snap.get("bars") or [])
           if _total(b) < 0 and lo <= (b.get("strike") or 0) <= hi]
    magnet = max(pos, key=_total) if pos else None
    slope = min(neg, key=_total) if neg else None
    nearest = min((b.get("strike") or 0 for b in bars),
                  key=lambda s: abs(s - spot), default=None)

    scale = max((abs(_total(b)) for b in bars), default=1.0) or 1.0
    return {
        "spot": spot, "bars": bars, "magnet": magnet, "slope": slope,
        "nearest": nearest, "scale": scale,
        "net": snap.get("net_exposure") or 0,
        "t": str(snap.get("ts_iso") or "")[11:16],
    }


def magnet_delta(cur: dict, prev: dict | None) -> tuple[str, str]:
    """(arrow, pct) describing how the magnet strength changed."""
    if not prev or not cur.get("magnet") or not prev.get("magnet"):
        return "", ""
    if cur["magnet"].get("strike") != prev["magnet"].get("strike"):
        return f"{CYAN}NEW STRIKE{RESET}", ""
    c, p = _total(cur["magnet"]), _total(prev["magnet"])
    if not p:
        return "", ""
    pct = (c - p) / abs(p) * 100
    if abs(pct) < 1:
        return "→", ""
    arrow = "▲" if pct > 0 else "▼"
    colour = GREEN if pct > 0 else RED
    return f"{colour}{arrow}{RESET}", f"{colour}{pct:+.0f}%{RESET}"


def spot_delta(cur: dict, prev: dict | None) -> str:
    if not prev:
        return ""
    d = cur["spot"] - prev["spot"]
    if abs(d) < 0.005:
        return ""
    colour = GREEN if d > 0 else RED
    return f"{colour}{d:+.2f}{RESET}"


# ── rendering ────────────────────────────────────────────────────────────────
def render_frame(index: int, total_frames: int, snap: dict, snap_prev: dict | None,
                 span: int, symbol: str, date: str,
                 centre: float | None = None,
                 scale: float | None = None) -> str:
    a = analyse(snap, span, centre)
    prev_a = analyse(snap_prev, span, centre) if snap_prev else None
    spot = a["spot"]
    arrow, pct = magnet_delta(a, prev_a)
    d_spot = spot_delta(a, prev_a)

    out = []
    out.append(
        f"{BOLD}{WHITE} GEX REPLAY · {symbol.upper()}{RESET}   "
        f"{GREY}{date}{RESET}   "
        f"{BOLD}{CYAN}{a['t']}{RESET}   "
        f"{GREY}frame {index + 1}/{total_frames}{RESET}"
    )
    out.append(f"{GREY}{'─' * 74}{RESET}")

    net = a["net"]
    net_colour = GREEN if net > 0 else RED
    d_net = ""
    if prev_a:
        diff = (net - prev_a["net"]) / 1e9
        if abs(diff) >= 0.01:
            c = GREEN if diff > 0 else RED
            d_net = f"  {c}{diff:+.2f}{RESET}"

    # Fixed visible width for the SPOT column so NET GEX never jitters.
    # ANSI codes are zero-width, so pad on visible characters only.
    d_spot_visible = 0 if not d_spot else (len(d_spot) - 9)  # strip colour codes
    pad = max(1, 26 - 14 - d_spot_visible)
    out.append(
        f"  SPOT {BOLD}{WHITE}{spot:>8.2f}{RESET} {d_spot}"
        f"{' ' * pad}"
        f"NET GEX {net_colour}{net / 1e9:>+7.2f}bn{RESET}{d_net}"
    )
    out.append("")

    if not a["bars"]:
        out.append(f"  {GREY}(no strikes in range){RESET}")
        return "\n".join(out)

    # One scale for the whole replay so bar lengths are comparable frame to
    # frame; falling back to this frame's max when rendering a one-off.
    bar_scale = scale or a["scale"]
    for b in a["bars"]:
        strike = b.get("strike") or 0
        tot = _total(b)
        colour = GREEN if tot > 0 else RED
        width = int(min(18, abs(tot) / bar_scale * 18)) if bar_scale else 0

        tag = ""
        if strike == a["nearest"]:
            tag = f" {YELLOW}◄ SPOT ({spot - strike:+.2f}){RESET}"
        elif a["magnet"] and strike == a["magnet"]["strike"]:
            tag = f" {GREEN}[+ MAGNET]{RESET} {arrow}{(' ' + pct) if pct else ''}"
        elif a["slope"] and strike == a["slope"]["strike"]:
            tag = f" {RED}[− SLOPE]{RESET}"

        marker = "●" if strike == a["nearest"] else " "
        out.append(
            f"  {marker}{WHITE}{strike:>7.1f}{RESET} "
            f"{colour}{tot / 1e6:>+8,.0f}M{RESET} "
            f"{colour}{'█' * width:<18}{RESET}{tag}"
        )

    out.append("")
    out.append(f"  {GREY}{read_line(a)}{RESET}")
    out.append("")
    out.append(f"{GREY}  ←/→ step · Shift+←/→ jump 5 · s step size · +/- span · q quit{RESET}")
    return "\n".join(out)


def read_line(a: dict) -> str:
    m = a.get("magnet")
    if not m:
        return "No positive gamma in range — negative regime."
    dist = m["strike"] - a["spot"]
    strength = _total(m) / 1e6
    if dist > 0.05:
        return (f"Magnet {m['strike']:.2f} is {dist:+.2f} ABOVE spot "
                f"({strength:+,.0f}M) — pull upward.")
    if dist < -0.05:
        return (f"Magnet {m['strike']:.2f} is {dist:+.2f} BELOW spot "
                f"({strength:+,.0f}M) — pull downward.")
    return (f"Spot is AT the magnet {m['strike']:.2f} "
            f"({strength:+,.0f}M) — expect pinning.")


# ── interactive loop ─────────────────────────────────────────────────────────
def interactive(frames: list[dict], symbol: str, date: str, span: int) -> None:
    import curses

    step_options = [1, 5, 15]
    state = {"i": 0, "span": span, "step": 0}

    def centre() -> float:
        """Anchor the ladder on the session mid so frames don't jump."""
        spots = [float(s.get("spot") or 0) for s in frames]
        return (min(spots) + max(spots)) / 2

    def global_scale() -> float:
        """One bar scale for every frame so lengths are comparable."""
        best = 0.0
        for s in frames:
            for b in (s.get("bars") or []):
                if abs((b.get("strike") or 0) - centre()) <= 60:
                    best = max(best, abs(_total(b)))
        return best or 1.0

    def draw(scr) -> None:
        i = state["i"]
        prev = frames[i - 1] if i > 0 else None
        text = render_frame(i, len(frames), frames[i], prev, state["span"],
                            symbol, date, centre=centre(),
                            scale=global_scale())
        scr.erase()
        try:
            scr.addstr(0, 0, text)
        except Exception:
            pass  # terminal too small; skip the frame rather than crash
        scr.refresh()

    def run(scr):
        curses.curs_set(0)
        scr.keypad(True)
        while True:
            draw(scr)
            key = scr.getch()
            step = step_options[state["step"]]
            if key in (curses.KEY_LEFT, ord("h"), ord(",")):
                state["i"] = max(0, state["i"] - step)
            elif key in (curses.KEY_RIGHT, ord("l"), ord(".")):
                state["i"] = min(len(frames) - 1, state["i"] + step)
            elif key == curses.KEY_SLEFT:
                state["i"] = max(0, state["i"] - 5)
            elif key == curses.KEY_SRIGHT:
                state["i"] = min(len(frames) - 1, state["i"] + 5)
            elif key == curses.KEY_HOME:
                state["i"] = 0
            elif key == curses.KEY_END:
                state["i"] = len(frames) - 1
            elif key == ord("s"):
                state["step"] = (state["step"] + 1) % len(step_options)
            elif key in (ord("+"), ord("=")):
                state["span"] = min(40, state["span"] + 2)
            elif key in (ord("-"), ord("_")):
                state["span"] = max(2, state["span"] - 2)
            elif key in (ord("q"), 27):
                return

    curses.wrapper(run)


def print_frames(frames: list[dict], symbol: str, date: str, span: int,
                 all_frames: bool = False) -> None:
    spots = [float(s.get("spot") or 0) for s in frames]
    centre = (min(spots) + max(spots)) / 2
    best = 0.0
    for s in frames:
        for b in (s.get("bars") or []):
            if abs((b.get("strike") or 0) - centre) <= 60:
                best = max(best, abs(_total(b)))
    scale = best or 1.0

    for i, s in enumerate(frames):
        prev = frames[i - 1] if i > 0 else None
        print(strip_colour(render_frame(i, len(frames), s, prev, span,
                                        symbol, date, centre=centre,
                                        scale=scale)))
        print()


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    ap.add_argument("--span", type=int, default=8, help="Strikes each side of spot")
    ap.add_argument("--from", dest="start", default="09:30", help="HH:MM start")
    ap.add_argument("--to", dest="end", default="16:00", help="HH:MM end")
    ap.add_argument("--until", default=None,
                    help="Convenience: --from 09:30 --to <until>")
    ap.add_argument("--step", type=int, default=1,
                    help="Load every Nth snapshot (default 1). In the "
                         "interactive view use 's' to change the step.")
    ap.add_argument("--all", action="store_true",
                    help="Keep every frame instead of every 15th key moment")
    ap.add_argument("--print", dest="do_print", action="store_true",
                    help="Print every frame instead of opening the viewer")
    args = ap.parse_args()

    load_dotenv()
    date = args.date or datetime.now(ET).strftime("%Y-%m-%d")
    end = args.until or args.end

    snaps = fetch(args.symbol, date)
    frames = [s for s in snaps if args.start <= str(s.get("ts_iso"))[11:16] < end]
    if not frames:
        print(f"No snapshots between {args.start} and {end} on {date}")
        return

    frames = frames[::max(1, args.step)]

    # Colours are only useful on a terminal. When output is redirected or
    # piped, strip the escape sequences so saved text stays readable.
    if args.do_print or not sys.stdout.isatty():
        print_frames(frames, args.symbol, date, args.span)
        return

    interactive(frames, args.symbol, date, args.span)


if __name__ == "__main__":
    main()
