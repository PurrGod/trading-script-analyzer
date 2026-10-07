"""Tests for the manual trade journal (src/journal)."""

from src.journal.store import Trade, append_trade, compute_stats, load_trades


def test_append_and_load(tmp_path):
    path = str(tmp_path / "journal.csv")
    t = Trade(
        symbol="SPY",
        direction="CALL",
        signal_type="CALL_BREAKOUT",
        verdict="TAKE",
        quantity=2,
        entry_time="09:52",
        entry_price=3.25,
        exit_price=3.74,
        exit_reason="TRAIL",
    )
    saved = append_trade(t, path)

    assert saved.id == 1
    assert saved.pnl_dollars == 98.0
    assert saved.pnl_pct == 15.08
    assert saved.session == "morning"

    loaded = load_trades(path)
    assert len(loaded) == 1
    assert loaded[0].pnl_dollars == 98.0
    assert loaded[0].direction == "CALL"


def test_put_pnl_is_long_option(tmp_path):
    path = str(tmp_path / "journal.csv")
    # You BUY puts; a premium drop is a loss (not a gain).
    t = Trade(direction="PUT", quantity=2, entry_price=2.90, exit_price=2.55)
    saved = append_trade(t, path)
    assert saved.pnl_dollars == -70.0


def test_skipped_records_point_move_not_dollars(tmp_path):
    path = str(tmp_path / "journal.csv")
    t = Trade(
        direction="PUT",
        skipped="Y",
        entry_price=769.50,
        exit_price=769.90,
        exit_reason="SKIPPED",
    )
    saved = append_trade(t, path)
    # Raw underlying points, NOT *100
    assert saved.pnl_dollars == 0.40


def test_stats_breakdowns(tmp_path):
    path = str(tmp_path / "journal.csv")
    append_trade(Trade(direction="CALL", signal_type="CALL_BREAKOUT", verdict="TAKE",
                       quantity=2, entry_price=3.25, exit_price=3.74,
                       entry_time="09:52", exit_reason="TRAIL"), path)
    append_trade(Trade(direction="PUT", signal_type="PUT_BREAKOUT", verdict="CAUTION",
                       quantity=2, entry_price=2.90, exit_price=2.55,
                       entry_time="10:31", exit_reason="STOP"), path)
    append_trade(Trade(direction="CALL", signal_type="CALL_BREAKOUT", verdict="TAKE",
                       quantity=1, entry_price=2.00, exit_price=2.30,
                       entry_time="14:05", exit_reason="TARGET"), path)

    s = compute_stats(file=path)
    assert s["taken"]["count"] == 3
    assert s["taken"]["wins"] == 2
    assert s["taken"]["losses"] == 1
    assert s["total_pnl"] == 98.0 - 70.0 + 30.0
    assert s["profit_factor"] == round(128.0 / 70.0, 2)
    assert s["by_signal_type"]["CALL_BREAKOUT"]["count"] == 2
    assert s["by_hour"]["09:00"]["count"] == 1
    assert s["by_verdict"]["TAKE"]["count"] == 2
    assert s["by_exit_reason"]["STOP"]["total_pnl"] == -70.0


def test_stats_empty(tmp_path):
    s = compute_stats(file=str(tmp_path / "none.csv"))
    assert s["total_logged"] == 0
    assert s["taken"]["count"] == 0
    assert s["expectancy"] == 0.0
