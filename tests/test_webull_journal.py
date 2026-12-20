"""Idempotent private broker imports; notes and user overrides are never sync targets."""

import csv
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from src.journal.cli import journal_app
from src.journal.database import JournalDB
from src.journal.matching import project
from src.journal.store import Trade, append_trade
from src.journal.webull_history import HistoryError, WebullHistory


def order(identity, side, qty=1, price="2.17", at="2026-11-10T18:08:45Z", **extra):
    o = {"order_id": identity, "client_order_id": "client-"+identity,
         "symbol": "QQQ", "side": side, "status": "FILLED", "instrument_type": "OPTION",
         "option_strategy": "SINGLE", "filled_quantity": str(qty), "filled_price": price,
         "filled_time_at": at, "place_time_at": "2026-11-10T18:00:00Z",
         "order_type": "LIMIT",
         "position_intent": "BUY_TO_OPEN" if side == "BUY" else "SELL_TO_CLOSE",
         "legs": [{"id": "order-leg-"+identity, "option_expire_date": "2026-11-10",
                   "option_type": "PUT", "strike_price": "670.00",
                   "option_contract_multiplier": "100", "option_contract_deliverable": "100 shares",
                   "option_category": "US_OPTION"}], **extra}
    return {"order": o, "group": {"combo_type": "NORMAL"}}


def roundtrip():
    return [order("buy", "BUY"), order("sell", "SELL", price="1.94", at="2026-11-10T18:21:08Z"),
            order("cancelled", "SELL", qty=0, price="2.60", status="CANCELLED")]


def two_same_day_trades():
    records = roundtrip()[:2]
    second_buy = order("buy2", "BUY", price="1.50", at="2026-11-10T18:30:00Z")
    second_sell = order("sell2", "SELL", price="2.00", at="2026-11-10T18:45:00Z")
    for record in (second_buy, second_sell):
        record["order"]["legs"][0]["strike_price"] = "671.00"
        record["order"]["legs"][0]["option_type"] = "CALL"
    return records + [second_buy, second_sell]


def add_open_same_day_trade(records):
    third = order("buy3", "BUY", price="1.25", at="2026-11-10T18:50:00Z")
    third["order"]["legs"][0]["strike_price"] = "672.00"
    third["order"]["legs"][0]["option_type"] = "CALL"
    return records + [third]


def test_real_history_shape_matches_contract_not_order_leg_id():
    p = project(roundtrip())
    assert len(p) == 1
    t = p["buy:buy"]
    assert t["state"] == "complete"
    assert t["entry_time"] == "13:08:45" and t["exit_time"] == "13:21:08"
    assert t["entry_price"] == 2.17 and t["exit_price"] == 1.94
    assert "cancelled" not in t["order_ids"]


def test_same_day_groups_preserve_entries_and_sum_individual_gross_pnl(tmp_path):
    path = tmp_path/"journal.db"
    with JournalDB(path) as db:
        db.sync("account", two_same_day_trades())
        before = [db.get(1), db.get(2)]
        group_id = db.save_group(
            [1, 2], "QQQ opening breakdown",
            {"thesis": "Shared setup thesis", "exit_reason": "Shared exit logic",
             "followed_plan": "Y", "signal_type": "MANUAL", "notes": "Same campaign"})
        group = db.group_summary(group_id)
        assert group["date"] == "2026-11-10" and group["member_count"] == 2
        assert group["complete_count"] == 2 and group["gross_pnl"] == 27.0
        assert {entry["group_id"] for entry in group["members"]} == {group_id}
        assert db.get(1).get("thesis", "") == before[0].get("thesis", "") == ""
        assert db.get(2).get("notes", "") == before[1].get("notes", "") == ""
        assert [trade.pnl_dollars for trade in db.trades()] == [-23.0, 50.0]

        # Selecting the same group can revise shared annotations without rewriting entries.
        db.save_group([2, 1], "Updated group", {"thesis": "Revised shared thesis"})
        assert db.group_summary(group_id)["title"] == "Updated group"
        assert db.group_summary(group_id)["thesis"] == "Revised shared thesis"
        assert db.get(1).get("thesis", "") == db.get(2).get("thesis", "") == ""
        export_path = tmp_path/"grouped.csv"
        db.export_csv(export_path)
        with export_path.open() as fh:
            exported = list(csv.DictReader(fh))
        assert len(exported) == 2
        assert all(row["group_id"] == str(group_id) for row in exported)
        assert all(row["group_title"] == "Updated group" for row in exported)

    # Opening the old database again applies only idempotent CREATE IF NOT EXISTS migrations.
    with JournalDB(path) as db:
        assert len(db.groups()) == 1 and db.group_summary(group_id)["gross_pnl"] == 27.0
        assert db.get(1)["entry_price"] == 2.17 and db.get(2)["exit_price"] == 2.0


def test_group_rejects_cross_day_and_overlapping_membership(tmp_path):
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", add_open_same_day_trade(two_same_day_trades()))
        db.sync("account", [order("nextday", "BUY", at="2026-11-11T18:00:00Z")])
        with pytest.raises(ValueError, match="same trading date"):
            db.prepare_group([1, 4])
        db.save_group([1, 2], "First", {})
        with pytest.raises(ValueError, match="other member IDs"):
            db.prepare_group([1, 3])


def test_opening_pre_group_journal_adds_group_tables_without_rewriting_entries(tmp_path):
    path = tmp_path/"journal.db"
    with JournalDB(path) as db:
        trade = Trade(symbol="QQQ", direction="CALL", quantity=1,
                      entry_price=1.25, exit_price=1.75,
                      date="2026-11-10", entry_time="10:00", exit_time="10:05")
        saved = db.append_manual(trade)
        db.edit(saved.id, {"thesis": "Original individual journal"})
        original = db.get(saved.id)
        with db.conn:
            db.conn.execute("DROP TABLE trade_group_members")
            db.conn.execute("DROP TABLE trade_groups")

    with JournalDB(path) as upgraded:
        restored = upgraded.get(saved.id)
        assert restored["entry_price"] == original["entry_price"] == 1.25
        assert restored["thesis"] == original["thesis"] == "Original individual journal"
        assert restored["group_id"] is None and upgraded.groups() == []


def test_sync_twice_retains_every_edit_and_is_noop(tmp_path):
    with JournalDB(tmp_path/"journal.db") as db:
        report = db.sync("account", roundtrip())
        assert report["new_orders"] == 3 and report["new_trades"] == 1
        identity = db.entries()[0]["id"]
        db.edit(identity, {"notes": "I chased", "thesis": "ceiling rejection",
                           "entry_price": 2.20, "entry_time": "13:08:46", "followed_plan": "N"})
        before = db.get(identity)
        assert all(v == 0 for v in db.sync("account", roundtrip()).values())
        after = db.get(identity)
        assert before == after
        assert after["broker"]["entry_price"] == 2.17
        assert after["broker"]["entry_time"] == "13:08:45"
        assert db.trades()[0].pnl_dollars == -26.
        assert db.conn.execute("SELECT COUNT(*) FROM broker_revisions").fetchone()[0] == 3
    assert (tmp_path/"journal.db").stat().st_mode & 0o777 == 0o600


def test_correction_flags_review_without_replacing_overrides(tmp_path):
    records = roundtrip()
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", records)
        identity = db.entries()[0]["id"]
        db.edit(identity, {"entry_price": 2.20, "notes": "keep me"})
        records[0]["order"]["filled_price"] = "2.18"
        report = db.sync("account", records)
        assert report["changed_orders"] == 1 and report["changed_trades"] == 1
        row = db.get(identity)
        assert row["broker"]["entry_price"] == 2.18 and row["entry_price"] == 2.20
        assert row["notes"] == "keep me" and row["reviewed"]
        assert row["needs_review"] and row["broker_changed"]
        assert db.conn.execute("SELECT COUNT(*) FROM broker_revisions").fetchone()[0] == 4


def test_partial_exits_and_partially_filled_cancellation(tmp_path):
    records = [order("buy", "BUY", qty=3, status="CANCELLED"),
               order("sell1", "SELL", qty=1, price="3.00", at="2026-11-10T18:10:00Z")]
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", records)
        identity = db.entries()[0]["id"]
        assert db.get(identity)["remaining"] == 2
        assert db.trades() == []
        db.edit(identity, {"notes": "Scaling out"})
        records.append(order("sell2", "SELL", qty=2, price="1.50", at="2026-11-10T18:20:00Z"))
        db.sync("a", records)
        row = db.get(identity)
        assert row["state"] == "complete" and row["exit_price"] == 2.
        assert row["notes"] == "Scaling out"
        assert db.trades()[0].pnl_dollars == -51.


def test_pending_fills_do_not_become_final_pnl(tmp_path):
    records = roundtrip()
    records[0]["order"]["status"] = "SUBMITTED"
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", records)
        assert db.entries()[0]["state"] == "provisional"
        assert db.trades() == []


def test_fifo_scale_in_with_different_ids_and_multiple_accounts(tmp_path):
    records = [order("buy1", "BUY"), order("buy2", "BUY", price="2.00", at="2026-11-10T18:09:00Z"),
               order("sell", "SELL", qty=2, price="3.00", at="2026-11-10T18:20:00Z")]
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", records)
        assert len(db.trades()) == 2
        assert sum(t.pnl_dollars for t in db.trades()) == 183.
        db.sync("b", roundtrip())
        assert len(db.trades()) == 3  # same broker order IDs in a different account do not collide


def test_unsupported_short_unmatched_and_missing_fill_time_are_not_fake_longs(tmp_path):
    short = order("short", "SELL", position_intent="SELL_TO_OPEN")
    multi = order("multi", "BUY", option_strategy="VERTICAL")
    missing = order("missing", "BUY")
    missing["order"].pop("filled_time_at")
    records = [short, multi, missing, order("orphan", "SELL")]
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", records)
        assert {e["state"] for e in db.entries()} == {"unsupported", "unmatched"}
        assert len(db.entries()) == 4 and db.trades() == []


def test_projection_reclassification_archives_old_row_instead_of_deleting_notes(tmp_path):
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", [roundtrip()[1]])
        old_id = db.entries()[0]["id"]
        db.edit(old_id, {"notes": "Missing opening fill"})
        db.sync("a", roundtrip())
        assert db.get(old_id)["notes"] == "Missing opening fill"
        assert not db.get(old_id)["active"]
        assert len(db.trades()) == 1


def test_sync_transaction_rolls_back_all_records_on_invalid_input(tmp_path):
    with JournalDB(tmp_path/"journal.db") as db:
        with pytest.raises(KeyError):
            db.sync("a", [roundtrip()[0], {"order": {}}])
        assert db.conn.execute("SELECT COUNT(*) FROM broker_orders").fetchone()[0] == 0
        assert db.entries() == []


def test_cannot_accidentally_repurpose_an_unrelated_database(tmp_path):
    path = tmp_path/"other.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE user_work(note TEXT)")
    with pytest.raises(ValueError, match="not a journal"):
        JournalDB(path)
    with sqlite3.connect(path) as conn:
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        assert tables == [("user_work",)]


def test_migration_backup_multiline_notes_once_and_explicit_merge(tmp_path):
    path = tmp_path/"journal.csv"
    manual = Trade(symbol="QQQ", direction="PUT", quantity=1, entry_price=2.17,
                   exit_price=1.94, entry_time="13:08", strike=670, expiry="2026-11-10",
                   date="2026-11-10", notes='Line one\nLine two with "quotes"', followed_plan="N")
    append_trade(manual, str(path))
    before = path.read_bytes()
    with JournalDB(tmp_path/"journal.db") as db:
        assert db.migrate_csv(path) == 1
        assert db.migrate_csv(path) == 0
        assert next((tmp_path/"journal-backups").iterdir()).read_bytes() == before
        assert db.entries()[0]["notes"] == manual.notes
        db.sync("a", roundtrip())
        assert len(db.trades()) == 2  # never silently merge possible manual duplicates
        imported_id = db.entries()[1]["id"]
        db.merge_manual(imported_id, manual.id)
        assert len(db.trades()) == 1
        assert db.get(imported_id)["notes"] == manual.notes
        assert db.get(imported_id)["followed_plan"] == "N"
        assert not db.get(manual.id)["active"]
        db.sync("a", roundtrip())
        assert db.get(imported_id)["notes"] == manual.notes
        dest = tmp_path/"export.csv"
        db.export_csv(dest)
        with dest.open() as fh:
            assert next(csv.DictReader(fh))["notes"] == manual.notes
        with pytest.raises(FileExistsError):
            db.export_csv(dest)
    assert path.read_bytes() == before


def test_merge_is_atomic_if_archiving_fails(tmp_path):
    with JournalDB(tmp_path/"journal.db") as db:
        trade = Trade(symbol="QQQ", direction="PUT", quantity=1, entry_price=2.17,
                      exit_price=1.94, date="2026-11-10", notes="Keep this manual note")
        db.append_manual(trade)
        db.sync("a", roundtrip())
        imported = next(e for e in db.entries() if e["source_key"].startswith("webull:"))
        db.conn.executescript("""CREATE TRIGGER stop_archive BEFORE UPDATE OF active ON entries
            WHEN NEW.active=0 BEGIN SELECT RAISE(ABORT,'test archive failure'); END;""")
        with pytest.raises(sqlite3.IntegrityError):
            db.merge_manual(imported["id"], trade.id)
        assert not db.get(imported["id"]).get("notes")
        assert db.get(trade.id)["active"]


def test_different_option_deliverables_never_match():
    records = roundtrip()
    records[1]["order"]["legs"][0]["option_contract_deliverable"] = "adjusted shares"
    projected = project(records)
    assert {v["state"] for v in projected.values()} == {"open", "unmatched"}


@pytest.mark.parametrize("changes", [{"entry_price": float("nan")}, {"quantity": 1.5},
                                      {"entry_time": "25:70"}, {"excluded": "false"},
                                      {"followed_plan": "maybe"}, {"direction": "LONG"}])
def test_invalid_edit_is_atomic(tmp_path, changes):
    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("a", roundtrip())
        identity = db.entries()[0]["id"]
        before = db.get(identity)
        with pytest.raises(ValueError):
            db.edit(identity, changes)
        assert db.get(identity) == before


def response(value):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: value)


def test_history_read_only_pagination_and_exact_utc_z():
    call = Mock(side_effect=[response({"data": [{"orders": [roundtrip()[0]["order"]]}],
                                      "pagination_key": "next"}),
                             response({"data": [{"orders": [roundtrip()[1]["order"]]}]})])
    client = SimpleNamespace(order_v3=SimpleNamespace(list_order_history=call))
    api = WebullHistory(client=client, sleep=lambda _: None)
    records = api.history("a", datetime(2026, 11, 10, tzinfo=UTC),
                          datetime(2026, 11, 11, tzinfo=UTC))
    assert len(records) == 2 and call.call_count == 2
    assert call.call_args_list[0].kwargs["start_time"] == "2026-11-10T00:00:00.000Z"
    assert call.call_args_list[1].kwargs["pagination_key"] == "next"


def test_pagination_failure_never_returns_a_partial_success():
    call = Mock(return_value=response({"data": [], "pagination_key": "same"}))
    api = WebullHistory(client=SimpleNamespace(order_v3=SimpleNamespace(list_order_history=call)),
                        sleep=lambda _: None)
    with pytest.raises(HistoryError, match="pagination"):
        api.history("a", datetime(2026, 11, 10, tzinfo=UTC),
                    datetime(2026, 11, 11, tzinfo=UTC))


def test_errors_do_not_expose_sdk_body_credentials_or_accounts():
    call = Mock(side_effect=RuntimeError("secret-key account-private-body"))
    api = WebullHistory(client=SimpleNamespace(account_v2=SimpleNamespace(get_account_list=call)))
    with pytest.raises(HistoryError) as exc:
        api.accounts()
    assert "secret-key" not in str(exc.value) and "private-body" not in str(exc.value)


def test_sdk_rate_limit_waits_once_then_succeeds_without_exposing_error_body():
    class SDKRateLimitError(Exception):
        http_status = 429

    clock = [100.]
    sleeps, notices = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    call = Mock(side_effect=[SDKRateLimitError("private broker body"), response([])])
    api = WebullHistory(client=SimpleNamespace(account_v2=SimpleNamespace(get_account_list=call)),
                        clock=lambda: clock[0], sleep=sleep, notify=notices.append)
    assert api.accounts() == []
    assert call.call_count == 2 and sleeps == [30.]
    assert "account lookup" in notices[0]
    assert all("private" not in message for message in notices)


def test_retry_after_header_and_persistent_cooldown_across_instances(tmp_path):
    import requests

    clock = [100.]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "120"
    call = Mock(return_value=limited)
    path = tmp_path/"rate.json"
    api = WebullHistory(clock=lambda: clock[0], sleep=sleep, rate_file=path)
    with pytest.raises(HistoryError, match="order history cooling down"):
        api.request(call)
    assert call.call_count == 1 and sleeps == []  # never waits beyond bounded90s budget
    clock[0] = 140.
    next_call = Mock(return_value=response({"data": []}))
    another = WebullHistory(clock=lambda: clock[0], sleep=sleep, rate_file=path)
    assert another.request(next_call) == {"data": []}
    assert sleeps == [80.]
    assert path.stat().st_mode & 0o777 == 0o600


def test_persistent_rate_limit_stops_after_one_retry():
    class SDKRateLimitError(Exception):
        http_status = 429

    clock = [100.]
    call = Mock(side_effect=SDKRateLimitError())

    def sleep(seconds):
        clock[0] += seconds

    api = WebullHistory(clock=lambda: clock[0], sleep=sleep)
    with pytest.raises(HistoryError, match="still rate limited"):
        api.request(call)
    assert call.call_count == 2


def test_retry_after_http_date_and_conservative_page_spacing():
    from email.utils import format_datetime

    clock = [100.]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    api = WebullHistory(clock=lambda: clock[0], sleep=sleep)
    header = format_datetime(datetime.fromtimestamp(145., UTC))
    assert api.retry_delay(SimpleNamespace(headers={"Retry-After": header}), 2.1) == 45.
    call = Mock(return_value=response([]))
    api.request(call)
    api.request(call)
    assert sleeps == pytest.approx([2.1])


def test_empty_interactive_review_never_asks_for_trade_id(tmp_path, monkeypatch):
    from src.journal.workflow import review

    with JournalDB(tmp_path/"journal.db") as db:
        monkeypatch.setattr("typer.prompt", Mock(side_effect=AssertionError("no empty prompt")))
        review(db)


def test_journal_views_keep_trade_data_in_aligned_readable_layout(tmp_path, capsys):
    from src.journal.workflow import display_entries, show_entry

    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", roundtrip())
        display_entries(db)
        ledger = capsys.readouterr().out
        assert "ID  Date        Group  Contract" in ledger
        assert "Entry → Exit (ET)" in ledger and "Gross P&L" in ledger
        assert "QQQ 670.0 PUT 2026-11-10" in ledger
        assert "$-23.00" in ledger and "* Needs review" in ledger

        show_entry(db, 1)
        details = capsys.readouterr().out
        assert "Trade #1 · QQQ 670.0 PUT · 2026-11-10" in details
        assert "Entry price" in details and "Exit timestamp" in details
        assert "Entry thesis" in details and "Order IDs" in details
        assert "Exit fills:" in details and "Price: 1.94" in details
        assert '"entry_price"' not in details


def test_review_uses_inline_multiline_fields_for_all_long_form_annotations(tmp_path, monkeypatch):
    from src.journal.workflow import review

    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", roundtrip())
        monkeypatch.setattr(
            "typer.prompt", Mock(side_effect=["1", "Y", "BREAKOUT", "q"])
        )
        multiline = Mock(side_effect=["First thesis line\nEarlier line revised",
                                      "Exit rationale\nExpanded in the inline editor",
                                      "Follow-up note\nMore context"])
        monkeypatch.setattr("src.journal.workflow._prompt_multiline", multiline)

        review(db)

        saved = db.get(1)
        assert saved["thesis"] == "First thesis line\nEarlier line revised"
        assert saved["exit_reason"] == "Exit rationale\nExpanded in the inline editor"
        assert saved["notes"] == "Follow-up note\nMore context"
        assert multiline.call_count == 3
        assert multiline.call_args_list[0].args[:2] == ("Entry thesis", "")
        assert "Trade #1" in multiline.call_args_list[0].args[2][0]
        assert multiline.call_args_list[1].args[0] == "Exit thesis / reason"


def test_inline_multiline_prompt_keeps_question_visible_and_edits_earlier_line(monkeypatch):
    import curses

    from src.journal.workflow import _prompt_multiline

    class FakeScreen:
        def __init__(self):
            self.keys = [curses.KEY_UP, curses.KEY_END, "!", curses.KEY_F2]
            self.rendered = []

        def keypad(self, _enabled):
            pass

        def getmaxyx(self):
            return 24, 80

        def erase(self):
            self.rendered = []

        def addnstr(self, _row, _column, text, _length):
            self.rendered.append(text)

        def move(self, _row, _column):
            pass

        def refresh(self):
            pass

        def get_wch(self):
            return self.keys.pop(0)

    screen = FakeScreen()
    monkeypatch.setattr(curses, "wrapper", lambda callback: callback(screen))
    terminal = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr("src.journal.workflow.sys.stdin", terminal)
    monkeypatch.setattr("src.journal.workflow.sys.stdout", terminal)

    assert (_prompt_multiline("Entry thesis", "First line\nSecond line",
                              ("Trade #124 · QQQ 688.0 CALL · 2026-11-12",
                               "Entry: 3.09 @ 09:46:47 ET | Exit: 1.34 @ 10:08:14 ET"))
            == "First line!\nSecond line")
    assert "Entry thesis" in screen.rendered
    assert "Trade #124 · QQQ 688.0 CALL · 2026-11-12" in screen.rendered
    assert "Entry: 3.09 @ 09:46:47 ET | Exit: 1.34 @ 10:08:14 ET" in screen.rendered


def test_review_list_keeps_previously_reviewed_trades_accessible(tmp_path, monkeypatch, capsys):
    from src.journal.workflow import review

    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", roundtrip())
        db.edit(1, {"thesis": "Reviewed thesis"})
        monkeypatch.setattr("typer.prompt", Mock(return_value="q"))

        review(db)

        output = capsys.readouterr().out
        assert "  1   2026-11-10" in output
        assert "* Needs review" in output
        assert "unmarked entries have been reviewed" in output


def test_interactive_review_pages_to_old_november_fifth_trade(tmp_path, monkeypatch, capsys):
    from src.journal.workflow import review

    with JournalDB(tmp_path/"journal.db") as db:
        for index in range(35):
            date = "2026-11-05" if index < 5 else "2026-11-10"
            db.append_manual(Trade(symbol="QQQ", direction="CALL", quantity=1,
                                   entry_price=1.0, exit_price=1.1,
                                   date=date, entry_time="10:00", exit_time="10:05"))
        monkeypatch.setattr("typer.prompt", Mock(side_effect=["older", "1", "Y", "MANUAL", "q"]))
        monkeypatch.setattr("src.journal.workflow._prompt_multiline", Mock(return_value=""))

        review(db)

        output = capsys.readouterr().out
        assert "Showing entries 31–35 of 35" in output
        assert "Trade #1 · QQQ" in output and "2026-11-05" in output
        assert "Saved #1" in output


def test_journal_display_sorts_by_trade_date_not_assigned_id(tmp_path, capsys):
    from src.journal.workflow import display_entries

    with JournalDB(tmp_path/"journal.db") as db:
        old = Trade(symbol="QQQ", direction="PUT", quantity=1,
                    entry_price=1.0, exit_price=1.5, date="2026-11-02",
                    entry_time="10:00", exit_time="10:05")
        recent = Trade(symbol="QQQ", direction="PUT", quantity=1,
                       entry_price=1.0, exit_price=1.5, date="2026-11-16",
                       entry_time="10:00", exit_time="10:05")
        db.append_manual(old)
        db.append_manual(recent)

        display_entries(db, limit=2)

        output = capsys.readouterr().out
        assert output.index("2026-11-16") < output.index("2026-11-02")


def test_review_accepts_multiple_ids_and_saves_shared_group_once(tmp_path, monkeypatch, capsys):
    from src.journal.workflow import review

    with JournalDB(tmp_path/"journal.db") as db:
        db.sync("account", two_same_day_trades())
        monkeypatch.setattr("typer.prompt", Mock(side_effect=[
            "1-2", "QQQ opening breakdown", "Y", "MANUAL", "q"
        ]))
        multiline = Mock(side_effect=["Shared entry thesis", "Shared exit plan", "Common notes"])
        monkeypatch.setattr("src.journal.workflow._prompt_multiline", multiline)

        review(db)

        group = db.groups()[0]
        assert group["title"] == "QQQ opening breakdown"
        assert group["member_count"] == 2 and group["gross_pnl"] == 27.0
        assert group["thesis"] == "Shared entry thesis"
        assert group["exit_reason"] == "Shared exit plan"
        assert group["notes"] == "Common notes"
        assert multiline.call_count == 3
        assert all(not db.get(identity).get("thesis") for identity in (1, 2))
        output = capsys.readouterr().out
        assert "Saved group G1" in output and "combined gross P&L $+27.00" in output


def test_trade_id_selection_accepts_ranges_and_mixed_lists():
    from src.journal.workflow import _parse_trade_ids

    assert _parse_trade_ids("60-65") == [60, 61, 62, 63, 64, 65]
    assert _parse_trade_ids("60-62, 70, 75-76") == [60, 61, 62, 70, 75, 76]
    with pytest.raises(ValueError, match="must ascend"):
        _parse_trade_ids("65-60")
    with pytest.raises(ValueError, match="duplicates"):
        _parse_trade_ids("60-62,62")


def test_groups_command_lists_combined_result_without_touching_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with JournalDB(tmp_path/"data/journal.db") as db:
        db.sync("account", two_same_day_trades())
        db.save_group([1, 2], "Same-day campaign", {})

    result = CliRunner().invoke(journal_app, ["groups"])
    assert result.exit_code == 0, result.output
    assert "Same-day campaign" in result.output
    assert "$+27.00" in result.output


class FakeBroker:
    def __init__(self):
        self.calls = 0

    def accounts(self):
        self.calls += 1
        return [{"account_id": "cash-secret", "account_number": "12340000", "account_type": "CASH"},
                {"account_id": "margin-secret", "account_number": "98761111",
                 "account_type": "MARGIN"}]

    def history(self, account, start, end):
        self.calls += 1
        assert account == "margin-secret"
        assert start.tzinfo and end.tzinfo
        return deepcopy(roundtrip())


def test_cli_default_sync_edit_stats_and_offline_preserve_everything(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = FakeBroker()
    monkeypatch.setattr("src.journal.workflow.broker_client", lambda: broker)
    runner = CliRunner()
    first = runner.invoke(journal_app, ["--account", "MARGIN"])
    assert first.exit_code == 0, first.output
    assert "1 new journal entries" in first.output and "-23.00" in first.output
    assert "margin-secret" not in first.output
    edit = runner.invoke(journal_app, ["edit", "1", "--notes", "Do not overwrite",
                                      "--entry-price", "2.20"])
    assert edit.exit_code == 0, edit.output
    again = runner.invoke(journal_app, [])
    assert again.exit_code == 0 and "0 new orders" in again.output
    before_calls = broker.calls
    offline = runner.invoke(journal_app, ["--offline"])
    assert offline.exit_code == 0 and broker.calls == before_calls
    show = runner.invoke(journal_app, ["show", "1"])
    assert "Do not overwrite" in show.output
    stats = runner.invoke(journal_app, ["stats"])
    assert stats.exit_code == 0 and "-26.00" in stats.output
    assert broker.calls == before_calls  # stats/show/edit never implicitly sync
    with JournalDB(tmp_path/"data/journal.db") as db:
        assert db.get(1)["entry_price"] == 2.20
        assert db.get(1)["broker"]["entry_price"] == 2.17


def test_multiple_accounts_require_selection_without_a_tty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = FakeBroker()
    monkeypatch.setattr("src.journal.workflow.broker_client", lambda: broker)
    result = CliRunner().invoke(journal_app, ["sync"])
    assert result.exit_code == 1
    assert "Multiple Webull accounts" in result.output
    assert broker.calls == 1  # never guessed an account or fetched its history


def test_explicit_legacy_csv_add_remains_compatible(tmp_path):
    path = str(tmp_path/"legacy.csv")
    result = CliRunner().invoke(journal_app, ["add", "--direction", "PUT", "--entry-price", "2.17",
                                            "--exit-price", "1.94", "--entry-time", "13:08",
                                            "--symbol", "QQQ", "--quantity", "1", "--file", path])
    assert result.exit_code == 0, result.output
    assert list(csv.DictReader(open(path)))[0]["pnl_dollars"] == "-23.0"
