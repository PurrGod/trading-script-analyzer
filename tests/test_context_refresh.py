"""Fast news/AI scheduling must not wait for slow market/calendar fetches."""

import json
from concurrent.futures import Future
from datetime import UTC, datetime

import pytest

from src.data.context_refresh import ContextRefresh


class ManualExecutor:
    def __init__(self):
        self.calls = []
        self.closed = False

    def submit(self, fn, *args):
        future = Future()
        self.calls.append((future, fn, args))
        return future

    def shutdown(self, **kwargs):
        self.closed = True


def setup_controller():
    clock = [0.]
    executor = ManualExecutor()
    controller = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                                headlines=lambda: {}, summarize=lambda ctx: "read",
                                clock=lambda: clock[0], executor=executor)
    controller.tick()
    return controller, clock, executor


def finish(controller, name, value):
    controller.pending[name][0].set_result(value)
    controller.tick()


def headline(title="Anthropic announces product"):
    return {"title": title, "published": datetime.now(UTC).isoformat(), "source": "Test"}


def test_headlines_and_ai_publish_while_market_is_still_pending():
    c, _, ex = setup_controller()
    finish(c, "headlines", {"headlines": [headline()]})
    assert c.data["headlines"][0]["title"].startswith("Anthropic")
    assert "market" in c.pending and "calendar" in c.pending
    assert "ai" in c.pending
    # AI receives a deep snapshot, not a mutable reference to later updates.
    captured = ex.calls[-1][2][0]
    c.data["headlines"][0]["title"] = "changed"
    assert captured["headlines"][0]["title"] != "changed"
    finish(c, "ai", "A market and news read")
    assert c.ai_text == "A market and news read"
    assert c.ai_captured_at


def test_independent_intervals_and_no_overlap_even_on_manual_refresh():
    c, clock, ex = setup_controller()
    original = c.pending.copy()
    c.tick(force=True)
    assert len(ex.calls) == 3
    finish(c, "headlines", {"headlines": []})
    finish(c, "market", {"macro": {"VIX": {"chg_pct": 1.}}})
    finish(c, "calendar", [])
    clock[0] = 19
    c.tick()
    assert "headlines" not in c.pending and "market" not in c.pending
    clock[0] = 20
    c.tick()
    assert "headlines" in c.pending and "market" not in c.pending
    assert c.pending["headlines"][0] is not original["headlines"][0]
    clock[0] = 60
    c.tick()
    assert "market" in c.pending and "calendar" not in c.pending
    clock[0] = 300
    c.tick()
    assert "calendar" in c.pending


def test_ai_not_every_third_news_cycle_and_keeps_prior_read_on_failure():
    c, clock, _ = setup_controller()
    finish(c, "headlines", {"headlines": [headline()]})
    finish(c, "ai", "First read")
    captured = c.ai_captured_at
    clock[0] = 180
    c.tick()
    finish(c, "headlines", {"headlines": [headline("New semiconductor announcement")]})
    assert "ai" in c.pending  # next news cycle, not third cycle
    finish(c, "ai", None)
    assert c.ai_text == "First read" and c.ai_captured_at == captured
    assert c.ai_error
    assert "ai" not in c.pending  # retries have a floor, no busy loop


def test_total_rss_failure_retains_prior_headlines_and_records_coverage():
    c, clock, _ = setup_controller()
    finish(c, "headlines", {"headlines": [headline()]})
    clock[0] = 20
    c.tick()
    failure = {"successful_sources": [], "failed_sources": {"CNBC": "HTTP 403"}}
    finish(c, "headlines", {"headlines": [], "news_status": failure})
    assert c.data["headlines"][0]["title"].startswith("Anthropic")
    assert c.data["news_status"] == failure
    assert "headlines" in c.data["source_errors"]


def test_new_to_feed_is_not_assigned_to_first_batch():
    c, clock, _ = setup_controller()
    old = headline()
    finish(c, "headlines", {"headlines": [old]})
    assert not c.data["headlines"][0]["new_to_feed"]
    clock[0] = 20
    c.tick()
    finish(c, "headlines", {"headlines": [headline("Different story"), old]})
    assert c.data["headlines"][0]["new_to_feed"]
    assert not c.data["headlines"][1]["new_to_feed"]


def test_close_does_not_schedule_more_work():
    c, _, ex = setup_controller()
    c.close()
    count = len(ex.calls)
    c.tick(force=True)
    assert ex.closed and len(ex.calls) == count


def test_context_window_one_main_thread_timer_and_fast_default(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, True)
        for _ in range(3):
            win._kick(force=True)
        root.update_idletasks()  # flush one-shot scrollregion idle jobs
        while win._scrollregion_job is not None:
            root.update_idletasks()
        if win._geom_job is not None:  # drain the debounced geometry pass
            root.after_cancel(win._geom_job)
            win._geom_job = None
        assert len(root.tk.call("after", "info")) == 1
        assert win.interval == 20
        # market/headlines/calendar/levels/prices, no duplicates
        assert len(ex.calls) == 5
        win._controller.pending["headlines"][0].set_result({"headlines": [headline()]})
        win._kick()
        assert win._data["headlines"]
        assert win.ai_model
    finally:
        root.destroy()
    assert ex.closed


# ── prices job + move/news correlation ────────────────────────────────────


def _session_bars():
    """Flat open, a sharp slide, then flat (5m bars ending at the current
    5-minute boundary, ET). Relative to now so the pool's age prune never
    expires the test catalyst."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("America/New_York")).replace(second=0, microsecond=0)
    now -= timedelta(minutes=now.minute % 5)
    t0 = now - timedelta(minutes=5 * 19)
    closes = [100.0] * 10 + [99.0, 97.5, 96.0, 95.0] + [95.0] * 6
    return [[(t0 + timedelta(minutes=5 * i)).isoformat(), c, c + 0.1, c - 0.1, c]
            for i, c in enumerate(closes)]


def _prices_payload():
    return {"bars": {"QQQ": _session_bars()}, "session": "today"}


def _near_headline():
    # Published mid-slide: inside the move's +/-15 min correlation window.
    return {"title": "Nvidia catalyst", "source": "Test",
            "published": _session_bars()[11][0]}


def test_prices_job_has_a_sixty_second_floor():
    clock = [0.]
    ex = ManualExecutor()
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                       headlines=lambda: {}, prices=_prices_payload,
                       clock=lambda: clock[0], executor=ex)
    c.tick()
    assert "prices" in c.pending
    finish(c, "prices", _prices_payload())
    assert c.data["prices"]["bars"]["QQQ"]
    clock[0] = 59
    c.tick()
    assert "prices" not in c.pending
    clock[0] = 60
    c.tick()
    assert "prices" in c.pending
    c.close()


def test_move_news_computed_when_prices_and_headlines_meet():
    c, _, _ = setup_controller_with_prices()
    finish(c, "headlines", {"headlines": [_near_headline()]})
    assert "move_news" not in c.data  # no prices yet
    finish(c, "prices", _prices_payload())
    moves = c.data["move_news"]
    assert moves and moves[0]["symbol"] == "QQQ"
    assert moves[0]["direction"] == "down"
    assert moves[0]["headlines"][0]["title"] == "Nvidia catalyst"
    c.close()


def test_pool_keeps_catalyst_pairable_after_it_leaves_the_display_list():
    c, clock, _ = setup_controller_with_prices()
    catalyst = _near_headline()
    finish(c, "headlines", {"headlines": [catalyst]})
    finish(c, "prices", _prices_payload())
    assert c.data["move_news"][0]["headlines"][0]["title"] == "Nvidia catalyst"
    # Next poll: the catalyst aged out of the ranked display list, but the
    # wider pool still carries it, so the move keeps its coincidence.
    clock[0] = 20
    c.tick()
    newer = {"title": "Fresh unrelated story", "source": "Test",
             "published": datetime.now(UTC).isoformat()}
    finish(c, "headlines", {"headlines": [newer], "headline_pool": [newer, catalyst]})
    assert c.data["headlines"][0]["title"] == "Fresh unrelated story"
    assert c.data["move_news"][0]["headlines"][0]["title"] == "Nvidia catalyst"
    c.close()


def test_new_move_lands_in_the_ai_snapshot_but_does_not_jump_the_cadence():
    c, clock, ex = setup_controller_with_prices()
    # Prices first, then headlines: the AI snapshot must include move_news.
    finish(c, "prices", _prices_payload())
    finish(c, "headlines", {"headlines": [_near_headline()]})
    assert "ai" in c.pending
    finish(c, "ai", "First read")
    assert c.ai_text == "First read"
    clock[0] = 100
    c.tick()
    assert "ai" not in c.pending                      # inside the cadence
    # A refreshed price series with a new sharp move changes move_news, but the
    # read now runs on the steady cadence — a move must NOT jump it.
    from datetime import timedelta

    extended = _prices_payload()
    last_ts = extended["bars"]["QQQ"][-1][0]
    next_ts = (datetime.fromisoformat(last_ts) + timedelta(minutes=5)).isoformat()
    extended["bars"]["QQQ"] += [[next_ts, 95.0, 95.1, 90.0, 90.5]]
    clock[0] = 160
    c.tick()
    finish(c, "prices", extended)
    assert "ai" not in c.pending
    # The steady cadence does fire, and the snapshot carries the fresh move.
    clock[0] = 180
    c.tick()
    assert "ai" in c.pending
    assert ex.calls[-1][2][0]["move_news"]
    c.close()


def setup_controller_with_prices():
    clock = [0.]
    executor = ManualExecutor()
    controller = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                                headlines=lambda: {}, summarize=lambda ctx: "read",
                                prices=_prices_payload,
                                clock=lambda: clock[0], executor=executor)
    controller.tick()
    return controller, clock, executor


def test_window_renders_moves_section(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))

    def label_texts(widget):
        texts = []
        for child in widget.winfo_children():
            if isinstance(child, tk.Label):
                texts.append(child.cget("text"))
            texts.extend(label_texts(child))
        return texts

    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        win._controller.pending["headlines"][0].set_result(
            {"headlines": [_near_headline()]})
        win._controller.pending["prices"][0].set_result(_prices_payload())
        win._kick()
        assert win._data["move_news"]
        texts = label_texts(win.inner)
        assert any("MOVES ↔ NEWS" in t for t in texts)
        assert any("Nvidia catalyst" in t for t in texts)
        assert any("timing coincidence" in t for t in texts)
    finally:
        root.destroy()
    assert ex.closed


# ── model judge: impact ranking, material-only AI triggers, scroll fix ───


def _judge_controller():
    clock = [0.]
    ex = ManualExecutor()
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                       headlines=lambda: {}, summarize=lambda ctx: "read",
                       judge=lambda items: {}, clock=lambda: clock[0], executor=ex)
    c.tick()
    return c, clock, ex


def _story(title, rank=0.1):
    return {"title": title, "source": "Test", "rank_score": rank,
            "published": datetime.now(UTC).isoformat()}


def test_judge_ranks_filters_and_rereads_on_cadence():
    c, clock, _ = _judge_controller()
    big = _story("NSA network outage", rank=0.1)
    small = _story("Tiny company PR", rank=9.0)
    finish(c, "headlines", {"headlines": [small, big]})
    assert "judge" in c.pending
    assert "ai" in c.pending  # legacy key before any judgment lands
    finish(c, "ai", "first")
    finish(c, "judge", {
        "nsa network outage": {"impact": "medium", "affects": ["QQQ"], "why": "w"},
        "tiny company pr": {"impact": "none", "affects": [], "why": "w"}})
    # Judged 'none' leaves the display; high impact outranks recency score.
    assert [h["title"] for h in c.data["headlines"]] == ["NSA network outage"]
    assert c.data["headlines"][0]["why"] == "w"
    # The read runs on its steady cadence, independent of input churn: nothing
    # fires before the interval, and it fires at the interval regardless.
    clock[0] = 179
    c.tick()
    assert "ai" not in c.pending
    clock[0] = 180
    c.tick()
    assert "ai" in c.pending
    finish(c, "ai", "second")
    clock[0] = 359
    c.tick()
    assert "ai" not in c.pending
    clock[0] = 360
    c.tick()
    assert "ai" in c.pending
    c.close()


def test_empty_judge_result_does_not_busy_loop():
    c, clock, ex = _judge_controller()
    finish(c, "headlines", {"headlines": [_story("Story")]})
    assert "judge" in c.pending
    finish(c, "judge", {})  # model down / no key
    calls = len(ex.calls)
    for t in (1, 2, 3, 10, 19):
        clock[0] = t
        c.tick()
    assert "judge" not in c.pending  # cooldown holds below one interval
    assert len(ex.calls) == calls
    clock[0] = 20
    c.tick()
    assert "judge" in c.pending  # retried after the interval
    c.close()


def test_ai_read_runs_on_its_steady_cadence():
    c, clock, _ = _judge_controller()
    finish(c, "headlines", {"headlines": [_story("NSA network outage")]})
    finish(c, "ai", "legacy read")  # in-flight read completes first
    finish(c, "judge", {"nsa network outage": {"impact": "medium", "affects": ["QQQ"],
                                               "why": "w"}})
    clock[0] = 179
    c.tick()
    assert "ai" not in c.pending  # inside the interval
    clock[0] = 180
    c.tick()
    assert "ai" in c.pending  # the steady cadence fires, not input churn
    finish(c, "ai", "read")
    clock[0] = 359
    c.tick()
    assert "ai" not in c.pending  # interval measured from the last read
    clock[0] = 360
    c.tick()
    assert "ai" in c.pending
    c.close()


def test_sash_positions_persist_and_model_in_header(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))

    def label_texts(widget):
        texts = []
        for child in widget.winfo_children():
            if isinstance(child, tk.Label):
                texts.append(child.cget("text"))
            texts.extend(label_texts(child))
        return texts

    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, True)
        win._controller.ai_history = [
            {"captured_at": "2026-11-17T16:00:00+00:00", "text": "READ TEXT"}]
        bars = [[f"10:{i:02d}", 100.0, 101.0, 99.0, 100.0] for i in range(30)]
        win._data = {"headlines": [headline("Story")], "news_status": {},
                     "sr": {"levels": [{"price": 100.0, "kind": "pivot",
                                        "source": "gamma"}],
                            "spot": 100.0, "atr_5m": 1.0, "chart_bars": bars,
                            "symbol": "QQQ", "chart_session": "2026-11-17"}}
        win._render()
        root.update()
        # Model name lives in the header bar, not inside the READ pane.
        assert win.ai_model in win.header.cget("text")
        assert not any(win.ai_model in t for t in label_texts(win.inner))
        # Drag the pair sash to 70%, release, rebuild: fraction persists.
        w = win._pair_pane.winfo_width()
        assert w > 100
        win._pair_pane.sash_place(0, int(w * 0.7), 0)
        root.update()
        win._sash_release(win._pair_pane, "_pair_frac")(None)
        root.update()
        win._apply_geometry()  # drain the 60ms debounce deterministically
        assert abs(win._pair_frac - 0.7) < 0.05
        win._render()
        root.update()
        win._apply_geometry()
        x = win._pair_pane.sash_coord(0)[0]
        assert abs(x / win._pair_pane.winfo_width() - 0.7) < 0.05
        # Taller window -> taller headline pane (responsive, not fixed).
        h0 = win._hl_canvas.winfo_height()
        root.geometry("980x900")
        root.update()
        win._apply_geometry()
        root.update()
        assert win._hl_canvas.winfo_height() > h0
    finally:
        root.destroy()
    assert ex.closed


def test_state_sink_logs_material_changes_and_heartbeat_only():
    clock = [0.]
    ex = ManualExecutor()
    logged = []
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                       headlines=lambda: {}, summarize=lambda ctx: "read",
                       judge=lambda items: {}, state_sink=logged.append,
                       clock=lambda: clock[0], executor=ex)
    c.tick()
    finish(c, "headlines", {"headlines": [_story("NSA network outage")]})
    assert len(logged) == 1  # first state lands
    finish(c, "judge", {"nsa network outage": {"impact": "high", "affects": ["QQQ"],
                                               "why": "w"}})
    assert len(logged) == 2  # material judgment changed the state
    finish(c, "ai", "the read")
    assert len(logged) == 3  # new AI read
    assert logged[-1]["ai_text"] == "the read"
    assert logged[-1]["headlines"][0]["impact"] == "high"
    # Unchanged polls do not log.
    for t in (20, 40, 60):
        clock[0] = t
        c.tick()
        finish(c, "headlines", {"headlines": [_story("NSA network outage")]})
    assert len(logged) == 3
    clock[0] = 400
    c.tick()
    finish(c, "headlines", {"headlines": [_story("NSA network outage")]})
    assert len(logged) == 4  # slow heartbeat
    c.close()


def test_drag_guard_defers_render_and_scrollbars_autohide(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    root.update()
    if not root.winfo_ismapped():
        root.destroy()
        pytest.skip("Tk toplevel does not map here (headless, no window manager)")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        renders = []
        monkeypatch.setattr(win, "_render", lambda: renders.append(1))
        win._dragging = True
        win._controller.pending["headlines"][0].set_result(
            {"headlines": [headline()]})
        win._kick()
        assert renders == []  # no rebuild mid-drag
        win._kick(force=True)  # still dragging: resubmit without rendering
        win._dragging = False
        win._controller.pending["headlines"][0].set_result(
            {"headlines": [headline("Another story")]})
        win._kick()
        assert renders == [1]
        # Scrollbar hidden at rest, shown on activity, hidden again after.
        assert not win.scroll.winfo_ismapped()
        win._flash_sb(win.scroll)
        root.update()
        assert win.scroll.winfo_ismapped()
        win._hide_sb(win.scroll)
        root.update()
        assert not win.scroll.winfo_ismapped()
    finally:
        root.destroy()
    assert ex.closed


def test_sash_release_captures_new_position_and_refresh_keeps_it(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        win._data = {"headlines": [headline()], "news_status": {}}
        win._render()
        root.update()
        pane = win._pair_pane
        w = pane.winfo_width()
        assert w > 100
        # Tk applies the sash move on release; our capture must read the NEW
        # position (idle), not the pre-drag one, and refresh must not reset it.
        pane.sash_place(0, int(w * 0.65), 0)
        win._sash_release(pane, "_pair_frac")(None)
        root.update()
        assert abs(win._pair_frac - 0.65) < 0.05
        win._kick(force=True)
        root.update()
        win._apply_geometry()
        root.update()
        x = pane.sash_coord(0)[0]
        assert abs(x / pane.winfo_width() - 0.65) < 0.05
    finally:
        root.destroy()
    assert ex.closed


def test_refresh_updates_in_place_without_rebuild(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        win._data = {"headlines": [headline("First story")], "news_status": {}}
        win._render()
        root.update()
        pane = win._pair_pane
        block = win._w["hl"][0][0]
        title_lbl = win._w["hl"][0][2]
        assert title_lbl.cget("text") == "First story"
        win._data = {"headlines": [headline("Second story")], "news_status": {}}
        win._render()
        root.update()
        # Same widgets, new text: no destroy/recreate, no flicker.
        assert win._pair_pane is pane
        assert win._w["hl"][0][0] is block
        assert win._w["hl"][0][2].cget("text") == "Second story"
        assert win._skeleton is True
    finally:
        root.destroy()
    assert ex.closed


def test_render_preserves_scroll_position(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        root.geometry("980x620")  # after ctor: it sets its own default geometry
        root.update()  # realize width so footer wraplength is stable
        win._data = {"headlines": [headline(f"Story number {i}") for i in range(20)],
                     "news_status": {},
                     "macro": {"ES": {"chg_pct": -0.5}, "VIX": {"chg_pct": 5.0}},
                     "events": [{"date": "2026-11-17", "time": "14:00 ET",
                                 "name": f"Event {i}", "impact": "high"}
                                for i in range(6)]}
        win._render()
        root.update()
        win._apply_geometry()
        root.update()
        win.canvas.yview_moveto(1.0)
        root.update()
        before = win.canvas.yview()[0]
        assert before > 0.1  # content is taller than the viewport
        win._render()
        root.update()
        win._apply_geometry()
        root.update()
        after = win.canvas.yview()[0]
        assert abs(after - before) < 0.05  # no jump on refresh
    finally:
        root.destroy()
    assert ex.closed


def test_read_history_browser_and_inner_headline_scroll(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))

    def label_texts(widget):
        texts = []
        for child in widget.winfo_children():
            if isinstance(child, tk.Label):
                texts.append(child.cget("text"))
            texts.extend(label_texts(child))
        return texts

    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, True)
        win._controller.ai_history = [
            {"captured_at": "2026-11-17T15:00:00+00:00", "text": "OLDER READ"},
            {"captured_at": "2026-11-17T16:00:00+00:00", "text": "NEWEST READ"},
        ]
        win._data = {"headlines": [headline(f"Story number {i}") for i in range(20)],
                     "news_status": {}}
        win._render()
        root.update()
        texts = label_texts(win.inner)
        assert any("NEWEST READ" in t for t in texts)
        # Headlines pane scrolls independently of the window.
        assert win._hl_canvas is not None
        assert win._hl_canvas in win._inner_canvases
        win._hl_canvas.yview_moveto(1.0)
        root.update()
        assert win._hl_canvas.yview()[0] > 0.1
        # Step back through history, then return to live.
        win._step_read(-1)
        root.update()
        texts = label_texts(win.inner)
        assert any("OLDER READ" in t for t in texts)
        assert any("HISTORY" in t for t in texts)
        win._step_read(-1)  # clamps at oldest
        assert win._read_sel == "2026-11-17T15:00:00+00:00"
        win._read_live()
        root.update()
        texts = label_texts(win.inner)
        assert any("NEWEST READ" in t for t in texts)
        assert win._read_sel is None
        # Inner scroll position survives a rebuild.
        win._apply_geometry()
        root.update()
        win._hl_canvas.yview_moveto(1.0)
        root.update()
        frac = win._hl_canvas.yview()[0]
        win._render()
        root.update()
        win._apply_geometry()
        root.update()
        assert abs(win._hl_canvas.yview()[0] - frac) < 0.05
    finally:
        root.destroy()
    assert ex.closed


def test_read_picker_selects_date_and_time_at_or_before(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, True)
        # Nov 17 is EST (UTC-5): 15:00Z = 10:00 ET, 16:00Z = 11:00 ET.
        # Nov 18 has one read at 09:45 ET (14:45Z).
        win._controller.ai_history = [
            {"captured_at": "2026-11-17T15:00:00+00:00", "text": "NOV17 10AM"},
            {"captured_at": "2026-11-17T16:00:00+00:00", "text": "NOV17 11AM"},
            {"captured_at": "2026-11-18T14:45:00+00:00", "text": "NOV18 0945"},
        ]
        win._data = {"headlines": [headline("Story")], "news_status": {}}
        win._render()
        root.update()
        # Defaults to the newest day that has reads, and the date is visible.
        assert win._read_day.isoformat() == "2026-11-18"
        assert "Wed 11-18" in win._w["read_pos"].cget("text")
        assert win._read_label.cget("text") == "NOV18 0945"
        # Step back a day, then pick a time on that day: same day, not "latest day".
        win._step_read_day(-1)
        root.update()
        assert "Tue 11-17" in win._w["read_pos"].cget("text")
        win._w["read_hour"].set("10")
        win._w["read_min"].set("30")
        win._jump_read_time()
        root.update()
        assert win._read_label.cget("text") == "NOV17 10AM"
        assert "Tue 11-17" in win._w["read_pos"].cget("text")
        # Before the first read of that day -> first read, with an explicit note.
        win._w["read_hour"].set("09")
        win._w["read_min"].set("00")
        win._jump_read_time()
        root.update()
        assert win._read_label.cget("text") == "NOV17 10AM"
        assert "no read before 09:00" in win._w["read_pos"].cget("text")
        # Latest time on the newest day returns to LIVE.
        win._step_read_day(1)
        win._w["read_hour"].set("23")
        win._w["read_min"].set("55")
        win._jump_read_time()
        root.update()
        assert win._read_sel is None
        assert win._read_label.cget("text") == "NOV18 0945"
    finally:
        root.destroy()
    assert ex.closed


def test_load_ai_reads_restores_dedupes_and_filters(tmp_path):
    from src.data.context_log import load_ai_reads

    rows = [
        {"ai_text": "first read", "ai_captured_at": "2026-11-17T15:00:00+00:00",
         "symbol": "QQQ"},
        # Heartbeat re-log of the same read -> de-duplicated by capture time.
        {"ai_text": "first read", "ai_captured_at": "2026-11-17T15:00:00+00:00",
         "symbol": "QQQ"},
        {"ai_text": "second read", "ai_captured_at": "2026-11-17T16:00:00+00:00",
         "symbol": "QQQ"},
        # Other symbol excluded.
        {"ai_text": "spy read", "ai_captured_at": "2026-11-17T16:30:00+00:00",
         "symbol": "SPY"},
        # No read yet -> skipped.
        {"ai_text": None, "ai_captured_at": "2026-11-17T14:00:00+00:00",
         "symbol": "QQQ"},
    ]
    p = tmp_path / "context_state_2026-11-17.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
        f.write("not json\n")
    out = load_ai_reads("QQQ", directory=tmp_path)
    assert [r["text"] for r in out] == ["first read", "second read"]
    assert [r["captured_at"] for r in out] == [
        "2026-11-17T15:00:00+00:00", "2026-11-17T16:00:00+00:00"]
    # A limit keeps the most recent reads.
    assert [r["text"] for r in load_ai_reads("QQQ", directory=tmp_path, limit=1)] \
        == ["second read"]


def test_window_seeds_read_history_from_log(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    monkeypatch.setattr(
        "src.data.context_log.load_ai_reads",
        lambda symbol=None, **kw: [
            {"captured_at": "2026-11-17T15:00:00+00:00", "text": "PRIOR READ"}])
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, True)
        root.update()
        assert win._controller.ai_history == [
            {"captured_at": "2026-11-17T15:00:00+00:00", "text": "PRIOR READ"}]
        win._render()
        root.update()
        assert win._read_label.cget("text") == "PRIOR READ"
    finally:
        root.destroy()
    assert ex.closed


def test_vertical_stack_resizes_and_short_window_scrolls(monkeypatch):
    import tkinter as tk

    import vault.live_context_window_tk as window

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    ex = ManualExecutor()
    original = ContextRefresh
    monkeypatch.setattr("src.data.context_refresh.ContextRefresh",
                        lambda **kwargs: original(**kwargs, executor=ex))
    try:
        win = window.LiveContextWindow(root, "QQQ", 11, 20, False)
        win._data = {"headlines": [headline(f"Story {i}") for i in range(20)],
                     "news_status": {},
                     "events": [{"date": "2026-11-17", "time": "14:00 ET",
                                 "name": f"Event {i}", "impact": "high"}
                                for i in range(6)]}
        win._render()
        root.update()
        # Tall window: the whole stack fits, so the outer canvas does not need
        # to scroll and every section is at least its minimum height.
        root.geometry("1280x1000")
        root.update()
        win._apply_geometry()
        root.update()
        assert win._vpanes is not None
        heights = [p.winfo_height() for p in win._vpanes.winfo_children()]
        assert all(h >= m - 4 for h, m in zip(heights, window.VPANE_MINS))
        assert win.canvas.yview()[1] > 0.95
        # Dragging a vertical sash resizes sections and survives a refresh.
        v = win._vpanes
        before = v.sash_coord(0)[1]
        v.sash_place(0, 0, before + 90)
        win._sash_release(v, None)(None)
        root.update()
        win._kick(force=True)
        root.update()
        win._apply_geometry()
        root.update()
        assert abs(v.sash_coord(0)[1] - (before + 90)) < 20
        # Short window: panes pin to their minimums and the outer canvas scrolls.
        root.geometry("980x620")
        root.update()
        win._apply_geometry()
        root.update()
        heights = [p.winfo_height() for p in win._vpanes.winfo_children()]
        assert all(h >= m - 4 for h, m in zip(heights, window.VPANE_MINS))
        assert win.canvas.yview()[1] < 0.95
    finally:
        root.destroy()
    assert ex.closed


def test_ai_read_runs_on_its_own_slower_interval():
    clock = [0.]
    ex = ManualExecutor()
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [],
                       headlines=lambda: {}, summarize=lambda ctx: "read",
                       judge=lambda items: {}, clock=lambda: clock[0], executor=ex)
    assert c.ai_interval == 180
    c.tick()
    finish(c, "headlines", {"headlines": [_story("NSA network outage")]})
    finish(c, "ai", "first read")
    finish(c, "judge", {"nsa network outage": {"impact": "medium", "affects": ["QQQ"],
                                               "why": "w"}})
    # A medium-impact change at 20s must NOT trigger a read; the cadence governs.
    clock[0] = 20
    c.tick()
    assert "ai" not in c.pending
    clock[0] = 179
    c.tick()
    assert "ai" not in c.pending
    clock[0] = 180
    c.tick()
    assert "ai" in c.pending
    c.close()


def test_ai_interval_has_a_two_minute_floor():
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [], headlines=lambda: {},
                       ai_interval=30, executor=ManualExecutor())
    assert c.ai_interval == 120
    c.close()


def _event_story(title, minutes_ago=1):
    from datetime import timedelta

    return {"title": title, "source": "BLS", "rank_score": 1.0,
            "published": (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(),
            "scheduled_release": True, "importance": "HIGH"}


def test_high_impact_headline_triggers_one_immediate_read_then_stays_quiet():
    clock = [0.]
    ex = ManualExecutor()

    def summarize(ctx):
        return "read"

    c = ContextRefresh(market=lambda: {}, calendar=lambda: [], headlines=lambda: {},
                       summarize=summarize, judge=lambda items: {},
                       clock=lambda: clock[0], executor=ex)

    def ai_contexts():
        return [args[0] for fn, args in ((call[1], call[2]) for call in ex.calls)
                if fn is summarize]

    c.tick()
    # A scheduled release is high impact on arrival; its read goes out after the
    # 15s batch window, so the items from one release land in one read.
    finish(c, "headlines", {"headlines": [_event_story("Consumer Price Index Latest Numbers")]})
    assert not any(ctx.get("new_events") for ctx in ai_contexts())
    # The first (periodic) read is still in flight, so the event waits behind it.
    finish(c, "ai", "first read")
    # The event read fires once the 15s batch window AND the 45s min gap (since
    # the last read) are both past — so it never double-fires on a scheduled read.
    clock[0] = 45
    c.tick()
    events = [ctx for ctx in ai_contexts() if ctx.get("new_events")]
    assert len(events) == 1
    event = events[0]["new_events"][0]
    assert event["title"] == "Consumer Price Index Latest Numbers"
    assert event["official"] is True
    # The judge landing later does not queue the same event again.
    finish(c, "judge", {"consumer price index latest numbers": {
        "impact": "high", "affects": ["SPY", "QQQ"], "why": "w"}})
    assert not c.pending_events
    assert len([ctx for ctx in ai_contexts() if ctx.get("new_events")]) == 1
    finish(c, "ai", "event read")
    # Reported once: the next read carries it as reported, not as new.
    clock[0] = 60
    c.tick(force=True)
    later = ai_contexts()[-1]
    assert not later.get("new_events")
    assert later["reported_events"] == ["Consumer Price Index Latest Numbers"]
    c.close()


def test_old_or_untimed_high_items_do_not_trigger_events():
    clock = [0.]
    contexts = []
    c = ContextRefresh(market=lambda: {}, calendar=lambda: [], headlines=lambda: {},
                       summarize=lambda ctx: contexts.append(ctx) or "read",
                       judge=lambda items: {}, clock=lambda: clock[0],
                       executor=ManualExecutor())
    c.tick()
    old = _event_story("Old release", minutes_ago=90)
    untimed = dict(_event_story("Untimed release"), published="")
    finish(c, "headlines", {"headlines": [old, untimed]})
    finish(c, "judge", {"old release": {"impact": "high", "affects": ["SPY"], "why": "w"},
                        "untimed release": {"impact": "high", "affects": ["SPY"], "why": "w"}})
    assert not c.pending_events
    assert not any(ctx.get("new_events") for ctx in contexts)
    c.close()


def test_event_prompt_puts_the_event_first_with_price_and_no_outcome_claim():
    from src.data.openrouter import SYSTEM_PROMPT, build_prompt

    ctx = {"new_events": [{
        "title": "Producer Price Indexes Latest Numbers", "source": "BLS PPI (official)",
        "published": "2026-11-20T15:03:26+00:00", "official": True,
        "price": {"QQQ": {"bar_ts": "10:00", "ref_open": 641.6, "last": 636.2,
                          "pts": -5.4}}}],
        "reported_events": ["Some earlier event"]}
    prompt = build_prompt(ctx)
    assert prompt.index("NEW HIGH-IMPACT EVENT") < prompt.index("PREVIOUSLY REPORTED")
    assert "QQQ since publication: -5.40 pts" in prompt
    assert "release values are not in the feed" in prompt
    assert "never call a release hot or cool" in SYSTEM_PROMPT
    assert "3-5 short, precise sentences" in SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# READ window (overnight window should not call the AI all night)
# ---------------------------------------------------------------------------

from zoneinfo import ZoneInfo  # noqa: E402

from src.data.context_refresh import _within_read_window  # noqa: E402

_ET = ZoneInfo("America/New_York")


def _et(day, hour, minute=0):
    # 2026-06-01 is a Monday, so day=5 is Friday and day=6 is Saturday.
    return datetime(2026, 6, day, hour, minute, tzinfo=_ET)


def test_within_read_window_bounds_and_weekend():
    assert _within_read_window(_et(1, 8, 29), "08:30", "16:00", True) is False
    assert _within_read_window(_et(1, 8, 30), "08:30", "16:00", True) is True
    assert _within_read_window(_et(1, 15, 59), "08:30", "16:00", True) is True
    assert _within_read_window(_et(1, 16, 0), "08:30", "16:00", True) is False
    assert _within_read_window(_et(5, 10, 0), "08:30", "16:00", True) is True
    assert _within_read_window(_et(6, 10, 0), "08:30", "16:00", True) is False
    # No bounds -> ungated (library default).
    assert _within_read_window(_et(6, 3, 0), None, None, True) is True


def _window_controller(now, executor, **kwargs):
    return ContextRefresh(market=lambda: {}, calendar=lambda: [],
                          headlines=lambda: {}, summarize=lambda ctx: "read",
                          clock=lambda: 0.0, executor=executor,
                          read_clock=lambda: now[0], **kwargs)


def _drain_sources(controller):
    results = {"market": {},
               "headlines": {"headlines": [], "news_status": {}},
               "calendar": []}
    for name, value in results.items():
        if name in controller.pending:
            controller.pending[name][0].set_result(value)
    controller.tick()


def test_ai_read_suppressed_outside_window_and_runs_inside():
    executor = ManualExecutor()
    now = [_et(1, 3, 0)]  # 03:00 ET, Monday
    c = _window_controller(now, executor, read_start="08:30", read_end="16:00")
    c.tick()
    _drain_sources(c)
    assert "ai" not in c.pending          # overnight -> no READ
    now[0] = _et(1, 9, 0)                 # 09:00 ET -> inside the window
    c.tick()
    assert "ai" in c.pending              # READ fires once the window opens
    c.close()


def test_forced_read_bypasses_the_window():
    executor = ManualExecutor()
    now = [_et(1, 3, 0)]
    c = _window_controller(now, executor, read_start="08:30", read_end="16:00")
    c.tick()
    _drain_sources(c)
    assert "ai" not in c.pending
    c.tick(force=True)                    # manual read always allowed
    assert "ai" in c.pending
    c.close()


def test_request_read_forces_a_read_inside_window():
    executor = ManualExecutor()
    now = [_et(1, 10, 0)]                       # 10:00 ET, inside 08:30-16:00
    c = _window_controller(now, executor, read_start="08:30", read_end="16:00")
    c.started["ai"] = 0.0                       # steady cadence not due
    c.tick(); _drain_sources(c)
    assert "ai" not in c.pending
    c.request_read()                            # e.g. a release was captured
    c.tick()
    assert "ai" in c.pending
    c.close()


def test_request_read_respects_the_window():
    executor = ManualExecutor()
    now = [_et(1, 3, 0)]                        # 03:00 ET, outside the window
    c = _window_controller(now, executor, read_start="08:30", read_end="16:00")
    c.started["ai"] = 0.0
    c.tick(); _drain_sources(c)
    c.request_read()
    c.tick()
    assert "ai" not in c.pending               # requested read still waits for the window
    c.close()
