"""Cache a Webull OPRA 0DTE chain for the replay viewer (no Databento needed).

Writes ``data/opra-<sym>/<date>/`` in the exact layout ``src/data/opra.py``
(and therefore the replay window's OPTIONS CHAIN) already reads.

    wbchain QQQ                  # today's 0DTE chain
    wbchain SPX --window 30      # keep strikes within +/-30 pts of the middle
    wbchain QQQ --days 5         # the last 5 calendar days (each date's 0DTE)
    wbchain QQQ --list           # what is already cached

Unlike Databento this works for the *current* session — no live-licence wall,
no next-day download wait.
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import typer  # noqa: E402

app = typer.Typer(add_completion=False)
ET = ZoneInfo("America/New_York")


@app.command()
def main(symbol: str = typer.Argument("QQQ", help="Underlying (QQQ, SPX, ...)"),
         date: str = typer.Option(None, "--date", "-d", help="YYYY-MM-DD (default: today ET)"),
         days: int = typer.Option(1, "--days", help="capture this many calendar days back"),
         window: float = typer.Option(None, "--window", help="keep strikes within +/- N points"),
         force: bool = typer.Option(False, "--force", help="overwrite an existing session"),
         repair: bool = typer.Option(False, "--repair",
                                     help="probe missing near-money strikes into a cache"),
         no_oi: bool = typer.Option(False, "--no-oi", help="skip the OI snapshot"),
         list_: bool = typer.Option(False, "--list", help="show already-cached sessions")):
    from src.data.wb_chain import collect, sessions
    from src.data.wb_chain import repair as repair_session

    if list_:
        for d in sessions(symbol):
            typer.echo(d)
        return

    if date:
        dates = [date]
    else:
        today = datetime.now(ET).date()
        dates = [(today - timedelta(days=i)).isoformat() for i in range(max(1, days))]

    for dt in dates:
        if repair:
            r = repair_session(symbol, dt)
            if r.get("error"):
                typer.echo(f"  {dt}: {r['error']}", err=True)
            else:
                typer.echo(f"  {dt}: +{r['added']} contracts "
                           f"({r['probed']} probed near spot {r.get('spot')})")
            continue
        r = collect(symbol, dt, force=force, window=window, with_oi=not no_oi)
        if r.get("error"):
            typer.echo(f"  {dt}: {r['error']}", err=True)
        elif r.get("skipped"):
            typer.echo(f"  {dt}: already cached (use --force to overwrite)")
        else:
            typer.echo(f"  {dt}: {r['contracts']} contracts -> {r['written']}")


if __name__ == "__main__":
    app()
