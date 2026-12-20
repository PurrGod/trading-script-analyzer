"""Sync/review workflow, independent of the legacy CSV command implementation."""

import sys
from datetime import UTC, datetime, time, timedelta

import typer

from src.journal.database import JournalDB
from src.journal.matching import ET
from src.journal.store import journal_path
from src.journal.webull_history import HistoryError, WebullHistory


def open_journal(path=None):
    db = JournalDB(path)
    try:
        imported = db.migrate_csv(journal_path())
        if imported:
            typer.echo(f"Preserved {imported} existing CSV entries; "
                       "original and private backup retained.")
    except Exception:
        db.close()
        raise ValueError("Existing CSV could not be migrated safely; "
                         "original was not modified") from None
    return db


def broker_client():
    import hashlib
    from pathlib import Path

    from src.config import settings

    key_id = hashlib.sha256(settings.webull_api_key.encode()).hexdigest()[:16]
    return WebullHistory(settings.webull_api_key, settings.webull_api_secret_key,
                         rate_file=Path("data")/f"webull_journal_rate_{key_id}.json",
                         notify=typer.echo)


def account_label(account):
    number = str(account.get("account_number") or account["account_id"])
    return f"{account.get('account_type', 'UNKNOWN')} · ending {number[-4:]}"


def _entry_order_key(entry):
    timestamp = entry.get("entry_at")
    if timestamp:
        try:
            moment = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=ET)
            return moment.astimezone(UTC), int(entry["id"])
        except (ValueError, TypeError):
            pass
    for time_format in ("%H:%M:%S", "%H:%M"):
        try:
            moment = datetime.strptime(
                f"{entry.get('date', '')} {entry.get('entry_time', '00:00:00')}",
                f"%Y-%m-%d {time_format}")
            return moment.replace(tzinfo=ET).astimezone(UTC), int(entry["id"])
        except ValueError:
            continue
    timestamp = entry.get("timestamp")
    if timestamp:
        try:
            moment = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            return moment.astimezone(UTC), int(entry["id"])
        except (ValueError, TypeError):
            pass
    return datetime.min.replace(tzinfo=UTC), int(entry["id"])


def choose_account(accounts, requested=None, saved=None, *, interactive=False):
    if not accounts:
        raise HistoryError("Webull returned no accessible accounts")
    selection = requested or saved
    if selection:
        matches = [a for i, a in enumerate(accounts, 1)
                   if str(selection).upper() in {str(a["account_id"]).upper(),
                                                str(a.get("account_type", "")).upper(),
                                                str(a.get("account_number", ""))[-4:], str(i)}]
        if len(matches) == 1:
            return matches[0]
        raise HistoryError("Account selection is unavailable/ambiguous; run journal accounts")
    if len(accounts) == 1:
        return accounts[0]
    if interactive:
        for i, account in enumerate(accounts, 1):
            typer.echo(f"  {i}. {account_label(account)}")
        index = typer.prompt("Select account (remembered locally)", type=int)
        if 1 <= index <= len(accounts):
            return accounts[index-1]
    raise HistoryError("Multiple Webull accounts: use journal --account MARGIN "
                       "(or CASH), or run interactively")


def sync_journal(db, *, account=None, days=7, interactive=False, client=None):
    if not 1 <= days <= 90:
        raise ValueError("Sync days must be between 1 and 90")
    client = client or broker_client()
    accounts = client.accounts()
    selected = choose_account(accounts, account, db.get_meta("webull_account"),
                              interactive=interactive)
    now = datetime.now(UTC)
    first = now.astimezone(ET).date()-timedelta(days=days-1)
    start = datetime.combine(first, time.min, ET)
    records = client.history(selected["account_id"], start, now)
    report = db.sync(selected["account_id"], records)
    db.set_meta("webull_account", selected["account_id"])
    db.set_meta("account_label:"+selected["account_id"], account_label(selected))
    db.set_meta("last_sync", now.isoformat())
    typer.echo(f"Webull {account_label(selected)} · {first} through {now.astimezone(ET).date()}")
    typer.echo(f"{report['new_orders']} new orders · {report['changed_orders']} changed orders · "
               f"{report['new_trades']} new journal entries · "
               f"{report['changed_trades']} updated projections")
    typer.echo("Prices = order averages; times = last/completion fills ET. Gross P&L, before fees.")
    return report


def display_entries(db, *, limit=30, offset=0, pending_only=False, include_inactive=False):
    rows = db.entries(include_inactive=include_inactive)
    if pending_only:
        rows = [e for e in rows if e["needs_review"]]
    rows.sort(key=_entry_order_key, reverse=True)
    limit = max(1, limit)
    max_offset = max(0, ((len(rows) - 1) // limit) * limit)
    offset = min(max(0, offset // limit * limit), max_offset)
    start, end = offset, min(offset + limit, len(rows))
    page = rows[start:end]
    display_rows = []
    for entry in page:
        contract = (f"{entry.get('symbol', '?')} {entry.get('strike', '')} "
                    f"{entry.get('direction', '')} {entry.get('expiry', '')}")
        pnl = "—"
        if entry.get("state") == "complete":
            move = float(entry.get("exit_price", 0))-float(entry.get("entry_price", 0))
            pnl = (f"{move:+.2f} pts (skip)" if entry.get("skipped") == "Y" else
                   f"${move*int(entry.get('quantity', 0))*100:+.2f}")
        tag = "*" if entry["needs_review"] else " "
        state = entry.get("state", "?") if entry["active"] else "ARCHIVED"
        group = f"G{entry['group_id']}" if entry.get("group_id") else "—"
        display_rows.append((f"{entry['id']}{tag}", entry.get("date", ""), group, contract,
                             f"{entry.get('entry_time', '—')} → {entry.get('exit_time') or '—'}",
                             state, pnl))
    headers = ("ID", "Date", "Group", "Contract", "Entry → Exit (ET)", "Status", "Gross P&L")
    widths = [max(len(header), *(len(row[i]) for row in display_rows))
              if display_rows else len(header) for i, header in enumerate(headers)]
    typer.echo()
    typer.echo("  " + "  ".join(f"{header:<{width}}" for header, width in zip(headers, widths)))
    typer.echo("  " + "  ".join("─" * width for width in widths))
    for row in display_rows:
        typer.echo("  " + "  ".join(
            f"{value:>{width}}" if i in (0, 6) else f"{value:<{width}}"
            for i, (value, width) in enumerate(zip(row, widths))))
    if not rows:
        typer.echo("No entries in this view.")
    else:
        page_number = start // limit + 1
        page_count = (len(rows) + limit - 1) // limit
        typer.echo(f"Showing entries {start + 1}–{end} of {len(rows)} · "
                   f"page {page_number}/{page_count} · newest date/time first")
    typer.echo("\n* Needs review · unmarked entries have been reviewed · "
               "incomplete/unmatched/unsupported entries "
               "are excluded from stats")
    return rows


_DETAIL_SECTIONS = (
    ("Trade", ("id", "date", "symbol", "strike", "direction", "expiry", "quantity",
               "state", "remaining", "entry_price", "entry_time", "entry_at",
               "exit_price", "exit_time", "exit_at")),
    ("Review", ("thesis", "exit_reason", "followed_plan", "signal_type", "signal_id",
                "verdict", "notes", "flags", "skipped", "excluded", "provisional")),
    ("Account & execution", ("account_label", "order_ids", "exits")),
    ("Review status", ("reviewed", "needs_review", "active", "broker_changed")),
)

_GROUP_DETAIL_KEYS = ("group_id", "group_title", "group_date", "group_thesis",
                      "group_exit_reason", "group_followed_plan", "group_signal_type",
                      "group_notes")

_DETAIL_LABELS = {
    "id": "Trade ID", "date": "Date", "symbol": "Symbol", "strike": "Strike",
    "direction": "Direction", "expiry": "Expiry", "quantity": "Contracts",
    "state": "State", "remaining": "Remaining", "entry_price": "Entry price",
    "entry_time": "Entry time (ET)", "entry_at": "Entry timestamp", "exit_price": "Exit price",
    "exit_time": "Exit time (ET)", "exit_at": "Exit timestamp", "thesis": "Entry thesis",
    "exit_reason": "Exit thesis / reason", "followed_plan": "Followed plan",
    "signal_type": "Setup / trade type",
    "signal_id": "Signal ID", "verdict": "Verdict", "notes": "Notes", "flags": "Flags",
    "skipped": "Skipped", "excluded": "Excluded", "provisional": "Provisional",
    "account_label": "Account", "order_ids": "Order IDs", "exits": "Exit fills",
    "reviewed": "Reviewed", "needs_review": "Needs review", "active": "Active",
    "broker_changed": "Broker changed",
    "group_id": "Group ID", "group_title": "Group title", "group_date": "Group date",
    "group_thesis": "Shared entry thesis", "group_exit_reason": "Shared exit thesis",
    "group_followed_plan": "Shared followed plan", "group_signal_type": "Shared setup",
    "group_notes": "Shared notes",
}


def _detail_value(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def _print_detail_section(title, fields):
    if not fields:
        return
    typer.echo(f"\n{title}")
    typer.echo("─" * len(title))
    label_width = max(len(label) for label, _ in fields)
    for label, value in fields:
        if isinstance(value, list):
            if not value:
                typer.echo(f"  {label:<{label_width}}  —")
            else:
                typer.echo(f"  {label}:")
                for item in value:
                    if isinstance(item, dict):
                        parts = [f"{_DETAIL_LABELS.get(k, k.replace('_', ' ').title())}: "
                                 f"{_detail_value(v)}" for k, v in item.items()]
                        typer.echo("    • " + " · ".join(parts))
                    else:
                        typer.echo(f"    • {_detail_value(item)}")
        else:
            rendered = _detail_value(value)
            if "\n" in rendered:
                lines = rendered.splitlines()
                typer.echo(f"  {label:<{label_width}}  {lines[0]}")
                continuation = " " * (label_width + 4)
                for line in lines[1:]:
                    typer.echo(continuation + line)
            else:
                typer.echo(f"  {label:<{label_width}}  {rendered}")


def show_entry(db, identity):
    entry = db.get(identity)
    public = {k: v for k, v in entry.items() if k not in {"source_key", "broker", "overrides"}}
    title = (f"Trade #{entry['id']} · {entry.get('symbol', '?')} "
             f"{entry.get('strike', '')} {entry.get('direction', '')} · {entry.get('date', '')}")
    typer.echo(f"\n{title}")
    grouped = set()
    for section, keys in _DETAIL_SECTIONS:
        fields = [(_DETAIL_LABELS[key], public.get(key)) for key in keys]
        grouped.update(keys)
        _print_detail_section(section, fields)
    grouped.update(_GROUP_DETAIL_KEYS)
    if entry.get("group_id"):
        _print_detail_section("Shared group", [(_DETAIL_LABELS[key], entry.get(key))
                                                for key in _GROUP_DETAIL_KEYS])
        summary = db.group_summary(entry["group_id"])
        pnl = (f"${summary['gross_pnl']:+.2f}"
               if summary["complete_count"] else "—")
        member_ids = ", ".join(str(identity) for identity in summary["member_ids"])
        typer.echo(f"Group member IDs: {member_ids}")
        typer.echo(f"Combined gross P&L: {pnl} across {summary['complete_count']} complete "
                   f"trade(s) · {summary['member_count']} group member(s)")
    remaining = [(key.replace("_", " ").title(), value) for key, value in public.items()
                 if key not in grouped]
    _print_detail_section("Other", remaining)
    if entry["broker_changed"]:
        typer.echo("Broker projection changed. Your saved overrides/notes "
                   "have NOT been overwritten.")
    if entry["overrides"]:
        typer.echo("Saved edits: "+", ".join(sorted(entry["overrides"])))
    # Suggest only; never silently coalesce a manual row with an imported one.
    if entry["source_key"].startswith("webull:"):
        match_fields = ("symbol", "direction", "date", "entry_price", "exit_price")
        matches = [e["id"] for e in db.entries()
                    if e["source_key"].startswith(("legacy:", "manual:"))
                    and all(e.get(k) == entry.get(k) for k in match_fields)]
        if matches:
            typer.echo(f"Possible manual duplicates: {matches}; "
                       "confirm with journal merge, never auto-merged.")
    return entry


def _prompt_multiline(label, current="", context=()):
    """Edit a multiline journal field in-place, keeping its question and trade visible."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return typer.prompt(label, default=current)

    import curses

    def edit(screen):
        screen.keypad(True)
        lines = current.split("\n")
        row, column = len(lines) - 1, len(lines[-1])

        while True:
            height, width = screen.getmaxyx()
            screen.erase()
            visible_context = tuple(context[:max(1, height - 6)])
            for context_row, text in enumerate(visible_context):
                screen.addnstr(context_row, 0, text, max(0, width - 1))
            label_row = len(visible_context)
            screen.addnstr(label_row, 0, label, max(0, width - 1))
            screen.addnstr(label_row + 1, 0,
                           "Enter: new line   F2: save   Esc: keep current",
                           max(0, width - 1))

            input_start = label_row + 3
            view_height = max(1, height - input_start - 1)
            first_row = max(0, min(row - view_height + 1, len(lines) - view_height))
            first_row = max(first_row, 0)
            cursor_offset = max(0, column - max(1, width - 2))
            for visible_row, line_index in enumerate(
                    range(first_row, min(len(lines), first_row + view_height)), input_start):
                line = lines[line_index]
                offset = cursor_offset if line_index == row else 0
                screen.addnstr(visible_row, 0, line[offset:], max(0, width - 1))

            screen.addnstr(height - 1, 0, f"Line {row + 1}/{len(lines)}",
                           max(0, width - 1))
            cursor_y = min(height - 2, max(input_start, row - first_row + input_start))
            cursor_x = min(max(0, width - 1), max(0, column - cursor_offset))
            screen.move(cursor_y, cursor_x)
            screen.refresh()

            key = screen.get_wch()
            if key == curses.KEY_F2:
                return "\n".join(lines)
            if key == "\x1b":
                return None
            if key == "\x03":
                raise KeyboardInterrupt
            if key == curses.KEY_RESIZE:
                continue
            if key in ("\n", "\r", curses.KEY_ENTER):
                before, after = lines[row][:column], lines[row][column:]
                lines[row:row + 1] = [before, after]
                row, column = row + 1, 0
            elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                if column:
                    lines[row] = lines[row][:column - 1] + lines[row][column:]
                    column -= 1
                elif row:
                    column = len(lines[row - 1])
                    lines[row - 1] += lines[row]
                    del lines[row]
                    row -= 1
            elif key == curses.KEY_DC:
                if column < len(lines[row]):
                    lines[row] = lines[row][:column] + lines[row][column + 1:]
                elif row + 1 < len(lines):
                    lines[row] += lines[row + 1]
                    del lines[row + 1]
            elif key == curses.KEY_LEFT:
                if column:
                    column -= 1
                elif row:
                    row -= 1
                    column = len(lines[row])
            elif key == curses.KEY_RIGHT:
                if column < len(lines[row]):
                    column += 1
                elif row + 1 < len(lines):
                    row += 1
                    column = 0
            elif key == curses.KEY_UP and row:
                row -= 1
                column = min(column, len(lines[row]))
            elif key == curses.KEY_DOWN and row + 1 < len(lines):
                row += 1
                column = min(column, len(lines[row]))
            elif key == curses.KEY_HOME:
                column = 0
            elif key == curses.KEY_END:
                column = len(lines[row])
            elif key == "\t":
                lines[row] = lines[row][:column] + "    " + lines[row][column:]
                column += 4
            elif isinstance(key, str) and key.isprintable():
                lines[row] = lines[row][:column] + key + lines[row][column:]
                column += len(key)

    return curses.wrapper(edit)


def _trade_review_context(entry):
    contract = (f"{entry.get('symbol', '?')} {entry.get('strike', '')} "
                f"{entry.get('direction', '')} {entry.get('expiry', '')}")
    if entry.get("state") == "complete":
        move = float(entry.get("exit_price", 0)) - float(entry.get("entry_price", 0))
        pnl = (f"{move:+.2f} pts (skip)" if entry.get("skipped") == "Y" else
               f"${move * int(entry.get('quantity', 0)) * 100:+.2f}")
    else:
        pnl = "—"
    context = [
        f"Trade #{entry['id']} · {contract} · {entry.get('date', '')}",
        f"Entry: {entry.get('entry_price', '—')} @ {entry.get('entry_time') or '—'} ET  |  "
        f"Exit: {entry.get('exit_price') or '—'} @ {entry.get('exit_time') or '—'} ET",
        f"Quantity: {entry.get('quantity', '—')}  |  State: {entry.get('state', '—')}  |  "
        f"Gross P&L: {pnl}",
        f"Account: {entry.get('account_label', '—')}  |  "
        f"Exit reason: {entry.get('exit_reason') or '—'}  |  "
        f"Followed plan: {entry.get('followed_plan') or '—'}",
    ]
    if entry.get("group_id"):
        context.append(f"Shared group G{entry['group_id']}: {entry.get('group_title') or ''}")
    return tuple(context)


def _group_review_context(prepared):
    members = prepared["members"]
    pnl_members = [entry for entry in members if entry.get("state") == "complete"
                   and not entry.get("excluded") and entry.get("skipped") != "Y"]
    gross_pnl = sum((float(entry.get("exit_price", 0)) -
                     float(entry.get("entry_price", 0))) * int(entry.get("quantity", 0)) * 100
                    for entry in pnl_members)
    contracts = ", ".join(
        f"#{entry['id']} {entry.get('symbol', '?')} {entry.get('strike', '')} "
        f"{entry.get('direction', '')}" for entry in members[:3])
    if len(members) > 3:
        contracts += f", +{len(members)-3} more"
    return (
        f"Trade group · {prepared['date']} · {len(members)} selected trade(s)",
        f"Members: {contracts}",
        f"Combined gross P&L: ${gross_pnl:+.2f} across {len(pnl_members)} complete trade(s)",
    )


def _parse_trade_ids(selection):
    identities = []
    for part in selection.split(","):
        part = part.strip()
        if not part:
            raise ValueError("Enter IDs or ranges such as 60-65, separated by commas")
        if "-" in part:
            bounds = [bound.strip() for bound in part.split("-")]
            if len(bounds) != 2 or not all(bound.isdecimal() for bound in bounds):
                raise ValueError(f"Invalid trade ID range: {part}")
            first, last = map(int, bounds)
            if last < first:
                raise ValueError(f"Trade ID ranges must ascend: {part}")
            if last - first + 1 > 200:
                raise ValueError("Select no more than 200 trade IDs at a time")
            identities.extend(range(first, last + 1))
        elif part.isdecimal():
            identities.append(int(part))
        else:
            raise ValueError(f"Invalid trade ID or range: {part}")
    if len(identities) > 200:
        raise ValueError("Select no more than 200 trade IDs at a time")
    if len(set(identities)) != len(identities):
        raise ValueError("Trade ID selection contains duplicates")
    return identities


def _review_group(db, identities):
    prepared = db.prepare_group(identities)
    existing = prepared["group"] or {}
    default_title = existing.get("title") or f"{prepared['date']} group"
    title = typer.prompt("Group title", default=default_title)
    context = _group_review_context(prepared)
    annotations = {}
    for key in ("thesis", "exit_reason", "followed_plan", "signal_type", "notes"):
        current = existing.get(key, "")
        if key in {"thesis", "exit_reason", "notes"}:
            annotations[key] = _prompt_multiline(_DETAIL_LABELS[key], current, context)
            if annotations[key] is None:
                annotations[key] = current
            continue
        label = ("Followed plan for this group (Y/N/blank)" if key == "followed_plan" else
                 "Setup/trade type for this group (optional; MANUAL if discretionary)")
        annotations[key] = typer.prompt(label, default=current)
    annotations["followed_plan"] = annotations["followed_plan"].upper()
    group_id = db.save_group(identities, title, annotations)
    summary = db.group_summary(group_id)
    pnl = f"${summary['gross_pnl']:+.2f}" if summary["complete_count"] else "—"
    typer.echo(f"Saved group G{group_id}: {summary['title']} · {summary['member_count']} trades · "
               f"combined gross P&L {pnl} across {summary['complete_count']} complete trades")


def review(db):
    if not db.entries():
        typer.echo("No entries to review yet. Run journal again to sync "
                   "when Webull is available.")
        return
    page_size, offset = 30, 0
    rows = display_entries(db, limit=page_size, offset=offset)
    while True:
        choice = typer.prompt(
            "Trade ID(s) or range (e.g. 60-65); older/o, newer/n, or q to finish",
            default="q")
        choice = choice.strip()
        if choice.lower() == "q":
            return
        if choice.lower() in {"older", "o"}:
            if offset + page_size >= len(rows):
                typer.echo("Already at the oldest journal entries.")
            else:
                offset += page_size
                display_entries(db, limit=page_size, offset=offset)
            continue
        if choice.lower() in {"newer", "n"}:
            if offset == 0:
                typer.echo("Already at the newest journal entries.")
            else:
                offset = max(0, offset - page_size)
                display_entries(db, limit=page_size, offset=offset)
            continue
        try:
            identities = _parse_trade_ids(choice)
            if len(identities) > 1:
                _review_group(db, identities)
                continue
            identity = identities[0]
            entry = show_entry(db, identity)
            changes = {}
            for key in ("thesis", "exit_reason", "followed_plan", "signal_type", "notes"):
                if key in {"thesis", "exit_reason", "notes"}:
                    current = entry.get(key) or ""
                    edited = _prompt_multiline(_DETAIL_LABELS[key], current,
                                               _trade_review_context(entry))
                    changes[key] = current if edited is None else edited
                    continue
                label = {
                    "followed_plan": "Followed plan (Y/N/blank)",
                    "signal_type": "Setup/trade type (optional; MANUAL if discretionary)",
                }[key]
                changes[key] = typer.prompt(label, default=entry.get(key) or "")
            changes["followed_plan"] = changes["followed_plan"].upper()
            db.edit(identity, changes)
            typer.echo(f"Saved #{identity}; sync will preserve these edits.")
        except (ValueError, KeyError) as exc:
            typer.echo(f"Not saved: {exc}")
