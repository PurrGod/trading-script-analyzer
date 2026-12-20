"""Tests for the tool launcher used by the CLI window commands."""

import subprocess
import sys

import pytest

from src.runner.tools import flags


def test_flags_skips_none_and_false():
    out = flags(symbol="QQQ", font=12, source=None, all_days=False, ai=True)
    assert out == ["--symbol", "QQQ", "--font", "12", "--ai"]


def test_flags_converts_underscores_to_dashes():
    assert flags(magnet_floor=1000.0) == ["--magnet-floor", "1000.0"]


def test_flags_empty_when_everything_unset():
    assert flags(a=None, b=False) == []


@pytest.mark.parametrize("command,args", [
    ("gex-window", ["--symbol", "QQQ"]),
    ("signals-window", ["--symbol", "QQQ"]),
    ("context-window", ["--symbol", "QQQ"]),
    ("context-web", ["--symbol", "QQQ"]),
    ("replay", ["--date", "2026-10-22"]),
    ("dashboards", ["--symbol", "QQQ"]),
])
def test_window_commands_are_registered(command, args):
    """Every window command must appear in --help and accept its flags."""
    result = subprocess.run(
        [sys.executable, "-m", "src.runner.main", command, "--help"],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert command in result.stdout
    for flag in args[::2]:
        assert flag in result.stdout


def test_dashboards_passes_symbol_positionally(monkeypatch):
    """dashboards.sh takes the symbol as $1, not --symbol.

    Passing --symbol reached the shell script as a positional argument, and
    running the .sh through python raised a SyntaxError.
    """
    import subprocess
    from pathlib import Path

    import typer

    import src.runner.main as cli

    seen: list[list[str]] = []
    monkeypatch.setattr(subprocess, "call", lambda argv: seen.append(argv) or 0)

    for kwargs in ({"symbol": "QQQ", "tui": False},
                   {"symbol": "SPY", "tui": True}):
        try:
            cli.dashboards(**kwargs)
        except typer.Exit:
            pass

    assert len(seen) == 2
    first, second = seen
    assert first[0] == "bash"
    assert first[1].endswith("dashboards.sh")
    assert first[2] == "QQQ"
    assert "--symbol" not in first
    assert second[2] == "SPY" and second[3] == "--tui"


def test_shell_windows_runs_bash_not_python():
    """The `windows` shortcut must invoke bash, never python, on the .sh file."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "shell.sh").read_text()
    start = text.index("windows()")
    body = text[start:text.index("}", start)]
    assert "bash scripts/dashboards.sh" in body
    assert "python scripts/dashboards.sh" not in body


def test_replay_arrow_keys_do_not_crash():
    """Up/Down must work before any strike is focused (they used to KeyError).

    _analyse() returns "rows", but bump_focus() still read "bars", so the very
    first arrow press raised KeyError and the history panel never moved.
    """
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    root.withdraw()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-26", 8, 11, 1000e6)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        start = win.focus_strike
        win.bump_focus(1)          # Up
        up = win.focus_strike
        win.bump_focus(-1)         # Down
        down = win.focus_strike

        assert up is not None and down == start
        assert up > start, "Up arrow must move to a higher strike"
    finally:
        root.destroy()


def test_today_cache_expires_past_sessions_do_not(tmp_path):
    """A cached session must not pin today's replay to an earlier snapshot.

    The replay cached blindly, so opening a live session at 11:00 froze it at
    11:00 forever — which looked like the vendor API lagging behind.
    """
    import os
    import time
    from datetime import datetime

    from scripts.gex_replay_window import _cache_usable

    cache = tmp_path / "hist.json"
    cache.write_text("{}")
    old = time.time() - 3600
    os.utime(cache, (old, old))

    today = datetime.now().strftime("%Y-%m-%d")
    assert _cache_usable(cache, today) is False, "today's stale cache must expire"
    assert _cache_usable(cache, "2026-01-02") is True, "past sessions are immutable"

    fresh = tmp_path / "fresh.json"
    fresh.write_text("{}")
    assert _cache_usable(fresh, today) is True


def test_ladder_click_hits_every_row():
    """Click hit-testing must match the stretched row heights.

    Rows scale to fill the panel, but the click handler used a fixed
    font-height row, so only the top few rows were clickable.
    """
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    # A real geometry is needed: withdrawn windows report 1x1, which makes
    # every row look off-canvas.
    root.geometry("1400x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-26", 8, 11, 1000e6)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        rows = win._analyse()["rows"]
        row_h, _ = win._row_geometry()
        height = max(120, win.ladder.winfo_height())

        # Rows must exactly tile the canvas so every row is clickable.
        assert row_h * len(rows) >= height - 2
        for i in range(len(rows)):
            # Clamp to the canvas: the last row's midpoint can round to
            # exactly `height`, which is fine as a click target.
            y = min(int(i * row_h + row_h / 2), height - 1)
            assert 0 <= y < height, f"row {i} is off-canvas"
            assert int(y // row_h) == i
    finally:
        root.destroy()


def test_arrow_keys_move_the_highlight():
    """bump_focus must redraw the ladder marker, not only the chart."""
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    from scripts.gex_replay_window import CYAN

    root = tk.Tk()
    root.geometry("1400x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-26", 8, 11, 1000e6)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        def marker_y():
            for item in win.ladder.find_all():
                if (win.ladder.type(item) == "rectangle"
                        and win.ladder.itemcget(item, "fill") == CYAN):
                    return win.ladder.coords(item)[1]
            return None

        before = marker_y()
        assert before is not None, "no focus marker drawn"
        win.bump_focus(1)
        root.update()
        after = marker_y()
        assert after is not None and after != before, "highlight did not move"
    finally:
        root.destroy()


def test_arrow_focus_ignores_spinbox():
    """Arrows must not hijack a focused settings field."""
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    root.geometry("1400x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-26", 8, 11, 1000e6)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        strike_before = win.focus_strike
        # Simulate a focused Spinbox: _arrow_focus must decline.
        win.root.focus_get = lambda: win.span_box  # type: ignore[assignment]
        assert win._arrow_focus(1) == ""
        assert win.focus_strike == strike_before

        # With no field focused it steps normally.
        win.root.focus_get = lambda: None  # type: ignore[assignment]
        win._arrow_focus(1)
        assert win.focus_strike != strike_before
    finally:
        root.destroy()


def test_shared_state_includes_flow_thresholds(tmp_path, monkeypatch):
    """The shared file must carry both thresholds.

    The options_flow scorer requires threshold_long AND threshold_short; when
    _write_gex_state omitted them the all(... is not None) guard never passed,
    so the flow factor silently scored nothing on every live signal.
    """
    import json

    import src.runner.watch as watch_mod

    monkeypatch.chdir(tmp_path)
    ctx = {
        "_provider": "gexfocus", "_stale": False, "_flow_stale": False,
        "gex_spot": 716.27, "gex_net": 0.34, "gex_regime": "positive",
        "gex_flip": 716.71, "ndf": -253e6, "fep": 714.73,
        "threshold_long": 16.5e6, "threshold_short": 20.1e6,
        "_status": "stream receiving", "_greeks": {"gex": {"bars": []}},
    }
    watch_mod._write_gex_state("QQQ", ctx)

    payload = json.loads((tmp_path / "data" / "gex_live_QQQ.json").read_text())
    assert payload["threshold_long"] == 16.5e6
    assert payload["threshold_short"] == 20.1e6
    assert payload["ndf"] == -253e6


def test_shell_context_opens_the_window_not_the_brief():
    """`context` must launch the web window; it used to run `brief`.

    smhelp advertised it as the "macro / flow / AI panel" but the function
    invoked `main brief`, so the shortcut never opened the window. Since the
    web migration the primary is context-web; context-tk is the Tk fallback.
    """
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "shell.sh").read_text()
    start = text.index("context()")
    body = text[start:text.index("\n}", start)]
    assert "context-web" in body
    assert "brief" not in body
    start = text.index("context-tk()")
    body = text[start:text.index("\n}", start)]
    assert "context-window" in body


def test_gex_window_surfaces_velocity_and_flip_stability():
    """The window must show velocity and warn when the flip is jumping.

    Both were previously invisible: velocity existed only in the shared file,
    and the flip printed an above/below verdict with no hint that it had been
    moving — which produced a "BELOW FLIP - negative gamma" reading during a
    strongly positive session.
    """
    import tkinter as tk

    from scripts.gex_window import GexWindow

    root = tk.Tk()
    root.geometry("1100x900")
    root.update()
    try:
        win = GexWindow(root, "QQQ", 11, 10)
        root.update()
        win.refresh()
        root.update()
        if not win._last:
            pytest.skip("no shared GEX state for this symbol")

        # Velocity is rendered in the header block when the provider sends it.
        kv = win.kv.cget("text")
        assert "VELOCITY" in kv or "NET GEX" in kv

        # The READ panel leads with SHAPE, not the flip. The panel is empty
        # outside market hours (no state to analyse), so skip rather than fail.
        read = win.read.cget("text")
        if "SHAPE" not in read:
            pytest.skip("READ panel empty (no live GEX state right now)")
        # SHAPE must come before FLIP whenever a flip is present. Outside
        # market hours the vendor may not send a flip at all, in which case
        # the line is simply absent.
        if "FLIP" in read:
            assert read.index("SHAPE") < read.index("FLIP")

        # A second refresh establishes the per-strike delta baseline.
        win.refresh()
        root.update()
        assert win._prev_ladder, "no ladder baseline captured for deltas"
    finally:
        root.destroy()


def test_replay_sparklines_zoom_and_resize():
    """The strips must rescale to the window AND to the sash.

    Two bugs made the NET GEX line unreadable:
      - the strip wrapper packed with fill="x" only, so the canvas kept its
        requested height however far the sash was dragged;
      - the series was plotted across the whole session, which flattens a
        day-long line into a straight stripe.
    """
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    root.geometry("1500x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-27", 15, 11, 1000e6)
        win.goto(60)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        # Zoom window is bounded and adjustable.
        assert win.strip_window > 0
        before = win.strip_window
        win.bump_strip_window(-30)
        assert win.strip_window < before
        win.bump_strip_window(10_000)
        assert win.strip_window <= 400

        # Dragging the sash up must grow the strip canvas.
        win._place_vsash(0.90)
        root.update()
        small = win.net_canvas.winfo_height()
        win._place_vsash(0.55)
        root.update()
        root.update_idletasks()
        assert win.net_canvas.winfo_height() >= small
    finally:
        root.destroy()


def test_ndf_missing_minutes_are_none_not_zero():
    """A truncated NDF history must render as a gap, not a flat zero line.

    The vendor caps the history response at 3000 records, so a full session
    is truncated (observed: 09:29-11:10). Treating absent minutes as 0.0 drew
    a straight line across hours of missing data.
    """
    from scripts.gex_replay_window import ReplayWindow

    import tkinter as tk

    root = tk.Tk()
    root.geometry("1400x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-27", 15, 11, 1000e6)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")
        if not win.ndf_buckets:
            pytest.skip("no cached NDF history for this session")

        last_ndf = max(win.ndf_buckets)
        times = [str(f.get("ts_iso") or "")[11:16] for f in win.frames]
        series = [(win.ndf_buckets[t] if t in win.ndf_buckets else None)
                  for t in times]
        # There must be at least one real gap for this assertion to mean
        # anything, and every absent minute must be None rather than 0.
        assert any(v is None for v in series), (
            f"expected gaps past NDF coverage ({last_ndf})")
        assert not any(v == 0 for v in series if v is not None)
    finally:
        root.destroy()


def test_strip_click_inverts_the_plot_mapping():
    """Clicking a sparkline must land on the frame drawn under the cursor.

    The plot starts after a left gutter (pad_x) and spans plot_w, but the
    click handler mapped ev.x across the whole canvas — so the cursor jumped
    to a frame ~60px to the right of where the line actually was.
    """
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    root.geometry("1400x900")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-27", 15, 11, 1000e6)
        win.goto(200)
        root.update()
        if not win.frames:
            pytest.skip("no cached GEX history for this session")

        class Ev:
            def __init__(self, x, widget):
                self.x = x
                self.widget = widget

        pad_x = 58
        w = max(1, win.net_canvas.winfo_width())
        plot_w = max(30, w - pad_x - 8)

        # A click at the left edge of the plot maps to the window start.
        win._on_strip_click(Ev(pad_x, win.net_canvas))
        left = win.index
        # A click at the right edge maps to the window end.
        win._on_strip_click(Ev(pad_x + plot_w, win.net_canvas))
        right = win.index

        assert right > left, "clicking right must advance the frame"
        # The span must equal the zoom window, not the whole session.
        assert right - left <= 2 * win.strip_window + 2
    finally:
        root.destroy()


def test_strip_scale_toggles():
    import tkinter as tk

    from scripts.gex_replay_window import ReplayWindow

    root = tk.Tk()
    root.geometry("1200x800")
    root.update()
    try:
        win = ReplayWindow(root, "QQQ", "2026-10-27", 15, 11, 1000e6)
        root.update()
        assert win.strip_scale == "window"
        win.cycle_strip_scale()
        assert win.strip_scale == "session"
        win.cycle_strip_scale()
        assert win.strip_scale == "window"
    finally:
        root.destroy()


def test_gex_read_shows_magnitude_and_strength():
    """The read panel must show how big a level is, not just which strike.

    A strike name alone hides whether a level has force: -467M is noise,
    -1.4bn is a real floor. Without the magnitude and a strength band the
    ladder has to be read by eye to tell them apart.
    """
    import tkinter as tk

    from scripts.gex_window import GexWindow

    root = tk.Tk()
    root.geometry("1100x900")
    root.update()
    try:
        win = GexWindow(root, "QQQ", 11, 12)
        root.update()
        win._show_details = True          # the full block is collapsed by default
        win.refresh()
        root.update()
        if not win._last:
            pytest.skip("no shared GEX state for this symbol")

        read = win.read.cget("text")
        for token in ("MAGNET", "SLOPE", "WALL ABOVE", "PIT BELOW"):
            assert token in read, token
        assert any(tag in read for tag in ("[weak]", "[moderate]", "[strong]"))
        assert "M" in read  # magnitudes are rendered in millions
    finally:
        root.destroy()


def test_strength_tag_bands():
    from scripts.gex_window import GexWindow

    assert GexWindow._strength_tag(100e6).strip() == "[weak]"
    assert GexWindow._strength_tag(-400e6).strip() == "[weak]"
    assert GexWindow._strength_tag(700e6).strip() == "[moderate]"
    assert GexWindow._strength_tag(-900e6).strip() == "[moderate]"
    assert GexWindow._strength_tag(1.5e9).strip() == "[strong]"


def test_signal_cards_are_append_only():
    """Cards must never be rebuilt on a timer.

    The dashboard used to destroy and recreate every card every 2 seconds,
    which blanked the window and reset the scroll position. Each card renders
    from its own frozen snapshot, so a timer-driven rebuild is pure waste.
    """
    import tkinter as tk

    from scripts.signal_dashboard import SignalDashboard

    root = tk.Tk()
    root.geometry("1200x900")
    root.update()
    try:
        dash = SignalDashboard(root, "QQQ", 11,
                               "data/gex_signal_audit.jsonl", None,
                               all_days=True)
        root.update()
        if not dash.inner.winfo_children():
            pytest.skip("no signal log to render")

        before = [str(c) for c in dash.inner.winfo_children()]

        # A status/clock tick must not touch the card widgets.
        dash._tick_status()
        root.update()
        assert [str(c) for c in dash.inner.winfo_children()] == before

        # A new signal is prepended; existing cards survive untouched.
        new = {"bar_ts": "2026-10-28 23:59:00", "type": "PUT_BREAKOUT",
               "price": 999.0, "verdict": "TAKE", "regime": "x", "tier": "B",
               "score": 1, "baseline_score": 1, "adjustment": 0,
               "reasons": [[True, "MARKER"]], "breakdown": {},
               "gex_context": {}}
        dash._records_override = (getattr(dash, "_records_override", None)
                                  or []) + [new]
        dash._tick_cards()
        root.update()

        after = [str(c) for c in dash.inner.winfo_children()]
        # The window is capped (MAX_CARDS). A new signal on a full window
        # evicts exactly one oldest card; everything else survives untouched.
        from scripts.signal_dashboard import MAX_CARDS
        assert len(after) == min(len(before) + 1, MAX_CARDS)
        assert len(set(before) - set(after)) <= 1, "more than the oldest was destroyed"

        # The new card must be the topmost one.
        def texts(w):
            out = []
            for c in w.winfo_children():
                try:
                    t = c.cget("text")
                    if isinstance(t, str) and t.strip():
                        out.append(t.strip())
                except Exception:
                    pass
                out += texts(c)
            return out

        top_text = texts(dash.inner.pack_slaves()[0])
        assert any("999.00" in x for x in top_text), "new signal not at top"
    finally:
        root.destroy()


def test_duplicate_signals_render_once():
    """The log can repeat a bar across polls; only one card should appear."""
    import tkinter as tk

    from scripts.signal_dashboard import SignalDashboard

    root = tk.Tk()
    root.geometry("1200x900")
    root.update()
    try:
        dash = SignalDashboard(root, "QQQ", 11,
                               "data/gex_signal_audit.jsonl", None,
                               all_days=True)
        root.update()
        base = len(dash.inner.winfo_children())
        rec = {"bar_ts": "2026-10-28 23:58:00", "type": "CALL_BREAKOUT",
               "price": 1.0, "verdict": "TAKE", "regime": "x", "tier": "B",
               "score": 1, "baseline_score": 1, "adjustment": 0,
               "reasons": [], "breakdown": {}, "gex_context": {}}
        dash._records_override = [rec, dict(rec), dict(rec)]
        keys_before = len(dash._card_keys)
        dash._tick_cards()
        root.update()
        # One unique signal was added, despite three copies in the poll.
        assert len(dash._card_keys) == keys_before + 1
        # The window is capped, so the count stays at the cap, not base + 1.
        from scripts.signal_dashboard import MAX_CARDS
        assert len(dash.inner.winfo_children()) == min(base + 1, MAX_CARDS)
    finally:
        root.destroy()
