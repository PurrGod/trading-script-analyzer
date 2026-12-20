"""CLI entry point for the ScalpMasterV3 pipeline.

Usage:
    python -m src.runner.main run          # Start live trading pipeline
    python -m src.runner.main backtest     # Run historical backtest
    python -m src.runner.main serve        # Start FastAPI server
"""

import asyncio

import typer
import uvicorn

from src.journal.cli import journal_app
from src.logging_config import get_logger, setup_logging

app = typer.Typer(
    name="scalpmaster",
    help="Headless ScalpMasterV3 Trading Pipeline & AI Regime Evaluator",
)
app.add_typer(journal_app, name="journal")

logger = get_logger(__name__)


@app.command()
def run():
    """Start the live trading pipeline.

    Connects to Alpaca for real-time data, runs the ScalpMasterV3
    indicator engine, and evaluates signals with Gemini AI.

    Requires ALPACA_API_KEY, ALPACA_SECRET_KEY, and GEMINI_API_KEY
    set in the environment or .env file.
    """
    setup_logging()
    logger.info("cli_run_starting")

    from src.runner.pipeline import PipelineOrchestrator

    orchestrator = PipelineOrchestrator()
    try:
        asyncio.run(orchestrator.run())
    except KeyboardInterrupt:
        logger.info("cli_interrupted")
    except Exception:
        logger.exception("cli_fatal_error")
        raise typer.Exit(code=1)


@app.command()
def backtest(
    symbol: str = typer.Option("SPY", help="Ticker symbol to backtest"),
    start: str = typer.Option("2024-01-01", help="Start date (YYYY-MM-DD)"),
    end: str = typer.Option("2024-06-30", help="End date (YYYY-MM-DD)"),
    cooldown: int = typer.Option(1, help="Minimum bars between same signal type (1=no cooldown, 3–5 recommended)"),
    regime: str = typer.Option("off", help="Regime filter: off, trend, fade-only, breakout-only, htf"),
    exit_mode: str = typer.Option("fixed", help="Exit: fixed (1.5x ATR) | tight (validated uniform trail) | regime (adaptive, rejected)"),
    interval: str = typer.Option("1m", help="Data interval: 1m, 5m, 15m, 1h, 1d"),
    min_score: int = typer.Option(0, help="Minimum quality score 0-100 (0=no filter)"),
    level_filter: str = typer.Option("off", help="Supply/demand level filter: off | report | on"),
    level_window: int = typer.Option(240, help="Bars of history for level detection"),
    level_tol: float = typer.Option(0.5, help="Level confluence tolerance (ATR multiples)"),
    print_results: bool = typer.Option(True, help="Print summary to stdout"),
):
    """Run a historical backtest over a date range.

    Downloads historical data via yfinance and replays bars through
    the same indicator engine used in live trading.  Shows MFE/MAE
    runner analysis and win-rate breakdown by session/context.

    Example:
        python -m src.runner.main backtest --symbol QQQ --start 2026-09-01 --end 2026-09-30 --cooldown 3
    """
    setup_logging()
    logger.info("cli_backtest_starting", symbol=symbol, start=start, end=end, cooldown=cooldown)

    from src.runner.backtest import BacktestEngine

    engine = BacktestEngine(cooldown_bars=cooldown, regime_mode=regime, interval=interval, min_score=min_score, exit_mode=exit_mode, level_filter=level_filter, level_window=level_window, level_tol_atr=level_tol)
    try:
        result = asyncio.run(engine.run(symbol, start, end))
    except KeyboardInterrupt:
        logger.info("cli_backtest_interrupted")
        raise typer.Exit(code=0)
    except Exception:
        logger.exception("cli_backtest_fatal_error")
        raise typer.Exit(code=1)

    if print_results:
        typer.echo("\n" + "=" * 55)
        typer.echo(f"  BACKTEST: {symbol}  |  {start} → {end}  |  {interval}  cooldown={cooldown}  regime={regime}")
        typer.echo("=" * 55)
        typer.echo(f"  Signals: {result['total_signals']}  |  "
                   f"Resolved: {result['resolved']}  |  "
                   f"Win rate: {result['win_rate_pct']}%")
        typer.echo(f"  Wins: {result['wins']}  Losses: {result['losses']}  "
                   f"Expired: {result['expired']}")

        # By type
        by_type = result.get("signals_by_type", {})
        if by_type:
            typer.echo("\n  —— By Signal Type ——")
            for stype, stats in by_type.items():
                wr = (stats["wins"] / stats["total"] * 100) if stats["total"] else 0
                typer.echo(f"    {stype:<18} total={stats['total']:<4} "
                           f"wins={stats['wins']:<3} losses={stats['losses']:<3} "
                           f"WR={wr:.1f}%")

        # MFE/MAE
        typer.echo("\n  —— MFE/MAE (ATR multiples) ——")
        typer.echo(f"  Avg MFE: {result['avg_mfe_atr']:.2f}  |  Avg MAE: {result['avg_mae_atr']:.2f}")
        mfe_dist = result.get("mfe_distribution", {})
        if mfe_dist:
            typer.echo("  MFE distribution (how far runners went):")
            for lbl, pct in mfe_dist.items():
                bar = "█" * int(pct / 2)
                typer.echo(f"    {lbl:<12} {pct:>5.1f}%  {bar}")

        # By session
        by_session = result.get("by_session", {})
        if by_session:
            typer.echo("\n  —— Win Rate by Session (ET) ——")
            session_order = ["open", "morning", "lunch", "afternoon", "close"]
            for sess in session_order:
                if sess in by_session:
                    s = by_session[sess]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    {sess:<12} {s['total']:>3}sigs  WR={wr:.1f}%  {bar}")

        # By VWAP
        by_vwap = result.get("by_vwap", {})
        if by_vwap:
            typer.echo("\n  —— Win Rate by VWAP Position ——")
            for key in ["above_vwap", "below_vwap"]:
                if key in by_vwap:
                    s = by_vwap[key]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    typer.echo(f"    {key:<12} {s['total']:>3}sigs  WR={wr:.1f}%")

        # By prior close
        by_prior = result.get("by_prior_close", {})
        if by_prior:
            typer.echo("\n  —— Win Rate vs Prior Close ——")
            for key in ["above_prior", "below_prior"]:
                if key in by_prior:
                    s = by_prior[key]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    typer.echo(f"    {key:<12} {s['total']:>3}sigs  WR={wr:.1f}%")

        # Regime distribution
        by_regime = result.get("by_regime", {})
        if by_regime:
            typer.echo("\n  —— Regime Distribution ——")
            for reg in ["trending_up", "trending_down", "choppy", "transitioning"]:
                if reg in by_regime:
                    r = by_regime[reg]
                    wr = (r["wins"] / r["total"] * 100) if r["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    {reg:<16} {r['total']:>3}sigs  WR={wr:.1f}%  {bar}")

        # HTF context
        by_htf = result.get("by_htf", {})
        if by_htf:
            typer.echo("\n  —— Win Rate by 15-min Trend ——")
            for key in ["up", "down", "flat"]:
                if key in by_htf:
                    s = by_htf[key]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    htf15_{key:<8} {s['total']:>3}sigs  WR={wr:.1f}%  {bar}")

        # Volume profile
        by_va = result.get("by_value_area", {})
        if by_va:
            typer.echo("\n  —— Win Rate by Value Area ——")
            for key in ["inside_va", "outside_va"]:
                if key in by_va:
                    s = by_va[key]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    {key:<12} {s['total']:>3}sigs  WR={wr:.1f}%  {bar}")

        # Supply/demand level confluence
        by_level = result.get("by_level", {})
        if by_level:
            typer.echo("\n  —— Win Rate by Level Confluence (supply/demand) ——")
            for key in ["at_level", "not_at_level"]:
                if key in by_level:
                    s = by_level[key]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    {key:<14} {s['total']:>3}sigs  WR={wr:.1f}%  {bar}")
            if result.get("_filtered_by_level"):
                typer.echo(f"    (filtered out {result['_filtered_by_level']} signals not at a level)")

        # Score bands
        score_bands = result.get("_score_bands", {})
        if score_bands:
            typer.echo("\n  —— Win Rate by Score Tier ——")
            for tier in ["A", "B", "C"]:
                if tier in score_bands:
                    s = score_bands[tier]
                    wr = (s["wins"] / s["total"] * 100) if s["total"] else 0
                    bar = "█" * int(wr / 5)
                    typer.echo(f"    Tier {tier:<2}        {s['total']:>3}sigs  WR={wr:.1f}%  {bar}")
            dist = result.get("_score_distribution", {})
            if dist:
                typer.echo("    " + "  ".join(f"{k}: {v}" for k, v in dist.items()))

        typer.echo("=" * 55 + "\n")

    return result


@app.command()
def gex(
    symbol: str = typer.Option("SPY", help="Ticker symbol"),
    expiration: str = typer.Option(None, help="Expiry YYYY-MM-DD (default: nearest)"),
):
    """Show live Gamma Exposure profile — flip level, call/put walls."""
    setup_logging()
    import yfinance as yf

    from src.data.options import YFinanceChainProvider
    from src.engine.gamma import compute_gex

    provider = YFinanceChainProvider()
    chain = provider.get_chain(symbol, expiration)
    if chain.empty:
        typer.echo("No option chain data available.")
        return

    # Get actual spot price (live, incl. pre/post-market)
    from src.engine.gamma import live_spot

    spot = live_spot(symbol)
    if spot is None:
        typer.echo("Could not determine spot price.")
        return
    t = yf.Ticker(symbol)
    exps = t.options
    actual_expiry = expiration if expiration else (exps[0] if exps else "unknown")

    profile = compute_gex(chain, symbol, actual_expiry, spot)

    typer.echo(f"\n{'='*45}")
    typer.echo(f"  GAMMA PROFILE — {symbol}")
    typer.echo(f"{'='*45}")
    typer.echo(f"  Spot:          ${profile.spot:,.2f}")
    typer.echo(f"  Expiry:        {profile.expiration}")
    typer.echo(f"  Net GEX:       {profile.net_gex:+.3f} bn$  ({'POSITIVE - pinning' if profile.net_gex > 0 else 'NEGATIVE - trending'})")
    typer.echo(f"  Gamma flip:    ${profile.gamma_flip:,.2f}" if profile.gamma_flip else "  Gamma flip:    N/A")
    typer.echo(f"  Call wall:     ${profile.call_wall:,.2f} (resistance)" if profile.call_wall else "  Call wall:     N/A")
    typer.echo(f"  Put wall:      ${profile.put_wall:,.2f} (support)" if profile.put_wall else "  Put wall:      N/A")
    if not profile.per_strike.empty:
        top = profile.per_strike.nlargest(3, "net_gex")
        bottom = profile.per_strike.nsmallest(3, "net_gex")
        typer.echo("\n  Top 3 GEX strikes:")
        for _, r in top.iterrows():
            typer.echo(f"    ${r['strike']:,.0f}  {r['net_gex']:+.4f} bn$")
        typer.echo("  Bottom 3 GEX strikes:")
        for _, r in bottom.iterrows():
            typer.echo(f"    ${r['strike']:,.0f}  {r['net_gex']:+.4f} bn$")
    typer.echo(f"{'='*45}\n")

@app.command()
def serve(
    host: str = typer.Option("0.0.0.0", help="Host to bind to"),
    port: int = typer.Option(8000, help="Port to bind to"),
    reload: bool = typer.Option(False, help="Enable auto-reload"),
):
    """Start the FastAPI control plane server.

    Provides REST endpoints for monitoring signals, win rates,
    and pipeline statistics.

    Example:
        python -m src.runner.main serve --port 8080
    """
    setup_logging()
    logger.info("cli_serve_starting", host=host, port=port)

    uvicorn.run(
        "src.runner.api:app",
        host=host,
        port=port,
        reload=reload,
        log_level="info",
    )


@app.command()
def watch(
    symbol: str = typer.Option("SPY", help="Ticker symbol"),
    symbols: str = typer.Option("", "--symbols",
                                help="Comma list: ONE process, ONE multi socket, a feed per symbol"),
    poll: int = typer.Option(15, help="Seconds between refreshes"),
    replay: bool = typer.Option(False, help="Print a whole session at once instead of live"),
    date: str = typer.Option(None, "--date", "-d", help="Replay a past session (YYYY-MM-DD). Uses local history; rolls back to the prior session if the date has no bars."),
    tui: bool = typer.Option(False, "--tui", help="Retro-style in-place terminal dashboard (like the GEX dashboard)"),
    window: bool = typer.Option(False, "--window", help="Spawn a dedicated terminal window for the watch feed"),
):
    """Live signal feed — shows signals firing with detail and reasoning.

    Example:
        python -m src.runner.main watch                          # scrolling feed
        python -m src.runner.main watch --tui                    # in-place dashboard
        python -m src.runner.main watch --tui --window           # dashboard in its own window
        python -m src.runner.main watch --replay                 # latest session at once
        python -m src.runner.main watch --replay --date 2026-10-05  # a specific past day
    """
    import asyncio

    if symbols:
        from src.runner.watch import watch_multi

        try:
            asyncio.run(watch_multi(symbols.split(","), poll=poll, tui=tui))
        except KeyboardInterrupt:
            typer.echo("\nStopped.")
        return

    from src.runner.watch import watch as _watch

    try:
        asyncio.run(_watch(symbol=symbol, poll=poll, replay=replay, replay_date=date, tui=tui, window=window))
    except KeyboardInterrupt:
        typer.echo("\nStopped.")


@app.command("gexpub")
def gexpub(
    symbols: str = typer.Option("QQQ,SPY,NVDA", "--symbols", "-s",
                                help="Comma-separated tickers (one vendor socket each; capped at 3)"),
    interval: float = typer.Option(1.0, help="Seconds between live-file relays"),
):
    """Publish GEX for several tickers from ONE process (no signal feed).

    One REST poll + one websocket per ticker, inside a single process so the
    vendor's per-key stream limit is respected instead of several `watch`
    processes fighting over it. Writes the same `gex_live` / archive / weekly
    files `watch` does, so the context windows and `gexwin` read them unchanged.

    Example:
        python -m src.runner.main gexpub --symbols QQQ,SPY,NVDA
    """
    import asyncio

    from src.runner.gexpub import parse_symbols, publish

    try:
        asyncio.run(publish(parse_symbols(symbols), interval=interval))
    except KeyboardInterrupt:
        typer.echo("\nStopped.")


@app.command()
def brief(
    symbol: str = typer.Option("SPY", help="Ticker symbol"),
    ai: bool = typer.Option(True, "--ai/--no-ai", help="Use Gemini for the economy summary (needs GEMINI_API_KEY)"),
    save: bool = typer.Option(True, "--save/--no-save", help="Save the brief to data/briefs/ (state JSON + markdown journal)"),
    premarket: bool = typer.Option(True, "--premarket/--no-premarket", help="Include the extended-hours gapper scan"),
):
    """Pre-market brief: context, calendar, headlines, gapper scan, AI read.

    Sets the day's character (risk-on/off, trend bias, event risk).
    Context only — entries still come from price signals.

    Example:
        python -m src.runner.main brief
        python -m src.runner.main brief --no-ai --no-save
    """
    from src.runner.brief import print_brief

    print_brief(symbol=symbol, ai=ai, save=save, premarket=premarket)


@app.command()
def orb(
    symbol: str = typer.Option("SPY", help="Ticker symbol"),
    or_minutes: int = typer.Option(15, "--or", help="Opening-range length in minutes"),
    poll: int = typer.Option(15, help="Seconds between refreshes"),
    replay: bool = typer.Option(False, help="Show today's ORB once instead of live"),
):
    """Opening Range Breakout feed — the validated intraday strategy.

    Shows the 09:30–09:45 range, then alerts on the first 1-min close beyond
    it with entry, stop (opposite edge), 2R target, and confluence checks.

    Example:
        python -m src.runner.main orb              # live
        python -m src.runner.main orb --replay     # today's setup
    """
    import asyncio

    from src.runner.orb import orb_watch

    try:
        asyncio.run(orb_watch(symbol=symbol, or_minutes=or_minutes, poll=poll, replay=replay))
    except KeyboardInterrupt:
        typer.echo("\nStopped.")


# ---------------------------------------------------------------------------
# Windows — the standalone Tkinter tools, made discoverable from the CLI.
# The scripts stay runnable on their own; these just forward their flags.
# ---------------------------------------------------------------------------
@app.command("gex-window")
def gex_window(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    font: int = typer.Option(12, help="Font size"),
    span: int = typer.Option(10, help="Strike-ladder half-width in points"),
    ai: bool = typer.Option(False, "--ai", help="Start the AI GEX read (OpenRouter)"),
):
    """Live GEX ladder window — walls, magnet, slope, flip.

    Reads the shared state `watch` publishes; it never opens its own GEX
    connection, so it can run alongside watch safely.

    Keys: d toggles the detailed READ stats · a toggles the AI read.

    Example:
        python -m src.runner.main gex-window --symbol QQQ
        python -m src.runner.main gex-window --symbol QQQ --font 14 --span 20
        python -m src.runner.main gex-window --symbol QQQ --ai
    """
    from src.runner.tools import flags, launch

    launch("gex_window", flags(symbol=symbol, font=font, span=span, ai=ai))


@app.command("signals-window")
def signals_window(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    font: int = typer.Option(11, help="Font size"),
    source: str = typer.Option(None, help="JSONL signal log (default: data/gex_signal_audit.jsonl)"),
    all_days: bool = typer.Option(False, "--all-days", help="Show every day in the log, not just today"),
):
    """Signal cards window — verdicts with the +/- factor breakdown.

    Shows today's signals by default; use --all-days for full history.

    Example:
        python -m src.runner.main signals-window --symbol QQQ
        python -m src.runner.main signals-window --all-days
    """
    from src.runner.tools import flags, launch

    launch("signal_dashboard",
            flags(symbol=symbol, font=font, source=source, all_days=all_days))


@app.command("gex-weekly-window")
def gex_weekly_window(
    symbol: str = typer.Option("QQQ", "--symbol", "-s"),
    cache: str = typer.Option(None, "--cache", help="Weekly SQLite cache path"),
    font: int = typer.Option(11, "--font"),
):
    """Separate cached expiry GEX + session NDF window. No API connection."""
    from src.runner.tools import flags, launch

    launch("weekly_gex_window", flags(symbol=symbol.upper(), cache=cache, font=font))


@app.command("gex-weekly-collect")
def gex_weekly_collect(
    symbol: str = typer.Option("QQQ", "--symbol", "-s"),
    cache: str = typer.Option(None, "--cache"),
    ndf_history: bool = typer.Option(True, "--ndf-history/--no-ndf-history",
                                    help="Cache available current-week daily session NDF history"),
):
    """One-shot weekly cache bootstrap; continuous collection belongs to watch."""
    import json

    from src.config import settings
    from src.data.weekly_gex_collect import collect_once

    try:
        report = asyncio.run(collect_once(symbol, settings.gexfocus_api_key,
                                         cache=cache or settings.gexfocus_weekly_cache,
                                         ndf_history=ndf_history))
    except ValueError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from None
    except Exception:
        typer.echo("Weekly collection unavailable; cached data retained. No live scores changed.")
        raise typer.Exit(1) from None
    typer.echo(json.dumps(report, indent=2))


@app.command("gex-weekly-list")
def gex_weekly_list(
    symbol: str = typer.Option("QQQ", "--symbol", "-s"),
    cache: str = typer.Option(None, "--cache"),
):
    """List saved weeks offline; never fetch vendor data."""
    from src.config import settings
    from src.data.weekly_gex_store import WeeklyGexStore

    store = WeeklyGexStore(cache or settings.gexfocus_weekly_cache)
    weeks = store.weeks(symbol.upper())
    for week in weeks:
        typer.echo(f"Week {week} · {len(store.snapshots(symbol.upper(), week))} saved expiry maps")
    if not weeks:
        typer.echo("No saved weekly data. Run watch or gex-weekly-collect first.")


@app.command("context-window")
def context_window(
    symbol: str = typer.Option("SPY", "--symbol", "-s", help="Ticker symbol"),
    font: int = typer.Option(11, help="Font size"),
    interval: int = typer.Option(20, help="Headline poll / minimum AI refresh seconds (floor 20)"),
    ai: bool = typer.Option(False, "--ai", help="Add an OpenRouter market read"),
    ai_interval: int = typer.Option(180, help="Seconds between AI reads (steady cadence; floor 120)"),
):
    """LEGACY Tkinter context window (archived fallback; primary: context-web).

    Same information as the web window, rendered with Tkinter. Kept runnable
    from vault/ — see vault/.

    Example:
        python -m src.runner.main context-window --symbol QQQ --ai
    """
    from src.runner.tools import VAULT, flags, launch

    launch("live_context_window_tk",
           flags(symbol=symbol, font=font, interval=interval, ai=ai,
                 ai_interval=ai_interval), directory=VAULT)


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _stable_port(salt: str, base: int = 8800, span: int = 120) -> int:
    """A deterministic port so the page ORIGIN stays stable across launches.

    localStorage (pane sizes, panel arrangement, every per-ticker pref) is keyed
    by origin INCLUDING the port. The old random `_free_port()` gave each launch
    a new origin, so the store was empty on every reopen and the layout reverted
    to default. Derive the port from the window's identity (hashlib — builtin
    hash() is salted per process) and step forward until one is free.
    """
    import hashlib
    import socket

    h = int(hashlib.sha1(salt.encode()).hexdigest(), 16)
    first = base + (h % span)
    for i in range(40):
        port = base + ((first - base + i) % span)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return _free_port()


def _system_python() -> str | None:
    """A python that can import gi/Gtk/WebKit2 (the venv cannot)."""
    import subprocess
    import sys

    probe = ("import gi; gi.require_version('Gtk','3.0'); "
             "gi.require_version('WebKit2','4.1')")
    candidates = ["/usr/bin/python3"]
    if sys.executable not in candidates:
        candidates.append(sys.executable)
    for exe in candidates:
        try:
            ok = subprocess.run([exe, "-c", probe], capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if ok.returncode == 0:
            return exe
    return None


@app.command("context-web")
def context_web(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    interval: int = typer.Option(20, help="Headline poll seconds (floor 20)"),
    ai: bool = typer.Option(True, "--ai/--no-ai", help="OpenRouter market read"),
    ai_interval: int = typer.Option(180, help="Seconds between AI reads (steady cadence; floor 120)"),
):
    """Live context in a native web window (lightweight-charts, no browser).

    Starts the data server in the venv, then a GTK3+WebKit2 window under the
    SYSTEM python. Closing the window stops the server. The legacy Tk window
    remains available as context-window.

    Example:
        python -m src.runner.main context-web --symbol QQQ
    """
    import os
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sys_python = _system_python()
    if sys_python is None:
        typer.echo("No python with GTK3 + WebKit2 found. "
                   "On Fedora: sudo dnf install python3-gobject webkit2gtk4.1", err=True)
        raise typer.Exit(1)

    # Stable per-symbol port: localStorage is origin-scoped, so a random port
    # would wipe the saved layout on every reopen.
    port = _stable_port(f"ctx:{symbol.upper()}")
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ,
           "CONTEXT_WEB_SYMBOL": symbol.upper(),
           "CONTEXT_WEB_INTERVAL": str(interval),
           "CONTEXT_WEB_AI_INTERVAL": str(ai_interval),
           "CONTEXT_WEB_AI": "1" if ai else "0"}
    # The data server's output goes to a log file: structlog and library debug
    # lines would otherwise print into this terminal. Check the log for errors.
    log_path = Path("/tmp/scalpmaster_context_web.log")
    log_file = open(log_path, "w")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.web.dashboard:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=root, env=env, stdout=log_file, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        healthy = False
        while time.monotonic() < deadline:
            if server.poll() is not None:
                typer.echo(f"Data server exited early (code {server.returncode}).", err=True)
                raise typer.Exit(1)
            try:
                with urllib.request.urlopen(f"{url}/api/health", timeout=1) as r:
                    if r.status == 200:
                        healthy = True
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.25)
        if not healthy:
            typer.echo("Data server did not become healthy within 30s.", err=True)
            raise typer.Exit(1)
        typer.echo(f"  data server log: {log_path}")

        window = subprocess.Popen(
            [sys_python, str(root / "scripts" / "context_web_window.py"),
             "--url", f"{url}/?symbol={symbol.upper()}",
             "--title", f"Live Context · {symbol.upper()}"])
        try:
            window.wait()
        except KeyboardInterrupt:
            window.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        log_file.close()



@app.command("context-multi")
def context_multi(
    symbols: str = typer.Option("SPX,QQQ", "--symbols", help="Fixed sections, e.g. SPX,QQQ"),
    third: str = typer.Option("NVDA", "--third", help="Initial third symbol (pickable in the window)"),
):
    """Several GEX sections (ladder + GEX + chart) in ONE window, ONE server.

    The server is started for the FIRST symbol (that one is warm); the other
    sections ask the SAME server for their symbol (/api/section), so N sections
    no longer need N servers. Only the vendor's supported tickers can be a live
    section (AMD/MU have no vendor GEX feed at all).

    Example:
        python -m src.runner.main context-multi --symbols SPX,QQQ --third NVDA
    """
    import os
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sys_python = _system_python()
    if sys_python is None:
        typer.echo("No python with GTK3 + WebKit2 found. "
                   "On Fedora: sudo dnf install python3-gobject webkit2gtk4.1", err=True)
        raise typer.Exit(1)

    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:3]
    if not syms:
        typer.echo("--symbols is empty", err=True)
        raise typer.Exit(1)
    first = syms[0]
    port = _stable_port(f"ctxmulti:{first}")     # stable origin => layout sticks
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "CONTEXT_WEB_SYMBOL": first, "CONTEXT_WEB_AI": "1"}
    log_path = Path("/tmp/scalpmaster_context_multi.log")
    log_file = open(log_path, "w")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.web.dashboard:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=root, env=env, stdout=log_file, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        healthy = False
        while time.monotonic() < deadline:
            if server.poll() is not None:
                typer.echo(f"Data server exited early (code {server.returncode}).", err=True)
                raise typer.Exit(1)
            try:
                with urllib.request.urlopen(f"{url}/api/health", timeout=1) as r:
                    if r.status == 200:
                        healthy = True
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.25)
        if not healthy:
            typer.echo("Data server did not become healthy within 30s.", err=True)
            raise typer.Exit(1)
        typer.echo(f"  data server log: {log_path}")
        query = f"?symbols={','.join(syms)}&third={third.upper()}"
        window = subprocess.Popen(
            [sys_python, str(root / "scripts" / "context_web_window.py"),
             "--url", f"{url}/sections.html{query}",
             "--title", f"GEX Sections · {', '.join(syms)}"])
        try:
            window.wait()
        except KeyboardInterrupt:
            window.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        log_file.close()


@app.command("replay-web")
def replay_web(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    date: str = typer.Option(None, "--date", "-d", help="Session (YYYY-MM-DD); default newest"),
):
    """Study a past GEX session in the web replay window (ladder + chart + GEX).

    Reuses the context window's look (lightweight-charts) but scrubs a stored
    session instead of polling live state. Server: src.web.replay_app.

    Example:
        python -m src.runner.main replay-web --symbol QQQ --date 2026-12-04
    """
    import os
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sys_python = _system_python()
    if sys_python is None:
        typer.echo("No python with GTK3 + WebKit2 found. "
                   "On Fedora: sudo dnf install python3-gobject webkit2gtk4.1", err=True)
        raise typer.Exit(1)

    port = _stable_port(f"replay:{symbol.upper()}")   # stable origin => layout sticks
    base = f"http://127.0.0.1:{port}"
    log_path = Path("/tmp/scalpmaster_replay_web.log")
    log_file = open(log_path, "w")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.web.replay_app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=root, env=dict(os.environ), stdout=log_file, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        healthy = False
        while time.monotonic() < deadline:
            if server.poll() is not None:
                typer.echo(f"Replay server exited early (code {server.returncode}).", err=True)
                raise typer.Exit(1)
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=1) as r:
                    if r.status == 200:
                        healthy = True
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.25)
        if not healthy:
            typer.echo("Replay server did not become healthy within 30s.", err=True)
            raise typer.Exit(1)
        typer.echo(f"  replay server log: {log_path}")
        query = f"?replay=1&symbol={symbol.upper()}"
        if date:
            query += f"&date={date}"
        window = subprocess.Popen(
            [sys_python, str(root / "scripts" / "context_web_window.py"),
             "--url", f"{base}/replay.html{query}",
             "--title", f"GEX Replay · {symbol.upper()}"])
        try:
            window.wait()
        except KeyboardInterrupt:
            window.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        log_file.close()


@app.command("swing-web")
def swing_web(
    symbol: str = typer.Option("SPX", "--symbol", "-s", help="Ticker symbol"),
):
    """Open the Swing Positioning window (options positioning by expiry/strike).

    Pick expiries (next week, the week after, later) and see gamma + delta
    exposure by strike, walls, max gamma and expected move.  Server:
    src.web.swing_app.

    Example:
        python -m src.runner.main swing-web --symbol SPX
    """
    import os
    import subprocess
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sys_python = _system_python()
    if sys_python is None:
        typer.echo("No python with GTK3 + WebKit2 found. "
                   "On Fedora: sudo dnf install python3-gobject webkit2gtk4.1", err=True)
        raise typer.Exit(1)

    port = _stable_port(f"swing:{symbol.upper()}")
    base = f"http://127.0.0.1:{port}"
    log_path = Path("/tmp/scalpmaster_swing_web.log")
    log_file = open(log_path, "w")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.web.swing_app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=root, env=dict(os.environ), stdout=log_file, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        healthy = False
        while time.monotonic() < deadline:
            if server.poll() is not None:
                typer.echo(f"Swing server exited early (code {server.returncode}).", err=True)
                raise typer.Exit(1)
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=1) as r:
                    if r.status == 200:
                        healthy = True
                        break
            except (urllib.error.URLError, OSError):
                time.sleep(0.25)
        if not healthy:
            typer.echo("Swing server did not become healthy within 30s.", err=True)
            raise typer.Exit(1)
        typer.echo(f"  swing server log: {log_path}")
        query = f"?symbol={symbol.upper()}"
        window = subprocess.Popen(
            [sys_python, str(root / "scripts" / "context_web_window.py"),
             "--url", f"{base}/swing.html{query}",
             "--title", f"Swing Positioning · {symbol.upper()}"])
        try:
            window.wait()
        except KeyboardInterrupt:
            window.terminate()
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
        log_file.close()


@app.command("replay")
def replay(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    date: str = typer.Option(None, "--date", "-d", help="Session to study (YYYY-MM-DD)"),
    span: int = typer.Option(8, help="Strike-ladder half-width in points"),
    font: int = typer.Option(11, help="Font size"),
    focus: float = typer.Option(None, help="Strike to chart in the history panel"),
    baseline: str = typer.Option("fixed", help="Bar scale: fixed | session | frame"),
    magnet_floor: float = typer.Option(1000.0, help="Min |GEX| in millions to count as a magnet"),
    rows: int = typer.Option(0, help="Max ladder rows (0 = fill the panel)"),
    list_sessions: bool = typer.Option(
        False, "--list", help="Print the sessions available for replay and exit"),
):
    """Study a past session — step through historical GEX ladders.

    Prefers `watch`'s own daily GEX archive (a full session at 5s frames) and
    falls back to the GEXfocus history API. Scrub with the slider or arrow
    keys; the history panel charts one strike across the whole session.

    Example:
        python -m src.runner.main replay --date 2026-10-22
        python -m src.runner.main replay --date 2026-10-23 --focus 710
    """
    from src.runner.tools import flags, launch

    launch("gex_replay_window",
           flags(symbol=symbol, date=date, span=span, font=font, focus=focus,
                 baseline=baseline, magnet_floor=magnet_floor, rows=rows,
                 **{"list": list_sessions}))


@app.command("dashboards")
def dashboards(
    symbol: str = typer.Option("QQQ", "--symbol", "-s", help="Ticker symbol"),
    tui: bool = typer.Option(False, "--tui", help="Terminal dashboards in this window instead of new windows"),
):
    """Launch all four windows (watch owns the GEX connection).

    Example:
        python -m src.runner.main dashboards --symbol QQQ
        python -m src.runner.main dashboards --symbol QQQ --tui
    """
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "dashboards.sh"
    if not script.exists():  # pragma: no cover
        typer.echo(f"not found: {script}", err=True)
        raise typer.Exit(1)

    # dashboards.sh takes the symbol POSITIONALLY (and an optional --tui),
    # not as --symbol; passing the flag made argparse-style failures.
    argv = ["bash", str(script), symbol]
    if tui:
        argv.append("--tui")
    raise typer.Exit(subprocess.call(argv))


if __name__ == "__main__":
    app()
