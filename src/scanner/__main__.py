"""Level scanner: watches GEX walls, max gamma, top gamma bars, OI walls and your own levels.

Alerts when price approaches a level, and notifies on a 5m-confirmed reject or hold.
The LEVEL ALERTS panel in the live context window shows the same state.
"""

from __future__ import annotations

import argparse
import os
import sys

from src.scanner import userlevels
from src.scanner.wiring import LEVELS_FILE

RUN_EPILOG = """\
examples:
  scanner                             watch the default list, 09:30-16:00 ET, every 60 s
  scanner --symbols SPX,QQQ,MU        only these tickers
  scanner --approach-alerts           also print approach heads-ups in the terminal
  scanner --gex-top-n 5 --gex-min-share 0.15
                                      more secondary gamma magnets per side
  scanner --always-on --stale-ok      test outside market hours with last session's bars
  SCANNER_WEBHOOK_URL=https://... scanner
                                      POST each REJECT / HOLD to a webhook

while it runs:
  http://127.0.0.1:8765/alerts        active setups (JSON)
  http://127.0.0.1:8765/events        recent events (JSON)
  http://127.0.0.1:8765/status        per-ticker freshness and NDF slopes

manual levels: scanner levels --help
"""

LEVELS_EPILOG = """\
examples:
  scanner levels list                 every manual level
  scanner levels list MU              one ticker
  scanner levels add MU 770           add 770 for MU (name: USER LEVEL)
  scanner levels add MU 770 --name "Mon 12/14 0DTE"
  scanner levels rm MU 770            remove it

The file is read on every cycle, so changes apply without restarting the scanner.
File: data/scanner_levels.json
"""


def _levels_cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="scanner levels",
        description="Manage your own levels. The scanner picks them up on its next cycle.",
        epilog=LEVELS_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="action", required=True, metavar="{list,add,rm}")
    ls = sub.add_parser("list", help="show manual levels (all tickers, or one)")
    ls.add_argument("symbol", nargs="?", help="ticker, e.g. MU")
    add = sub.add_parser("add", help="add a level for a ticker")
    add.add_argument("symbol", help="ticker, e.g. MU")
    add.add_argument("price", type=float, help="level price, e.g. 770")
    add.add_argument("--name", default=None, help="label shown on alerts (default: USER LEVEL)")
    rm = sub.add_parser("rm", help="remove a level by ticker and price")
    rm.add_argument("symbol")
    rm.add_argument("price", type=float)
    ns = ap.parse_args(argv)

    path = LEVELS_FILE
    if ns.action == "list":
        data = userlevels.listing(path, ns.symbol)
        if not any(data.values()):
            print("no manual levels yet. add one: scanner levels add MU 770")
            return 0
        for sym, rows in data.items():
            if not rows:
                continue
            print(f"{sym}: " + ", ".join(f"{r['price']:g} ({r['name']})" for r in rows))
        return 0
    if ns.action == "add":
        ok = userlevels.add(path, ns.symbol, ns.price, ns.name)
        print(
            f"added {ns.symbol.upper()} {ns.price:g}"
            if ok
            else f"{ns.symbol.upper()} {ns.price:g} already set"
        )
        return 0
    ok = userlevels.remove(path, ns.symbol, ns.price)
    print(
        f"removed {ns.symbol.upper()} {ns.price:g}"
        if ok
        else f"no level {ns.symbol.upper()} {ns.price:g}"
    )
    return 0 if ok else 1


def _run_cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="scanner",
        description=__doc__.splitlines()[0] + "\n\n" + "\n".join(__doc__.splitlines()[2:]).strip(),
        epilog=RUN_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    watch = ap.add_argument_group("what to watch")
    watch.add_argument(
        "--symbols",
        default="",
        help="comma list, e.g. SPX,QQQ,MU (default: the 12-name watchlist)",
    )
    watch.add_argument(
        "--gex-top-n",
        type=int,
        default=3,
        metavar="N",
        help="strongest gamma strikes to watch per side (default 3; 0 = walls only)",
    )
    watch.add_argument(
        "--gex-min-share",
        type=float,
        default=0.25,
        metavar="F",
        help="a gamma strike counts when >= F x the ladder peak (default 0.25)",
    )
    timing = ap.add_argument_group("timing")
    timing.add_argument(
        "--interval",
        type=int,
        default=60,
        metavar="S",
        help="seconds between evaluations (default 60)",
    )
    timing.add_argument(
        "--always-on", action="store_true", help="evaluate outside 09:30-16:00 ET (testing)"
    )
    timing.add_argument(
        "--stale-ok", action="store_true", help="evaluate even when bars look stale (testing)"
    )
    out = ap.add_argument_group("output")
    out.add_argument(
        "--approach-alerts",
        action="store_true",
        help="also print approach heads-ups in the terminal (always in the panel)",
    )
    out.add_argument("--port", type=int, default=8765, help="local API port (default 8765)")
    a = ap.parse_args(argv)

    from src.scanner.app import create_app
    from src.scanner.engine import NOTIFY_KINDS, format_event, webhook_listener
    from src.scanner.models import EV_APPROACH, ScannerConfig
    from src.scanner.wiring import build_default_scanner

    symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()] or None
    cfg = ScannerConfig(interval_s=a.interval, gex_top_n=a.gex_top_n, gex_min_share=a.gex_min_share)
    scanner = build_default_scanner(symbols, cfg=cfg, always_on=a.always_on, stale_ok=a.stale_ok)
    show = NOTIFY_KINDS | ({EV_APPROACH} if a.approach_alerts else set())

    def printer(events) -> None:
        for e in events:
            if e.kind in show:
                print(format_event(e), flush=True)

    scanner.listeners.append(printer)
    url = os.environ.get("SCANNER_WEBHOOK_URL")
    if url:
        scanner.listeners.append(webhook_listener(url))

    import uvicorn

    print(
        f"scanner: {len(scanner.symbols)} tickers · every {a.interval}s · "
        f"top {a.gex_top_n} gamma bars/side · http://127.0.0.1:{a.port}/alerts",
        flush=True,
    )
    uvicorn.run(create_app(scanner), host="127.0.0.1", port=a.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "levels":
        return _levels_cli(argv[1:])
    return _run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
