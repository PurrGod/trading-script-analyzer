"""CLI for the private, editable broker-synced journal.

Commands:
    journal          # sync read-only Webull history, then review
    journal --offline
    journal edit ID --notes ...
    journal add      # log a completed trade (interactive or flags)
    journal skip     # log a signal you did NOT take
    journal stats    # win rate, expectancy, profit factor, breakdowns
    journal list     # show the most recent trades
    journal export   # copy the journal somewhere (e.g. to upload to Sheets)
"""

from __future__ import annotations

import sys
from typing import Optional

import typer

from src.journal.store import (
    Trade,
    append_trade,
    compute_stats,
    journal_path,
    load_trades,
    session_for,
)

journal_app = typer.Typer(help="Webull sync + editable trade journal (query-only broker access).")


def _options():
    import click

    ctx = click.get_current_context(silent=True)
    return (ctx.obj or {}) if ctx else {}


def _database():
    from src.journal.workflow import open_journal

    return open_journal(_options().get("journal_db"))


@journal_app.callback(invoke_without_command=True)
def journal(
    ctx: typer.Context,
    offline: bool = typer.Option(False, "--offline", help="Review cached journal; no Webull requests"),
    db: Optional[str] = typer.Option(None, "--db", help="SQLite journal path (or JOURNAL_DB)"),
    account: Optional[str] = typer.Option(None, "--account", help="Account type, last four or ID"),
    days: int = typer.Option(7, "--days", min=1, max=90, help="Calendar days of history to sync"),
):
    """With no subcommand: sync new broker data, then review/add notes."""
    ctx.obj = {"journal_db": db, "account": account, "days": days, "offline": offline}
    if ctx.invoked_subcommand is not None:
        return
    from src.journal.webull_history import HistoryError
    from src.journal.workflow import display_entries, review, sync_journal

    with _database() as journal_db:
        if not offline:
            try:
                sync_journal(journal_db, account=account, days=days, interactive=sys.stdin.isatty())
            except HistoryError as exc:
                typer.echo(f"Sync unavailable: {exc}. Showing cached journal; "
                           "no broker edits made.")
        if sys.stdin.isatty():
            review(journal_db)
        else:
            display_entries(journal_db)


def _opt(value, label: str, default):
    """Return value if given; otherwise prompt only in an interactive terminal.

    This keeps `journal add --flag ...` scriptable (no hanging prompts) while
    still offering a fully guided flow when you just run `journal add`.
    """
    if value is not None:
        return value
    if sys.stdin.isatty():
        return typer.prompt(label, default=default)
    return default

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_C = {
    "reset": "\033[0m", "bold": "\033[1m", "dim": "\033[2m",
    "green": "\033[92m", "red": "\033[91m", "yellow": "\033[93m",
    "cyan": "\033[96m",
}


def _session_for(entry_time: str) -> str:
    """Infer the trading session (ET) from an HH:MM string."""
    return session_for(entry_time)


def _pct_bar(value: float, scale: float = 100.0, width: int = 20) -> str:
    filled = max(0, min(width, int(value / scale * width)))
    return "█" * filled + "░" * (width - filled)


def _print_breakdown(title: str, data: dict) -> None:
    if not data:
        return
    typer.echo(f"\n  {_C['bold']}{title}{_C['reset']}")
    for key, s in data.items():
        color = _C["green"] if s["total_pnl"] >= 0 else _C["red"]
        typer.echo(
            f"    {key:<16} n={s['count']:<3} WR={s['win_rate_pct']:>5.1f}%  "
            f"avg=${s['avg_pnl']:>7.2f}  total={color}${s['total_pnl']:>8.2f}{_C['reset']}"
        )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@journal_app.command("add")
def add(
    direction: str = typer.Option(..., prompt="Direction (CALL/PUT)", help="CALL or PUT"),
    entry_price: float = typer.Option(..., prompt="Entry premium (per share, e.g. 3.25)"),
    exit_price: float = typer.Option(..., prompt="Exit premium (per share)"),
    entry_time: str = typer.Option(..., prompt="Entry time (HH:MM ET)"),
    symbol: str = typer.Option("SPY", prompt="Symbol", help="SPY / QQQ"),
    quantity: int = typer.Option(2, prompt="Quantity (contracts)"),
    signal_type: Optional[str] = typer.Option(None, help="e.g. CALL_BREAKOUT, PUT_FADE, MANUAL"),
    verdict: Optional[str] = typer.Option(None, help="Feed verdict: TAKE/CAUTION/SKIP"),
    exit_time: Optional[str] = typer.Option(None, help="Exit time HH:MM (blank=now)"),
    strike: Optional[float] = typer.Option(None, help="Option strike"),
    expiry: Optional[str] = typer.Option(None, help="Expiry YYYY-MM-DD"),
    exit_reason: Optional[str] = typer.Option(None, help="TRAIL/STOP/TARGET/TIMEOUT/MANUAL"),
    followed_plan: Optional[str] = typer.Option(None, help="Followed the mechanical plan? Y/N"),
    notes: Optional[str] = typer.Option(None, help="Free text"),
    file: Optional[str] = typer.Option(None, "--file", help="Journal CSV path"),
):
    """Log a completed trade. Run with no flags for an interactive prompt."""
    trade = Trade(
        symbol=symbol.upper(),
        direction=direction.upper(),
        signal_type=str(_opt(signal_type, "Signal type", "MANUAL")).upper(),
        verdict=str(_opt(verdict, "Feed verdict (TAKE/CAUTION/SKIP)", "")).upper(),
        expiry=expiry or "",
        strike=strike or 0.0,
        quantity=quantity,
        entry_time=entry_time,
        entry_price=entry_price,
        exit_time=_opt(exit_time, "Exit time (HH:MM)", "") or "",
        exit_price=exit_price,
        exit_reason=str(_opt(exit_reason, "Exit reason (TRAIL/STOP/TARGET/TIMEOUT/MANUAL)", "MANUAL")).upper(),
        session=_session_for(entry_time),
        followed_plan=str(_opt(followed_plan, "Followed the plan? (Y/N)", "Y")).upper() or "Y",
        skipped="N",
        notes=_opt(notes, "Notes", "") or "",
    )
    if file:
        saved = append_trade(trade, file)
    else:
        with _database() as db:
            saved = db.append_manual(trade)
    color = _C["green"] if saved.pnl_dollars >= 0 else _C["red"]
    typer.echo(
        f"\n  Logged #{saved.id}: {saved.symbol} {saved.direction} "
        f"{saved.quantity}x {saved.entry_price:.2f}→{saved.exit_price:.2f}  "
        f"{color}{saved.pnl_dollars:+.2f} ({saved.pnl_pct:+.1f}%){_C['reset']}"
    )


@journal_app.command("skip")
def skip(
    direction: str = typer.Option(..., prompt="Direction (CALL/PUT)"),
    signal_type: str = typer.Option(..., prompt="Signal type"),
    entry_time: str = typer.Option(..., prompt="Signal time (HH:MM ET)"),
    symbol: str = typer.Option("SPY", prompt="Symbol"),
    verdict: Optional[str] = typer.Option(None, help="Feed verdict (default SKIP)"),
    entry_price: Optional[float] = typer.Option(None, help="Underlying price"),
    exit_price: Optional[float] = typer.Option(None, help="Underlying price ~30 min later"),
    notes: Optional[str] = typer.Option(None, help="Why did you skip?"),
    file: Optional[str] = typer.Option(None, "--file", help="Journal CSV path"),
):
    """Log a signal you chose NOT to take (to compare skipped vs taken later)."""
    trade = Trade(
        symbol=symbol.upper(),
        direction=direction.upper(),
        signal_type=signal_type.upper(),
        verdict=str(_opt(verdict, "Feed verdict", "SKIP")).upper(),
        entry_time=entry_time,
        entry_price=entry_price or 0.0,
        exit_price=exit_price or 0.0,
        exit_reason="SKIPPED",
        session=_session_for(entry_time),
        followed_plan="Y",
        skipped="Y",
        notes=_opt(notes, "Why did you skip?", "") or "",
    )
    if file:
        saved = append_trade(trade, file)
    else:
        with _database() as db:
            saved = db.append_manual(trade)
    typer.echo(f"\n  Logged skipped #{saved.id}: {saved.symbol} {saved.direction} {saved.signal_type} @ {entry_time}")


@journal_app.command("stats")
def stats(
    file: Optional[str] = typer.Option(None, "--file", help="Journal CSV path"),
):
    """Show the metrics that tell you whether you have a real edge."""
    if file:
        trades = load_trades(file)
        location = journal_path(file)
    else:
        with _database() as db:
            trades = db.trades()
            location = db.path
            entries = db.entries()
            incomplete = sum(e.get("state") != "complete" or bool(e.get("excluded"))
                             for e in entries)
            if incomplete:
                typer.echo(f"Excluded {incomplete} incomplete/unsupported/"
                           "manually excluded entries from stats.")
            if (any(e["source_key"].startswith("webull:") for e in entries)
                    and any(e["source_key"].startswith(("manual:", "legacy:")) for e in entries)):
                typer.echo("Manual + broker entries coexist. Review/merge any duplicates "
                           "before interpreting combined stats.")
    if not trades:
        typer.echo(f"No completed trades logged yet. Journal: {location}")
        return

    s = compute_stats(trades)
    taken = s["taken"]

    typer.echo(f"\n{'=' * 58}")
    typer.echo(f"  {_C['bold']}TRADE JOURNAL — {location}{_C['reset']}")
    typer.echo(f"{'=' * 58}")
    typer.echo(f"  Logged: {s['total_logged']}   Taken: {taken['count']}   "
               f"Skipped: {s['skipped']['count'] if s['skipped'] else 0}")
    typer.echo(f"  Wins: {taken['wins']}   Losses: {taken['losses']}   "
               f"Win rate: {_C['bold']}{taken['win_rate_pct']:.1f}%{_C['reset']}")
    typer.echo("")
    total_color = _C["green"] if s["total_pnl"] >= 0 else _C["red"]
    typer.echo(f"  Gross P&L:    {total_color}{_C['bold']}${s['total_pnl']:+,.2f}{_C['reset']} (before fees)")
    typer.echo(f"  Expectancy:   ${s['expectancy']:+.2f} per trade")
    typer.echo(f"  Avg win:      ${s['avg_win']:+.2f}    Avg loss: ${s['avg_loss']:+.2f}")
    typer.echo(f"  Profit factor:{s['profit_factor']:.2f}   "
               f"(>1.0 = profitable, >1.5 = strong)")
    typer.echo(f"  Best / worst: ${s['best_trade']:+.2f} / ${s['worst_trade']:+.2f}")

    # Progress toward statistical significance
    if taken["count"] < 100:
        bar = _pct_bar(taken["count"], 100)
        typer.echo(f"\n  {_C['yellow']}Sample size: [{bar}] {taken['count']}/100 "
                   f"— too few trades to trust the edge yet.{_C['reset']}")
    elif taken["count"] < 500:
        bar = _pct_bar(taken["count"], 500)
        typer.echo(f"\n  {_C['yellow']}Sample size: [{bar}] {taken['count']}/500 "
                   f"— edge emerging.{_C['reset']}")
    else:
        typer.echo(f"\n  {_C['green']}Sample size: {taken['count']} trades — statistically meaningful.{_C['reset']}")

    _print_breakdown("By signal type", s["by_signal_type"])
    _print_breakdown("By direction", s["by_direction"])
    _print_breakdown("By hour (ET)", s["by_hour"])
    _print_breakdown("By feed verdict", s["by_verdict"])
    _print_breakdown("By exit reason", s["by_exit_reason"])
    _print_breakdown("Followed plan vs not", s["by_followed_plan"])

    if s["skipped"]:
        sk = s["skipped"]
        typer.echo(f"\n  {_C['bold']}Skipped signals:{_C['reset']} n={sk['count']}  "
                   f"avg underlying move={sk['avg_pnl']:+.2f} pts  total={sk['total_pnl']:+.2f} pts")
        if sk["avg_pnl"] > 0:
            typer.echo(f"  {_C['yellow']}⚠ Your skips would have moved in your favor — you may be filtering out winners.{_C['reset']}")
        else:
            typer.echo(f"  {_C['green']}✓ Your skips would have moved against you — your intuition is adding value.{_C['reset']}")

    typer.echo(f"{'=' * 58}\n")


@journal_app.command("list")
def list_trades(
    limit: int = typer.Option(20, help="How many recent trades to show"),
    file: Optional[str] = typer.Option(None, "--file", help="Journal CSV path"),
    all_entries: bool = typer.Option(False, "--all", help="Include archived rows/edits"),
):
    """Show the most recent logged trades."""
    if not file:
        from src.journal.workflow import display_entries

        with _database() as db:
            display_entries(db, limit=limit, include_inactive=all_entries)
        return
    trades = load_trades(file)
    if not trades:
        typer.echo("No trades logged yet.")
        return
    typer.echo(f"\n  {'ID':<4} {'DATE':<11} {'TIME':<6} {'SYM':<4} {'DIR':<5} "
               f"{'QTY':<4} {'ENTRY':>7} {'EXIT':>7} {'P&L':>9}  {'REASON':<8}")
    typer.echo("  " + "-" * 76)
    for t in trades[-limit:]:
        color = _C["green"] if t.pnl_dollars >= 0 else _C["red"]
        tag = "(skip)" if t.skipped == "Y" else ""
        typer.echo(
            f"  {t.id:<4} {t.date:<11} {t.entry_time:<6} {t.symbol:<4} "
            f"{t.direction:<5} {t.quantity:<4} {t.entry_price:>7.2f} "
            f"{t.exit_price:>7.2f} {color}{t.pnl_dollars:>+9.2f}{_C['reset']}  "
            f"{t.exit_reason:<8} {tag}"
        )
    typer.echo("")


@journal_app.command("groups")
def list_trade_groups():
    """List explicitly grouped trades and their combined gross P&L."""
    with _database() as db:
        groups = db.groups()
    if not groups:
        typer.echo("No trade groups yet. In review, enter multiple same-day IDs "
                   "separated by commas.")
        return
    typer.echo("\n  GROUP  DATE        TITLE                         TRADE IDs              COMPLETE  "
               "COMBINED GROSS P&L")
    typer.echo("  " + "─" * 112)
    for group in groups:
        pnl = f"${group['gross_pnl']:+.2f}" if group["complete_count"] else "—"
        member_ids = ",".join(str(identity) for identity in group["member_ids"])
        typer.echo(f"  G{group['id']:<5} {group['date']:<11} {group['title'][:29]:<30} "
                   f"{member_ids:<22} {group['complete_count']:>3}       "
                   f"{pnl:>12}")
    typer.echo("\nCombined P&L is gross, before fees; only active, complete, "
               "non-excluded trades count.")


@journal_app.command("export")
def export(
    dest: str = typer.Argument(..., help="Destination path, e.g. ~/trades.csv"),
    file: Optional[str] = typer.Option(None, "--file", help="Journal CSV path"),
):
    """Export completed SQLite entries; --file retains explicit legacy CSV behavior."""
    if not file:
        with _database() as db:
            db.export_csv(dest)
        typer.echo(f"Exported completed trades → {dest}")
        return
    import shutil

    src = journal_path(file)
    if not src.exists():
        typer.echo(f"No journal at {src}")
        return
    shutil.copy(src, dest)
    typer.echo(f"Copied {src} → {dest}")


@journal_app.command("sync")
def sync(
    account: Optional[str] = typer.Option(None, "--account"),
    days: Optional[int] = typer.Option(None, "--days", min=1, max=90),
):
    """Fetch all history pages read-only; never overwrite annotations/overrides."""
    from src.journal.webull_history import HistoryError
    from src.journal.workflow import sync_journal

    if _options().get("offline"):
        typer.echo("Offline mode: no Webull requests made.")
        return
    try:
        with _database() as db:
            sync_journal(db, account=account or _options().get("account"),
                         days=days or _options().get("days", 7), interactive=sys.stdin.isatty())
    except HistoryError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from None


@journal_app.command("accounts")
def accounts():
    """Show masked account choices. No order/account mutations."""
    from src.journal.webull_history import HistoryError
    from src.journal.workflow import account_label, broker_client

    if _options().get("offline"):
        typer.echo("Offline mode: no Webull requests made.")
        return
    try:
        for index, account in enumerate(broker_client().accounts(), 1):
            typer.echo(f"{index}. {account_label(account)}")
    except HistoryError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from None


@journal_app.command("show")
def show(identity: int = typer.Argument(...), broker: bool = typer.Option(False, "--broker")):
    """Show saved notes/overrides, or the underlying broker projection."""
    from src.journal.workflow import show_entry

    with _database() as db:
        if broker:
            import json

            typer.echo(json.dumps(db.get(identity)["broker"], indent=2))
        else:
            show_entry(db, identity)


@journal_app.command("review")
def review_entries():
    """Review/edit cached entries without an implicit network request."""
    from src.journal.workflow import display_entries, review

    with _database() as db:
        if sys.stdin.isatty():
            review(db)
        else:
            display_entries(db)


@journal_app.command("edit")
def edit_entry(
    identity: int = typer.Argument(...),
    notes: Optional[str] = typer.Option(None, "--notes"),
    thesis: Optional[str] = typer.Option(None, "--thesis"),
    exit_reason: Optional[str] = typer.Option(None, "--exit-reason"),
    followed_plan: Optional[str] = typer.Option(None, "--followed-plan"),
    entry_price: Optional[float] = typer.Option(None, "--entry-price"),
    exit_price: Optional[float] = typer.Option(None, "--exit-price"),
    entry_time: Optional[str] = typer.Option(None, "--entry-time"),
    exit_time: Optional[str] = typer.Option(None, "--exit-time"),
    sets: Optional[list[str]] = typer.Option(None, "--set", help="FIELD=VALUE; repeatable"),
    reviewed: bool = typer.Option(True, "--reviewed/--unreviewed"),
):
    """Save an editable overlay. Broker values are retained separately."""
    changes = {k: v for k, v in locals().items()
               if k not in {"identity", "sets", "reviewed"} and v is not None}
    for assignment in sets or []:
        if "=" not in assignment:
            raise typer.BadParameter("--set requires FIELD=VALUE")
        key, value = assignment.split("=", 1)
        try:
            if key in {"quantity", "strike", "entry_price", "exit_price"}:
                value = float(value)
            elif key == "excluded":
                if value.lower() not in {"true", "false"}:
                    raise ValueError("boolean")
                value = value.lower() == "true"
        except ValueError:
            raise typer.BadParameter(f"Invalid value for {key}") from None
        changes[key] = value
    with _database() as db:
        try:
            db.edit(identity, changes, reviewed=reviewed)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
    typer.echo(f"Saved #{identity}; future syncs preserve edits.")


@journal_app.command("merge")
def merge_entries(
    imported_id: int = typer.Argument(...), manual_id: int = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", help="Confirm manual duplicate association"),
):
    """Explicitly copy manual annotations to a broker entry and archive the duplicate."""
    if not yes:
        if not sys.stdin.isatty():
            raise typer.BadParameter("Review both entries first, then confirm with --yes")
        typer.confirm("Keep broker facts, copy manual notes and archive manual duplicate?",
                      abort=True)
    with _database() as db:
        db.merge_manual(imported_id, manual_id)
    typer.echo("Manual notes preserved; duplicate archived, not deleted.")
