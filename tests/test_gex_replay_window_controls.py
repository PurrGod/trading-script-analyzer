"""Replay must preserve data gaps and stop immediately without timer/key backlogs."""

from datetime import datetime, timedelta

import pytest

from scripts import gex_replay_window as replay


def records():
    start = datetime.fromisoformat("2026-10-30T06:33:58-07:00")
    result = [{"ts": (start+timedelta(seconds=i*5)).isoformat(),
               "price": None, "net_gex": None, "ladder": [], "ndf": None} for i in range(2)]
    for i in range(80):
        result.append({"ts": (start+timedelta(seconds=20+i*5)).isoformat(),
                       "price": 695.54 if i % 2 else 683.47,
                       "net_gex": -5., "ndf": -100e6,
                       "ladder": [{"strike": float(s), "total": (s-691)*1e8}
                                  for s in range(680, 705)]})
    return result


def test_centre_excludes_null_zero_and_nonfinite_spots():
    frames = [{"spot": v} for v in (None, 0., float("nan"), 683.47, 698.54)]
    assert replay.session_centre(frames) == pytest.approx(691.005)
    assert replay.session_centre([{"spot": None, "bars": [{"strike": 695.}]}]) == 695.
    assert replay.session_centre([{"spot": None}]) is None


def test_ndf_buckets_and_frame_times_use_the_same_et_clock():
    rows = [{"ts": "2026-10-30T06:34:00-07:00", "ndf": -100e6},
            {"ts": "2026-10-30T13:34:20Z", "ndf": 0.},
            {"ts": "2026-10-30T06:35:00-07:00", "ndf": None}]
    assert replay.ndf_by_minute(rows) == {"09:34": -50e6}
    assert replay._et_hhmm(rows[0]["ts"]) == "09:34"


@pytest.fixture
def window(monkeypatch):
    import tkinter as tk

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    monkeypatch.setattr(replay, "fetch_sessions", lambda symbol: ["2026-10-30"])
    monkeypatch.setattr(replay, "fetch_archive", lambda symbol, date: records())
    monkeypatch.setattr(replay, "fetch_gex", lambda *args: pytest.fail("Unexpected API request"))
    win = replay.ReplayWindow(root, "QQQ", "2026-10-30", 20, 11, 1e9)
    root.update()
    yield win
    root.destroy()


def test_load_starts_at_first_valid_frame_without_deleting_gaps(window):
    win = window
    assert len(win.frames) == 82 and win.index == 2
    assert 680 < win.centre < 700
    assert min(win._visible_strikes()) > 650
    assert win._net_series[:2] == [None, None]
    assert win._frame_times[0] == "09:33"
    win.goto(0)
    win.redraw()
    assert "spot unavailable" == win.hdr_spot.cget("text")
    assert "unavailable" in win.hdr_net.cget("text")
    assert "0.00" not in win.hdr_spot.cget("text")


def test_pause_cancels_owned_timer_and_restart_cannot_duplicate_playback(window):
    win = window
    for _ in range(3):
        win.toggle_play()
        job = win._play_job
        assert job is not None and win.playing
        win.pause()
        assert not win.playing and win._play_job is None
        assert job not in win.root.tk.call("after", "info")
    win.toggle_play()
    scheduled = [str(win.root.tk.call("after", "info", job))
                 for job in win.root.tk.call("after", "info")]
    assert sum("_tick" in entry for entry in scheduled) == 1
    win.key_pause()
    assert not win.playing and not win._following


def test_manual_seek_stops_play_follow_and_never_restarts_follow_at_end(window):
    win = window
    win.toggle_play()
    win._following = True
    win.move(5)
    assert not win.playing and not win._following and win._play_job is None
    win.goto(len(win.frames)-1)
    assert not win._following


def test_key_repeat_is_throttled_and_render_is_coalesced(window, monkeypatch):
    win = window
    clock = [100.]
    monkeypatch.setattr(replay.time, "monotonic", lambda: clock[0])
    first = win.index
    for _ in range(1000):
        assert win.key_move(5) == "break"
    assert win.index == first+5
    job = win._redraw_job
    assert job is not None and not win.playing
    clock[0] += .1
    win.key_move(5)
    assert win.index == first+10 and win._redraw_job == job


def test_shift_arrow_intercepts_slider_default_binding(window):
    win = window
    assert win.slider.bindtags()[0] == win._nav_tag
    if not win.slider.winfo_viewable():
        pytest.skip("Window manager kept the test window minimized; key delivery unavailable")
    win.slider.focus_force()
    win.root.update()
    if win.root.focus_get() is not win.slider:
        pytest.skip("Window manager did not grant keyboard focus")
    before = win.index
    win.slider.event_generate("<Shift-Right>")
    win.root.update()
    assert win.index == before+5 and not win.playing


def test_strike_history_is_cached_and_missing_startup_values_stay_gaps(window):
    win = window
    strike = win.focus_strike
    series = win._strike_series[strike]
    assert series[:2] == [None, None]

    class NoRescan(list):
        def __iter__(self):
            raise AssertionError("Unnecessary full-session strike rescan")

    for i, frame in enumerate(win.frames):
        if i != win.index:
            frame["bars"] = NoRescan(frame["bars"])
    win.draw_history()
    assert win._strike_series[strike] is series


def test_reloading_date_cancels_old_play_and_live_jobs(window):
    win = window
    win.toggle_play()
    old = win._play_job
    win._live_job = win.root.after(10000, lambda: None)
    live = win._live_job
    win.load_date("2026-10-30")
    jobs = win.root.tk.call("after", "info")
    assert old not in jobs and live not in jobs
    assert not win.playing and win._live_job is None
