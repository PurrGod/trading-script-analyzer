"""Persistent source deltas, stable canvas IDs, freshness and publisher cadence."""
import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import scripts.gex_window as gw


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def state(seconds=1000, values=None, **kwargs):
    return {
        "written_at": stamp(seconds), "data_as_of": stamp(seconds),
        "flow_as_of": stamp(seconds), "ladder_as_of": stamp(seconds),
        "stale": False, "flow_stale": False, "ladder_stale": False,
        "provider": "gexfocus", "price": 100.2, "flip": 100.0, "ndf": 1e6,
        "ladder": [{"strike": s, "total": v}
                   for s, v in (values or {101: 2e9, 100: -1e9, 99: 0}).items()],
        **kwargs,
    }


def test_repeated_writer_heartbeat_does_not_erase_deltas():
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    assert tracker.deltas[101] is None
    update = state(1060, {101: 2.01e9, 100: -0.9e9, 99: -1e5})
    tracker.observe(update, 1060)
    assert tracker.deltas == {101: 1e7, 100: 1e8, 99: -1e5}
    assert tracker.minute[101] == 1e7
    assert tracker.minute_span == 60
    for now in (1061, 1062, 1100):
        assert not tracker.observe({**update, "written_at": stamp(now),
                                    "flow_as_of": stamp(now), "price": 100.3}, now)
    assert tracker.deltas[100] == 1e8
    assert len(tracker.history) == 2


def test_genuine_unchanged_map_is_zero_change_not_previous_move():
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    tracker.observe(state(1060, {101: 3e9, 100: -2e9}), 1060)
    tracker.observe(state(1120, {101: 3e9, 100: -2e9}), 1120)
    assert tracker.deltas[101] == 0
    assert tracker.minute[101] == 0


def test_minute_baseline_requires_coverage_and_no_interpolation():
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    tracker.observe(state(1030, {101: 3e9}), 1030)
    assert tracker.minute[101] is None  # 30s step: still warming up
    tracker.observe(state(1060, {101: 4e9}), 1060)
    assert tracker.minute[101] == 2e9
    assert tracker.minute_span == 60


def test_single_60s_cadence_still_produces_true_minute_delta():
    """A 60s-only ladder update must not leave Δ~1m mirroring Δ update.

    The >=60s floor meant the one qualifying 60s sample was skipped, so the
    minute column silently showed the previous-update delta instead.
    """
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    tracker.observe(state(1060, {101: 3e9}), 1060)
    # First 60s step: baseline and update delta coincide by construction.
    assert tracker.minute[101] == tracker.deltas[101] == 1e9
    assert tracker.minute_span == 60
    # A larger fast spike on the newest sample must show a SMALLER minute move
    # than the update step, proving the two columns are independent windows.
    tracker.observe(state(1120, {101: 5e9}), 1120)
    assert tracker.deltas[101] == 2e9
    assert tracker.minute[101] == 2e9
    assert tracker.minute_span == 60
    # A flat newest sample: both columns read 0 — the minute baseline has
    # rolled forward to the 1120 sample, as a 60s lookback should.
    tracker.observe(state(1180, {101: 5e9}), 1180)
    assert tracker.deltas[101] == 0
    assert tracker.minute[101] == 0
    assert tracker.minute_span == 60


def test_thirty_minute_column_warms_up_and_is_labelled(window, monkeypatch):
    """The third column is the 30-minute change. Before 25 minutes of history it is blank."""
    win, initial = window
    assert "Δ 30m context warming up" in win.footer.cget("text")
    updated = state(gw._timestamp(initial["ladder_as_of"]) + 60,
                    {101: 2.5e9, 100: -1e9, 99: 0})
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    assert "Δ 30m context warming up" in win.footer.cget("text")
    assert win.canvas.itemcget(win._ladder_items[101]["minute"], "text") == "—"


def test_right_panel_shows_gamma_detail(window):
    win, _ = window
    text = win.kv2.cget("text")
    assert "LOCAL ±5" in text and "FLIP" in text
    assert "LADDER AGE" in text
    assert "CALL GEX" in text and "0DTE PREM" in text


def test_new_strikes_have_unknown_baseline():
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    tracker.observe(state(1060, {101: 3e9, 102: 1e9}), 1060)
    assert tracker.deltas[102] is None
    assert tracker.minute[102] is None
    assert 99 not in tracker.current


@pytest.mark.parametrize("seconds", [900, 2000])
def test_clock_rewind_or_gap_resets_baselines(seconds):
    tracker = gw.LadderChanges()
    tracker.observe(state(), 1000)
    tracker.observe(state(seconds, {101: 3e9}), seconds)
    assert tracker.deltas[101] is None
    assert tracker.minute[101] is None
    assert len(tracker.history) == 1


def test_legacy_writer_changes_do_not_invent_source_updates():
    tracker = gw.LadderChanges()
    old = state()
    old.pop("ladder_as_of")
    tracker.observe(old, 1000)
    assert not tracker.observe({**old, "written_at": stamp(1010)}, 1010)
    assert len(tracker.history) == 1


def test_zero_and_small_negative_changes_visible():
    assert gw._format_change(0) == "= 0"
    assert gw._format_change(None) == "—"
    assert gw._format_change(-100_000) == "▼ -100.0K"
    assert gw._format_change(10_000_000) == "▲ +10.0M"


def test_source_age_never_uses_file_age():
    assert gw._age_text(stamp(1000), 1120) == "2.0m"
    assert gw._age_text(None, 1120) == "unknown"
    assert gw._age_text("2026-10-29 12:00:00", 1120) == "unknown"
    assert gw._age_text(stamp(1200), 1120) == "clock ahead"


@pytest.fixture
def window(monkeypatch):
    import tkinter as tk

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    initial = state(datetime.now(UTC).timestamp())
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    root.geometry("1100x900")
    win = gw.GexWindow(root, "QQQ", 11, 10)
    root.update()
    yield win, initial
    root.destroy()


def test_canvas_ids_survive_refresh_resize_and_font_change(window):
    win, initial = window
    ids = win.canvas.find_all()
    win.refresh()
    win._bump_font(1)
    win.root.geometry("1000x820")
    win.root.update()
    assert win.canvas.find_all() == ids
    # One refresh timer, not one additional chain per manual refresh.
    pending = win.root.tk.call("after", "info")
    assert len(pending) == 1


def test_updates_reuse_rows_and_keep_changes_visible(window, monkeypatch):
    win, initial = window
    before = win.canvas.find_all()
    updated = state(gw._timestamp(initial["ladder_as_of"]) + 1,
                    {101: 2.001e9, 100: -0.9e9, 99: 0})
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    item = win._ladder_items[100]["delta"]
    text = win.canvas.itemcget(item, "text")
    assert "▲ +100.0M" == text
    # Blue negative exposure is not a bearish/red price instruction.
    assert win.canvas.itemcget(win._ladder_items[100]["value"], "fill") == gw.GAMMA_NEG
    assert win.canvas.itemcget(item, "fill") == gw.CYAN
    assert win.canvas.itemcget(win._ladder_items[101]["delta"], "text") == "▲ +1.0M"
    win.refresh()
    win._draw_ladder()
    assert win.canvas.itemcget(item, "text") == text
    assert win.canvas.find_all() == before
    assert win._magnitudes(updated)["slope_delta"] == 1e8


def test_only_departing_strikes_are_deleted(window, monkeypatch):
    win, initial = window
    retained = win._ladder_items[101].copy()
    removed = set(win._ladder_items[99].values())
    updated = state(gw._timestamp(initial["ladder_as_of"]) + 1,
                    {101: 3e9, 100: -1e9, 102: 1e9})
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    assert win._ladder_items[101] == retained
    assert not removed.intersection(win.canvas.find_all())
    assert 102 in win._ladder_items


def test_value_updates_preserve_scroll_position(window, monkeypatch):
    win, initial = window
    win.span = 20
    seconds = gw._timestamp(initial["ladder_as_of"])
    rows = {s: (s - 100) * 1e8 for s in range(80, 121)}
    current = state(seconds + 1, rows)
    monkeypatch.setattr(gw, "_load", lambda symbol: current)
    win.refresh()
    win.root.update()
    win.canvas.yview_moveto(0.5)
    position = win.canvas.yview()
    assert position[0] > 0
    ids = win.canvas.find_all()
    current = state(seconds + 2, {s: v + 1e6 for s, v in rows.items()})
    win.refresh()
    win.root.update()
    assert win.canvas.yview() == position
    assert win.canvas.find_all() == ids


def test_file_failure_does_not_blank_ladder(window, monkeypatch):
    win, _ = window
    before = win.canvas.find_all()
    monkeypatch.setattr(gw, "_load", lambda symbol: None)
    win.refresh()
    assert win.canvas.find_all() == before
    assert "UNAVAILABLE" in win.ladder_label.cget("text")


def test_empty_stream_startup_shows_waiting_then_populates(window, monkeypatch):
    win, initial = window
    waiting = {**initial, "ladder": [], "ladder_as_of": None, "status": "stream receiving"}
    monkeypatch.setattr(gw, "_load", lambda symbol: waiting)
    win.refresh()
    assert "WAITING FOR STRIKE MAP" in win.ladder_label.cget("text")
    message = win._message_items["status"]
    assert "Stream values can arrive first" in win.canvas.itemcget(message, "text")
    assert win.canvas.itemcget(message, "state") == "normal"
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    win.refresh()
    assert len(win._ladder_items) == 3
    assert win.canvas.itemcget(message, "state") == "hidden"


def test_fresh_heartbeat_does_not_disguise_old_ladder(window, monkeypatch):
    win, initial = window
    old = {**initial, "ladder_as_of": stamp(datetime.now(UTC).timestamp() - 300)}
    monkeypatch.setattr(gw, "_load", lambda symbol: old)
    win.refresh()
    assert "STALE/UNKNOWN" in win.ladder_label.cget("text")
    assert "Stale/unknown age" in win.read.cget("text")
    assert "ladder 5.0m" in win.kv.cget("text")


def test_read_panel_delta_units_are_millions(window, monkeypatch):
    win, initial = window
    updated = state(gw._timestamp(initial["ladder_as_of"]) + 1,
                    {101: 2.01e9, 100: -0.9e9, 99: 0})
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    read = win.read.cget("text")
    assert "Δ update +10M" in read
    assert "10,000,000M" not in read


def test_publisher_exports_distinct_source_clocks(tmp_path, monkeypatch):
    from src.runner.watch import _write_gex_state

    monkeypatch.chdir(tmp_path)
    ctx = {"_data_as_of": stamp(1100), "_flow_as_of": stamp(1099),
           "_ladder_as_of": stamp(1040), "_ladder_stale": False,
           "_ladder_poll_seconds": 15,
           "_greeks": {"gex": {"timestamp": stamp(1040), "bars": []}}}
    _write_gex_state("QQQ", ctx)
    result = json.loads((tmp_path / "data/gex_live_QQQ.json").read_text())
    assert result["data_as_of"] == stamp(1100)
    assert result["flow_as_of"] == stamp(1099)
    assert result["ladder_as_of"] == stamp(1040)
    assert result["ladder_poll_seconds"] == 15
    assert result["written_at"] not in (result["data_as_of"], result["ladder_as_of"])


def test_write_vp_state_publishes_rth_profile(tmp_path, monkeypatch):
    """Premarket must not set POC — thin prints would misplace value."""
    import json

    import pandas as pd

    from src.runner.watch import _write_vp_state

    monkeypatch.chdir(tmp_path)
    idx = pd.date_range("2026-11-02 05:00", "2026-11-02 15:00", freq="1min")
    df = pd.DataFrame({"open": 700.0, "high": 701.0, "low": 699.0,
                       "close": 700.0, "volume": 1000.0}, index=idx)
    # A huge, high-priced premarket print: an RTH-less profile lands POC there.
    df.loc[pd.Timestamp("2026-11-02 06:00"), "volume"] = 50_000_000
    df.loc[pd.Timestamp("2026-11-02 06:00"), ["high", "low"]] = [860.0, 859.0]

    _write_vp_state("QQQ", df, pd.Timestamp("2026-11-02"))
    out = json.loads((tmp_path / "data/vp_live_QQQ.json").read_text())
    assert out["bar_count"] < len(df)          # premarket excluded
    assert 698 <= out["poc"] <= 701            # POC on RTH, not the 860 print


async def test_faster_publisher_keeps_archive_cadence(tmp_path, monkeypatch):
    import src.runner.watch as watch

    monkeypatch.chdir(tmp_path)
    watch._archive_last.clear()
    assert watch._ARCHIVE_EVERY == 5.0
    writes = []
    monkeypatch.setattr(watch, "_write_gex_state", lambda *args: writes.append(args))
    clock = iter([100.0, 101.0, 102.0])
    monkeypatch.setattr("time.time", lambda: next(clock))
    sleeps = []

    async def stop_after_three(interval):
        sleeps.append(interval)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(watch.asyncio, "sleep", stop_after_three)
    provider = SimpleNamespace(context=lambda symbol: {"gex_net": 1.0})
    with pytest.raises(asyncio.CancelledError):
        await watch._publish_gex_loop("QQQ", provider)
    assert sleeps == [1, 1, 1]
    assert len(writes) == 3
    archive = next((tmp_path / "data").glob("gex_archive_*.jsonl"))
    assert len(archive.read_text().splitlines()) == 1
    watch._archive_last.clear()


# ---------------------------------------------------------------------------
# Call/put split + price/volume confluence on the ladder
# ---------------------------------------------------------------------------


def test_ladder_shows_call_put_split(window, monkeypatch):
    """Net GEX alone hides WHO is hedging. The split column must show both."""
    win, initial = window
    updated = {**initial,
               "ladder_as_of": stamp(gw._timestamp(initial["ladder_as_of"]) + 1),
               "ladder": [
                   {"strike": 99, "total": 1e8, "calls": 1e8, "puts": 0.0},
                   {"strike": 100, "total": -1e9, "calls": 2e9, "puts": -3e9},
                   {"strike": 101, "total": 2e9, "calls": 2.5e9, "puts": -0.5e9},
               ]}
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    text = win.canvas.itemcget(win._ladder_items[100]["split"], "text")
    assert text == "+2,000/-3,000"


def test_call_put_split_missing_reads_dash(window, monkeypatch):
    # Legacy state without calls/puts must not crash; shows an em dash.
    win, initial = window
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    win.refresh()
    assert win.canvas.itemcget(win._ladder_items[101]["split"], "text") == "—"


def test_volume_levels_mark_matching_ladder_rows(window, monkeypatch):
    win, initial = window
    vp = {"poc": 101.0, "vah": 102.4, "val": 99.2,
          "hvn": [101.2], "price": 100.2}
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    monkeypatch.setattr(gw, "_load_vp", lambda symbol: vp)
    win.refresh()
    tag = win.canvas.itemcget(win._ladder_items[101]["tag"], "text")
    assert "POC" in tag


def test_missing_volume_profile_leaves_ladder_clean(window, monkeypatch):
    win, initial = window
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    monkeypatch.setattr(gw, "_load_vp", lambda symbol: None)
    win.refresh()
    assert "POC" not in win.canvas.itemcget(win._ladder_items[101]["tag"], "text")
    assert win.read.cget("text")  # read panel still renders


def test_details_toggle_collapses_to_core_lines(window, monkeypatch):
    win, initial = window
    monkeypatch.setattr(gw, "_load", lambda symbol: initial)
    win.refresh()
    collapsed = win.read.cget("text")          # collapsed by default (less clutter)
    assert "LOCAL ±5" in collapsed
    assert "POS ABOVE" in collapsed and "POS BELOW" in collapsed
    assert "MAX POS" not in collapsed and "MAX NEG" not in collapsed

    win._toggle_details()                      # expand to the full block
    full = win.read.cget("text")
    assert "MAX POS" in full and "LOCAL ±5" in full
    win._toggle_details()
    assert "MAX POS" not in win.read.cget("text")


def test_ai_read_off_by_default(window):
    win, _ = window
    assert win._ai_on is False                 # tests must never call the LLM
    win.refresh()
    assert "AI READ" in win.ai_label.cget("text")


@pytest.mark.parametrize("change", [{"price": 100.4}, {"net_gex": -.5},
                                     {"ladder_stale": True}, {"ndf": -2e6}])
def test_old_ai_stays_visible_but_is_marked_outdated(window, monkeypatch, change):
    from src.engine.gex_panel import snapshot_key

    win, initial = window
    win._ai_available = True
    win._ai_on = True
    win._ai_result = ("Old price and old wall", snapshot_key(win._last),
                      datetime.now(UTC).isoformat())
    win.refresh()
    assert win.ai.cget("text") == "Old price and old wall"
    assert "UNCHANGED INPUTS" in win.ai_label.cget("text")
    assert "price 100.20" in win.ai_label.cget("text")
    monkeypatch.setattr(gw, "_load", lambda symbol: {**initial, **change})
    win.refresh()
    assert win.ai.cget("text") == "Old price and old wall"
    assert "OUTDATED — not live levels" in win.ai_label.cget("text")


def test_ai_survives_map_change_and_missing_file_with_warning(window, monkeypatch):
    from src.engine.gex_panel import snapshot_key

    win, initial = window
    win._ai_available = True
    win._ai_on = True
    win._ai_result = ("Old wall", snapshot_key(win._last), "10:15:00 ET")
    updated = {**initial, "ladder": [{"strike": 101., "total": 1.1e9}]}
    monkeypatch.setattr(gw, "_load", lambda symbol: updated)
    win.refresh()
    assert win.ai.cget("text") == "Old wall"
    assert "OUTDATED" in win.ai_label.cget("text")
    win._ai_result = ("New wall", snapshot_key(win._last), "10:15:20 ET")
    win.refresh()
    assert win.ai.cget("text") == "New wall"
    monkeypatch.setattr(gw, "_load", lambda symbol: None)
    win.refresh()
    assert win.ai.cget("text") == "New wall"
    assert "OUTDATED" in win.ai_label.cget("text")


def test_ai_initial_wait_and_age_expiry_and_pause(window):
    from src.engine.gex_panel import snapshot_key

    win, _ = window
    win._ai_available = True
    win._ai_on = True
    win.refresh()
    assert "waiting for first completed read" in win.ai_label.cget("text")
    win._ai_result = ("An earlier read", snapshot_key(win._last),
                      stamp(datetime.now(UTC).timestamp() - 100))
    win.refresh()
    assert win.ai.cget("text") == "An earlier read"
    assert "OUTDATED" in win.ai_label.cget("text")
    win._ai_on = False
    win.refresh()
    assert win.ai.cget("text") == ""


def test_ai_read_wraps_and_is_not_truncated(window):
    """The read must wrap to the label width, not run off the edge.

    The old code wrapped at `width // 9` chars — a guess at chars-per-pixel
    that overflowed the right edge at every font size — and kept only 4 lines.
    """
    win, _ = window
    from src.engine.gex_panel import snapshot_key

    long_read = ("Local positive and negative concentrations coexist in this snapshot. "
                 "Nearby positive gamma is a potential obstacle, not a target. "
                 "The supplied numbers do not establish price direction or dealer hedge trades.")
    win._ai_available = True
    win._ai_on = True
    win._ai_result = (long_read, snapshot_key(win._last), "10:15:13 ET")
    win.refresh()

    # Whole read is present (nothing dropped), and Tk is doing the wrapping.
    assert win.ai.cget("text") == long_read
    wrap_px = int(win.ai.cget("wraplength"))
    assert wrap_px > 0
    # Every wrapped line, measured with the real font, fits the label.
    words, cur, lines = long_read.split(), "", []
    for w in words:
        trial = (cur + " " + w).strip()
        if win.mono_small.measure(trial) <= wrap_px:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    assert lines, "read should produce at least one line"
    win.root.update()
    usable = win.ai.winfo_width() - 28
    assert max(win.mono_small.measure(ln) for ln in lines) <= usable



# ---------------------------------------------------------------------------
# Level-change tags: 5-minute baseline, 30-minute context, live tagging
# ---------------------------------------------------------------------------


def test_five_minute_change_uses_the_sample_about_five_minutes_back():
    tracker = gw.LadderChanges()
    base = 1000
    for i in range(11):
        tracker.observe(state(base + 60 * i, {101: (1 + 0.1 * i) * 1e9,
                                              100: -1e9}), base + 60 * i)
    # Now is t=1600 (i=10, total 2.0bn). Five minutes back is t=1300 (i=5, 1.5bn).
    assert tracker.change5[101] == pytest.approx(0.5e9)


def test_thirty_minute_context_needs_thirty_minutes_of_history():
    tracker = gw.LadderChanges()
    base = 1000
    for i in range(0, 31):
        tracker.observe(state(base + 60 * i, {100: -(1 + 0.1 * i) * 1e9}),
                        base + 60 * i)
        if i < 24:
            assert tracker.change30 == {}          # nothing 25-30 minutes back yet
    assert tracker.change30[100] == pytest.approx(-3e9)   # vs t=1000, 30m back


def test_deepening_pit_is_tagged_live_and_named_in_the_read(window, monkeypatch):
    """A steadily deepening pit below price must get a confirmed DEEPEN tag."""
    win, initial = window
    as_of = gw._timestamp(initial["ladder_as_of"])
    for k in range(1, 9):
        frame = {**initial,
                 "ladder_as_of": stamp(as_of + 60 * k),
                 "ladder": [{"strike": 101, "total": 2e9},
                            {"strike": 100, "total": -1e9 - 0.1e9 * k}]}
        monkeypatch.setattr(gw, "_load", lambda symbol, f=frame: f)
        win.refresh()
    assert win._tags.get(100) == "DEEPEN"
    row_tag = win.canvas.itemcget(win._ladder_items[100]["tag"], "text")
    assert "DEEPEN" in row_tag
    # Numerical DEEPEN tag stays on the row; no claimed downside target in READ.
    assert "MIGRATING" not in win.read.cget("text")
    assert "not sell pressure" in win.read.cget("text")


# ---------------------------------------------------------------------------
# Stable ladder: rows keep their place, headings stay fixed while scrolling
# ---------------------------------------------------------------------------


def _row_y(win, strike):
    return win.canvas.coords(win._ladder_items[strike]["value"])[1]


def test_price_drift_inside_the_window_does_not_move_rows(window, monkeypatch):
    win, initial = window
    ladder = [{"strike": s, "total": 1e9} for s in range(95, 106)]
    base = {**initial, "ladder": ladder, "price": 100.2}
    monkeypatch.setattr(gw, "_load", lambda symbol: base)
    win.refresh()
    before = {s: _row_y(win, s) for s in (100, 101, 102)}
    for k, px in enumerate((100.3, 100.6, 99.8), start=1):
        upd = {**base, "price": px,
               "ladder_as_of": stamp(gw._timestamp(initial["ladder_as_of"]) + k)}
        monkeypatch.setattr(gw, "_load", lambda symbol, u=upd: u)
        win.refresh()
    assert {s: _row_y(win, s) for s in (100, 101, 102)} == before


def test_a_strike_leaving_the_ladder_does_not_move_the_others(window, monkeypatch):
    win, initial = window
    ladder = [{"strike": s, "total": 1e9} for s in range(95, 106)]
    base = {**initial, "ladder": ladder, "price": 100.2}
    monkeypatch.setattr(gw, "_load", lambda symbol: base)
    win.refresh()
    before = {s: _row_y(win, s) for s in (101, 102, 103)}
    trimmed = [b for b in ladder if b["strike"] != 99]
    upd = {**base, "ladder": trimmed,
           "ladder_as_of": stamp(gw._timestamp(initial["ladder_as_of"]) + 1)}
    monkeypatch.setattr(gw, "_load", lambda symbol: upd)
    win.refresh()
    assert {s: _row_y(win, s) for s in (101, 102, 103)} == before


def test_headings_live_outside_the_scrolling_canvas(window):
    win, _ = window
    heading_ids = list(win._head_items.values())
    assert heading_ids, "headings should be drawn"
    for item in heading_ids:
        assert win.head.type(item) == "text"
    assert not any(win.canvas.type(i) == "text" and
                   win.canvas.itemcget(i, "text") == "CALL/PUT"
                   for i in win.canvas.find_all())


def test_window_recentres_only_when_price_leaves_the_middle(window, monkeypatch):
    win, initial = window
    ladder = [{"strike": s, "total": 1e9} for s in range(90, 111)]
    base = {**initial, "ladder": ladder, "price": 100.2}
    monkeypatch.setattr(gw, "_load", lambda symbol: base)
    win.refresh()
    centre = win._win_center
    upd = {**base, "price": 101.5,
           "ladder_as_of": stamp(gw._timestamp(initial["ladder_as_of"]) + 1)}
    monkeypatch.setattr(gw, "_load", lambda symbol: upd)
    win.refresh()
    assert win._win_center == centre          # still inside the middle band
    far = {**base, "price": 106.0,
           "ladder_as_of": stamp(gw._timestamp(initial["ladder_as_of"]) + 2)}
    monkeypatch.setattr(gw, "_load", lambda symbol: far)
    win.refresh()
    assert win._win_center != centre          # price left the middle: recentre
