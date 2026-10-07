"""CLI entry point for the ScalpMasterV3 pipeline.

Usage:
    python -m src.runner.main run          # Start live trading pipeline
    python -m src.runner.main backtest     # Run historical backtest
    python -m src.runner.main serve        # Start FastAPI server
"""

import asyncio
import os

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
        typer.echo(f"\n  —— MFE/MAE (ATR multiples) ——")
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
    from src.data.options import YFinanceChainProvider
    from src.engine.gamma import compute_gex
    import yfinance as yf

    provider = YFinanceChainProvider()
    chain = provider.get_chain(symbol, expiration)
    if chain.empty:
        typer.echo("No option chain data available.")
        return

    # Get actual spot price
    import yfinance as yf2
    spot = float(yf2.Ticker(symbol).history(period="1d")["Close"].iloc[-1])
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
        typer.echo(f"\n  Top 3 GEX strikes:")
        for _, r in top.iterrows():
            typer.echo(f"    ${r['strike']:,.0f}  {r['net_gex']:+.4f} bn$")
        typer.echo(f"  Bottom 3 GEX strikes:")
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
    poll: int = typer.Option(15, help="Seconds between refreshes"),
    replay: bool = typer.Option(False, help="Print the whole day at once instead of live"),
):
    """Live signal feed — shows signals firing with detail and reasoning.

    Example:
        python -m src.runner.main watch              # live
        python -m src.runner.main watch --replay     # whole day at once
    """
    import asyncio
    from src.runner.watch import watch as _watch

    try:
        asyncio.run(_watch(symbol=symbol, poll=poll, replay=replay))
    except KeyboardInterrupt:
        typer.echo("\nStopped.")


@app.command()
def brief(
    symbol: str = typer.Option("SPY", help="Ticker symbol"),
    ai: bool = typer.Option(True, "--ai/--no-ai", help="Use Gemini for the economy summary (needs GEMINI_API_KEY)"),
):
    """Pre-market brief — market context, economic calendar, headlines, and an
    AI summary of the economy.

    Sets the day's character (risk-on/off, trend bias, event risk).
    Context only — entries still come from price signals.

    Example:
        python -m src.runner.main brief
    """
    from src.runner.brief import print_brief

    print_brief(symbol=symbol, ai=ai)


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


if __name__ == "__main__":
    app()