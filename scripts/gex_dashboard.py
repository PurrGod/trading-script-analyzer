"""Live GEX terminal dashboard — reads shared state from `watch`.

No WebSocket. No REST. Just reads `data/gex_live_{symbol}.json` written
by the running `watch` process. Refreshes every 5s with zero API cost.
Falls back to a direct REST snapshot when watch isn't writing.

Usage:
    python scripts/gex_dashboard.py --symbol QQQ --interval 5
    python scripts/gex_dashboard.py --symbol SPY --no-read

Requires `watch` to be running with GEX enabled for live data.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

ET = ZoneInfo("America/New_York")

# ── ANSI helpers ──────────────────────────────────────────────────────────
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
GREY = "\033[90m"
WHITE = "\033[97m"
CLEAR = "\033[2J\033[H"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"

SHARED_DIR = "data"
REST_BASE = "https://apitrading.gexfocus.app/trading"


def _bar(value: float, scale: float, width: int = 16) -> str:
    n = int(min(width, abs(value) / scale * width)) if scale else 0
    return "█" * max(0, n)


def _read_shared(symbol: str) -> dict | None:
    """Read the latest shared state (atomic write, no partial reads)."""
    path = os.path.join(SHARED_DIR, f"gex_live_{symbol.upper()}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return __import__("json").load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return None


async def _fetch_rest(key: str, symbol: str) -> dict | None:
    """Fallback REST snapshot when watch isn't writing shared state."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(
                f"{REST_BASE}/greeks/last/{symbol.lower()}",
                headers={"x-api-key": key},
            )
            if r.status_code != 200:
                return None
            g = r.json().get("gex") or {}
            return {
                "provider": "rest-fallback",
                "stale": True,
                "flow_stale": True,
                "price": g.get("spot"),
                "net_gex": (g.get("net_exposure") or 0) / 1e9,
                "regime": "unknown",
                "flip": None,
                "ndf": None,
                "fep": None,
                "status": "REST fallback (no watch)",
                "ladder": [{"strike": b.get("strike"), "total": b.get("total"),
                            "calls": b.get("calls"), "puts": b.get("puts")}
                           for b in (g.get("bars") or []) if isinstance(b, dict)],
            }
    except Exception:
        return None


def render(state: dict, symbol: str, source: str, span: int = 8) -> str:
    """Build the full dashboard frame from shared state."""
    lines: list[str] = []
    now = datetime.now(ET).strftime("%H:%M:%S")

    price = state.get("price")
    flip = state.get("flip")
    ndf = state.get("ndf")
    fep = state.get("fep")
    stale = state.get("stale", True)
    flow_stale = state.get("flow_stale", True)
    regime = state.get("regime", "unknown")
    net = state.get("net_gex")
    written_at = state.get("written_at") or ""
    written = written_at[11:19] if len(written_at) >= 19 else "?"
    # Age of the shared state, in seconds — computed from the ISO timestamp,
    # not from a wall-clock offset.
    age_s: float | None = None
    try:
        from datetime import datetime as _dt

        stamp = _dt.fromisoformat(written_at.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        age_s = (datetime.now(UTC) - stamp).total_seconds()
        written = stamp.astimezone(ET).strftime("%H:%M:%S")   # ET clock, not UTC
    except (ValueError, TypeError, AttributeError):
        age_s = None

    # Data is stale if the vendor flagged it OR watch hasn't written recently.
    write_stale = age_s is None or age_s > 30
    stale = bool(state.get("stale", True)) or write_stale

    ladder = state.get("ladder") or []
    available = state.get("available", True)
    vendor_status = state.get("status") or ""

    # watch is alive but the GEX provider has nothing (stream rejected, or
    # market closed). Say so plainly instead of showing an old ladder.
    if not available or price is None or not ladder:
        write_age = (f"{age_s:.0f}s ago" if age_s is not None and age_s < 90
                     else f"{age_s / 60:.0f}m ago" if age_s is not None
                     else "unknown")
        lines = [
            f"{CLEAR}{BOLD}{WHITE} GEX DASHBOARD · {symbol.upper()}{RESET}"
            f"{GREY}   watch wrote {write_age}{RESET}",
            f"{CYAN}{'─' * 64}{RESET}",
            "",
            f"  {YELLOW}No GEX data available.{RESET}",
            "",
            f"  {GREY}watch is running (file updated {write_age}), but the GEX{RESET}",
            f"  {GREY}provider returned no context.{RESET}",
        ]
        if vendor_status:
            lines.append(f"  {GREY}provider status: {vendor_status}{RESET}")
        lines += [
            "",
            f"  {GREY}Common causes:{RESET}",
            f"  {GREY}  · market closed — GEX has no live quotes{RESET}",
            f"  {GREY}  · WebSocket rejected — another client holds the key{RESET}",
            f"  {GREY}  · API outage on the provider side{RESET}",
            "",
            f"  {GREY}Ctrl+C to exit{RESET}",
        ]
        return "\n".join(lines) + "\n"

    regime_labels = {
        "positive": f"{GREEN}POSITIVE (pinning){RESET}",
        "negative": f"{RED}NEGATIVE (trending){RESET}",
        "unknown": f"{YELLOW}UNKNOWN{RESET}",
        "neutral": f"{YELLOW}NEUTRAL{RESET}",
    }
    regime_disp = regime_labels.get(regime, f"{YELLOW}{regime}{RESET}")

    # Age display: "4s ago" / "2m ago" — never a raw epoch difference.
    if age_s is None:
        age_disp = "age unknown"
    elif age_s < 90:
        age_disp = f"{age_s:.0f}s ago"
    else:
        age_disp = f"{age_s / 60:.0f}m ago"
    age_color = GREEN if (age_s is not None and age_s <= 15) else (
        YELLOW if (age_s is not None and age_s <= 60) else RED)

    # Header
    lines.append(f"{BOLD}{CYAN}{'═' * 66}{RESET}")
    lines.append(
        f"{BOLD}{WHITE}  GEX DASHBOARD · {symbol.upper()}  {RESET}"
        f"{GREY}watch {written}  {age_color}wrote {age_disp}{RESET}"
        f"{GREY}  now {now}  {source}{RESET}"
    )
    lines.append(f"{BOLD}{CYAN}{'═' * 66}{RESET}")
    lines.append("")

    # Price + regime
    lines.append(f"  {BOLD}PRICE{RESET}     {WHITE}{price:,.2f}{RESET}")
    lines.append(f"  {BOLD}REGIME{RESET}    {regime_disp}")
    if flip:
        diff = price - flip
        lines.append(f"  {BOLD}FLIP{RESET}      {flip:,.2f}   {GREY}({diff:+.2f} from spot){RESET}")
    else:
        lines.append(f"  {BOLD}FLIP{RESET}      {GREY}unavailable{RESET}")

    # Flow
    if ndf is not None and not flow_stale:
        ndf_color = GREEN if ndf > 0 else RED
        ndf_dir = "BUYING" if ndf > 0 else "SELLING"
        lines.append(f"  {BOLD}NDF{RESET}       {ndf_color}{ndf / 1e6:+,.0f}M {ndf_dir}{RESET}")
    elif ndf is not None:
        lines.append(f"  {BOLD}NDF{RESET}       {ndf / 1e6:+,.0f}M  {GREY}(stale){RESET}")
    else:
        lines.append(f"  {BOLD}NDF{RESET}       {GREY}—{RESET}")

    if fep is not None:
        pos = "above" if price > fep else "below"
        lines.append(f"  {BOLD}FEP{RESET}       {fep:,.2f}   {GREY}(price {pos}){RESET}")

    net_disp = net
    net_color = GREEN if (net_disp or 0) > 0 else RED
    lines.append(f"  {BOLD}NET GEX{RESET}   {net_color}{net_disp:+,.2f} bn{RESET}"
                 if net_disp is not None else f"  {BOLD}NET GEX{RESET}   {GREY}—{RESET}")

    # Staleness warning — prominent, because stale data must never look live.
    if stale:
        reason = []
        if state.get("stale", True):
            reason.append("vendor flagged stale")
        if write_stale:
            reason.append(f"watch silent {age_disp}")
        lines.append(f"  {RED}{BOLD}⚠ STALE — no live scores applied{RESET}"
                     f"  {GREY}({', '.join(reason)}){RESET}")

    # Strike ladder
    lines.append("")

    if ladder:
        near = [b for b in ladder if abs(b.get("strike", 0) - (price or 0)) <= span]
        near.sort(key=lambda b: b.get("strike") or 0, reverse=True)
        scale = max((abs(b.get("total") or 0) for b in near), default=1.0) or 1.0

        lines.append(
            f"  {BOLD}{CYAN}STRIKE LADDER{RESET}  "
            f"{GREY}(gamma by strike, ±{span} pts · {len(near)} rows){RESET}"
        )

        pos_strikes = [b for b in ladder if (b.get("total") or 0) > 0]
        neg_strikes = [b for b in ladder if (b.get("total") or 0) < 0]
        mag = max(pos_strikes, key=lambda b: b["total"])["strike"] if pos_strikes else None
        cliff = min(neg_strikes, key=lambda b: b["total"])["strike"] if neg_strikes else None
        nearest = min((b.get("strike") or 0 for b in near),
                      key=lambda s: abs(s - (price or 0)), default=None)

        for b in near:
            strike = b.get("strike") or 0
            total = b.get("total") or 0.0
            color = GREEN if total > 0 else RED
            bar = _bar(total, scale)
            tag = ""
            if strike == nearest:
                tag = f"  {YELLOW}◄ SPOT ({price - strike:+.2f}){RESET}"
            elif strike == mag:
                tag = f"  {GREEN}[+ MAGNET: dampens]{RESET}"
            elif strike == cliff:
                tag = f"  {RED}[− SLOPE: accelerates]{RESET}"
            lines.append(
                f"   {WHITE}{strike:>8,.1f}{RESET}  {color}{total / 1e6:>+8,.0f}M{RESET}  "
                f"{color}{bar}{RESET}{tag}"
            )

    lines.append(f"{BOLD}{CYAN}{'═' * 66}{RESET}")
    return f"{CLEAR}" + "\n".join(lines) + "\n"


def interpret(state: dict) -> str:
    """Deterministic read of the current shared state."""
    price = state.get("price")
    flip = state.get("flip")
    ndf = state.get("ndf")
    fep = state.get("fep")
    stale = state.get("stale", True)
    ladder = state.get("ladder") or []

    if price is None:
        return "No data."

    pos = [b for b in ladder if (b.get("total") or 0) > 0]
    neg = [b for b in ladder if (b.get("total") or 0) < 0]
    strongest_pos = max(pos, key=lambda b: b["total"])["strike"] if pos else None
    strongest_neg = min(neg, key=lambda b: b["total"])["strike"] if neg else None

    parts = []
    if stale:
        parts.append("Data is stale — no score adjustments; wait for fresh stream.")
    if flip:
        if price > flip:
            parts.append(f"Above the {flip:,.2f} flip — positive gamma dampens moves. Fades work.")
        else:
            parts.append(f"Below the {flip:,.2f} flip — negative gamma amplifies. Breakouts run.")
    if ndf is not None:
        parts.append(f"NDF {ndf / 1e6:+,.0f}M.")
    if fep:
        parts.append(f"FEP {fep:,.2f} ({'above' if price > fep else 'below'}).")
    if strongest_neg:
        parts.append(f"Slope (accelerator) at {strongest_neg:,.2f}.")
    if strongest_pos:
        parts.append(f"Magnet at {strongest_pos:,.2f}.")

    return " ".join(parts)


async def run(symbol: str, interval: int, show_read: bool, span: int = 8):
    load_dotenv()
    key = os.environ.get("GEXFOCUS_API_KEY", "").strip()

    sys.stdout.write(HIDE_CURSOR)
    sys.stdout.flush()
    no_watch_count = 0
    try:
        while True:
            state = _read_shared(symbol)
            source = "shared" if state else ""
            if state is None:
                # No shared file — fall back to REST, but only occasionally
                no_watch_count += 1
                if no_watch_count >= 3 and key:
                    state = await _fetch_rest(key, symbol)
                    source = "REST (no watch writing)"
                    no_watch_count = 0
                if state is None:
                    frame = (
                        f"{CLEAR}{YELLOW}"
                        f"  {symbol.upper()}: waiting for GEX data…\n"
                        f"  {GREY}Run 'watch --symbol {symbol.upper()}' to start.{RESET}"
                    )
                    sys.stdout.write(frame)
                    sys.stdout.flush()
                    await asyncio.sleep(interval)
                    continue
            else:
                no_watch_count = 0

            frame = render(state, symbol, source, span)
            if show_read:
                read = interpret(state)
                frame += f"  {CYAN}READ{RESET}\n"
                for chunk in _wrap(read, 62):
                    frame += f"  {chunk}\n"
            frame += (
                f"\n  {GREY}Reading watch shared state · "
                f"refresh {interval}s · Ctrl+C to exit{RESET}\n"
            )
            sys.stdout.write(frame)
            sys.stdout.flush()
            await asyncio.sleep(interval)
    finally:
        sys.stdout.write(SHOW_CURSOR + "\n")
        sys.stdout.flush()


def _wrap(text: str, width: int) -> list[str]:
    import textwrap

    return textwrap.wrap(text, width=width) or [""]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--interval", type=int, default=5, help="Refresh seconds")
    parser.add_argument("--no-read", action="store_true", help="Hide the text read")
    parser.add_argument(
        "--span", type=int, default=8,
        help="Strike-ladder half-width in points (default 8; try 15 or 25 for a wider view)",
    )
    parser.add_argument(
        "--window", action="store_true",
        help="Spawn a dedicated terminal window for the dashboard",
    )
    args = parser.parse_args()

    if args.window:
        import os
        import subprocess
        import sys

        span_flag = ["--span", str(args.span)] if args.span != 8 else []
        read_flag = ["--no-read"] if args.no_read else []
        cmd = (
            [sys.executable, "scripts/gex_dashboard.py",
             "--symbol", args.symbol, "--interval", str(int(args.interval))]
            + span_flag + read_flag
        )
        cmd_str = " ".join(f"'{c}'" if " " in c else c for c in cmd)
        shell_line = f"{cmd_str}; echo 'Press Enter to close…'; read"
        for term in [
            ["gnome-terminal", "--", "bash", "-c", shell_line],
            ["xterm", "-e", "bash", "-c", shell_line],
            ["alacritty", "-e", "bash", "-c", shell_line],
            ["kitty", "bash", "-c", shell_line],
            ["konsole", "-e", "bash", "-c", shell_line],
        ]:
            try:
                subprocess.Popen(
                    term, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True, cwd=os.getcwd())
                print(f"Spawned: {' '.join(term[:2])}")
                return
            except FileNotFoundError:
                continue
        print("Could not spawn a window. Run without --window.")
        return

    try:
        asyncio.run(run(args.symbol, max(3, args.interval), not args.no_read,
                        max(1, min(60, args.span))))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
