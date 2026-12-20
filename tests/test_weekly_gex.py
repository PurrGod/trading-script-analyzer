"""Weekly context stays separate, persistent, source-clock honest and offline-readable."""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.data.gex_expiry import (
    front_week_expiry,
    ladder,
    normalize_expiry_map,
    reconcile,
    summary,
)
from src.data.gexfocus import GexFocusProvider
from src.data.weekly_gex_store import WeeklyGexStore

SOURCE = "2026-11-10T15:00:00+00:00"
OBSERVED = "2026-11-10T15:01:00+00:00"


def raw_map():
    return {"ticker": "QQQ", "ts_iso": SOURCE, "spot": 679.05,
            "gex_unit": "dollar_gex_1pct",
            "expirations": ["2026-11-10", "2026-11-13", "2026-11-16"],
            "strikes": [678., 680.], "matrix": [[-1e9, -2e9, -.5e9], [1e9, 2e9, .5e9]],
            "vanna_matrix": [[1., 2., 3.], [4., 5., 6.]]}


def flow(stamp=SOURCE, ndf=-100e6):
    return {"timestamp": stamp, "ndf": ndf, "price": 679.05, "delta_exposure": 7e9}


def aggregate():
    return {"timestamp": SOURCE, "bars": [{"strike": 678., "total": -3.5e9},
                                           {"strike": 680., "total": 3.5e9}]}


def test_expiry_axes_week_scope_and_vendor_declared_units():
    frame = normalize_expiry_map(raw_map(), "QQQ")
    assert frame["unit"] == "dollar_gex_1pct"
    assert front_week_expiry(frame) == "2026-11-13"
    assert [b["total"] for b in ladder(frame, "2026-11-13")] == [-2e9, 2e9]
    assert [b["total"] for b in ladder(frame, "Week sum")] == [-3e9, 3e9]
    assert [b["total"] for b in ladder(frame, "0DTE")] == [-1e9, 1e9]
    assert summary(frame, "2026-11-13") == {
        "net": 0., "positive": 2e9, "negative": -2e9, "complete": True}


@pytest.mark.parametrize("field,value", [("matrix", [[1.], [2.]]),
                                          ("strikes", [678., 678.]),
                                          ("expirations", ["2026-11-10", "bad"]),
                                          ("ticker", "SPY"), ("ts_iso", None),
                                          ("matrix", [[float("nan"), 1., 2.], [3., 4., 5.]])])
def test_bad_matrix_never_becomes_cached_context(field, value):
    raw = raw_map()
    raw[field] = value
    with pytest.raises(ValueError):
        normalize_expiry_map(raw, "QQQ")


def test_missing_cell_is_unknown_not_zero_and_missing_friday_not_invented():
    raw = raw_map()
    raw["matrix"][0][1] = None
    frame = normalize_expiry_map(raw, "QQQ")
    assert not summary(frame, "2026-11-13")["complete"]
    assert ladder(frame, "2026-11-13")[0]["total"] is None
    assert summary(frame, "0DTE")["complete"]
    raw["expirations"][1] = "2026-11-12"  # holiday/no Friday data is not renamed Friday
    assert front_week_expiry(normalize_expiry_map(raw, "QQQ")) == "2026-11-12"


def test_old_map_0dte_is_relative_to_its_source_date():
    raw = raw_map()
    raw["ts_iso"] = "2026-11-13T20:00:00Z"
    raw["expirations"] = ["2026-11-13", "2026-11-16", "2026-11-20"]
    frame = normalize_expiry_map(raw, "QQQ")
    assert [b["total"] for b in ladder(frame, "0DTE")] == [-1e9, 1e9]
    assert [b["total"] for b in ladder(frame, "Week sum")] == [-1e9, 1e9]
    assert front_week_expiry(frame) == "2026-11-13"


def test_reconciliation_is_not_a_scope_or_units_certificate():
    frame = normalize_expiry_map(raw_map(), "QQQ")
    comp = reconcile(frame, aggregate())
    assert comp["difference"] == 0 and comp["shared_strikes"] == 2
    assert comp["state"] == "diagnostic_only_scope_units_unverified"
    assert comp["clock_gap_seconds"] == 0
    assert reconcile(frame, None)["difference"] is None


def test_cache_persists_raw_fields_deduplicates_and_keeps_first_observation(tmp_path):
    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    first = store.capture("QQQ", raw_map(), aggregate=aggregate(), flow=flow(),
                          observed_at=OBSERVED)
    assert first == {"maps_added": 1, "ndf_added": 1}
    assert store.capture("QQQ", raw_map(), flow=flow(), observed_at="2026-11-10T15:02:00Z") == {
        "maps_added": 0, "ndf_added": 0}
    reopened = WeeklyGexStore(store.path)
    assert reopened.weeks("qqq") == ["2026-11-09"]
    saved = reopened.snapshots("QQQ", "2026-11-09")[0]
    assert saved["observed_at"] == OBSERVED
    with store.connect() as conn:
        raw = json.loads(conn.execute("SELECT raw FROM expiry_maps").fetchone()[0])
        ndf = json.loads(conn.execute("SELECT raw FROM ndf_samples").fetchone()[0])
    assert raw["vanna_matrix"] == raw_map()["vanna_matrix"]
    assert ndf["delta_exposure"] == 7e9


def test_historical_capture_never_borrows_later_flow_or_late_backfill(tmp_path):
    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), flow=flow(), observed_at=OBSERVED)
    identity = store.snapshots("QQQ", "2026-11-09")[0]["id"]
    later = raw_map()
    later["ts_iso"] = "2026-11-10T15:03:00Z"
    store.capture("QQQ", later, flow=flow("2026-11-10T15:03:00Z", 123e6),
                  observed_at="2026-11-10T15:04:00Z")
    store.capture("QQQ", history=[{"ticker": "QQQ", "ts": "2026-11-09T20:00:00Z", "ndf": -9e9}],
                  observed_at="2026-11-10T15:05:00Z")
    frozen = store.view("QQQ", "2026-11-09", snapshot_id=identity)
    assert len(frozen["ndf"]) == 1 and frozen["ndf"][0]["ndf"] == -100e6
    assert len(store.view("QQQ", "2026-11-09")["ndf"]) == 3
    with pytest.raises(ValueError):
        store.view("SPY", "2026-11-09", snapshot_id=identity)


def test_ndf_session_reset_zero_and_unknown_stay_distinct(tmp_path):
    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), history=[
        {"ts": "2026-11-09T21:00:00Z", "ndf": -1e9},
        {"ts": "2026-11-10T14:30:00Z", "ndf": 0}], observed_at=OBSERVED)
    rows = store.view("QQQ", "2026-11-09")["ndf"]
    assert [(r["session"], r["ndf"]) for r in rows] == [("2026-11-09", -1e9), ("2026-11-10", 0)]
    assert all(r["origin"] == "vendor_history" for r in rows)
    assert all("expiry" not in r for r in rows)


def test_empty_read_never_creates_a_database_and_invalid_write_preserves_cache(tmp_path):
    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    assert store.weeks("QQQ") == []
    assert store.view("QQQ", "2026-11-09")["map"] is None
    assert not store.path.exists()
    store.capture("QQQ", raw_map(), observed_at=OBSERVED)
    raw = raw_map()
    raw["matrix"] = []
    with pytest.raises(ValueError):
        store.capture("QQQ", raw, observed_at=OBSERVED)
    assert len(store.snapshots("QQQ", "2026-11-09")) == 1
    with pytest.raises(ValueError, match="Future"):
        store.capture("QQQ", raw_map(), observed_at="2026-11-10T14:00:00Z")


def test_cache_writer_does_not_repurpose_a_different_database(tmp_path):
    path = tmp_path/"not-weekly.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE user_work(notes TEXT)")
    with pytest.raises(ValueError, match="not a weekly"):
        WeeklyGexStore(path).capture("QQQ", raw_map(), observed_at=OBSERVED)
    with sqlite3.connect(path) as conn:
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    assert tables == [("user_work",)]


@pytest.mark.asyncio
async def test_weekly_provider_fetch_never_changes_intraday_context(monkeypatch):
    p = GexFocusProvider("test", weekly_refresh_seconds=180)
    before = p.context("QQQ", now=datetime.fromisoformat(OBSERVED))
    p.client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(
        status_code=200, raise_for_status=lambda: None, json=raw_map)))

    async def stop(seconds):
        assert seconds == 180
        raise asyncio.CancelledError

    monkeypatch.setattr("src.data.gexfocus.asyncio.sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await p._poll_weekly("QQQ")
    assert p.context("QQQ", now=datetime.fromisoformat(OBSERVED)) == before
    assert p.weekly_snapshot("QQQ")["raw_map"] == raw_map()
    assert "weekly" not in before and "expirations" not in before


@pytest.mark.asyncio
async def test_weekly_permission_failure_does_not_disable_intraday(monkeypatch):
    """A weekly 403 backs off; it neither latches auth_failed nor kills the task."""
    from src.data import gexfocus

    monkeypatch.setattr(gexfocus, "AUTH_RETRY_SECONDS", 0.01)
    p = GexFocusProvider("test")
    p.client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=403)))
    task = asyncio.create_task(p._poll_weekly("QQQ"))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not p.auth_failed
    assert "rejected" in p.weekly_status
    assert p.client.get.await_count >= 2      # kept retrying, did not exit


@pytest.mark.asyncio
async def test_weekly_rate_limit_sets_shared_cooldown(monkeypatch):
    p = GexFocusProvider("test", weekly_refresh_seconds=60)
    p.client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=429)))
    waits = []

    async def stop(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("src.data.gexfocus.asyncio.sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await p._poll_weekly("QQQ")
    assert waits[0] >= 120
    assert p.rest_cooldown_until > asyncio.get_running_loop().time()
    with pytest.raises(asyncio.CancelledError):
        await p._rest_ready()
    assert waits[-1] > 119


@pytest.mark.asyncio
async def test_watch_archiver_uses_separate_cache_only(tmp_path, monkeypatch):
    import src.runner.watch as watch
    from src.config import settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "gexfocus_weekly_cache", str(tmp_path/"weekly.sqlite"))
    watch._weekly_archive_last.clear()
    provider = SimpleNamespace(weekly_snapshot=lambda symbol: {
        "raw_map": raw_map(), "aggregate": aggregate(), "flow": flow()})
    await watch._archive_weekly_context("QQQ", provider)
    await watch._archive_weekly_context("QQQ", provider)
    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    assert len(store.snapshots("QQQ", "2026-11-09")) == 1
    assert len(store.view("QQQ", "2026-11-09")["ndf"]) == 1
    assert not (tmp_path/"data/gex_live_QQQ.json").exists()
    watch._weekly_archive_last.clear()


@pytest.mark.asyncio
async def test_explicit_collector_bootstraps_week_without_websocket(tmp_path, monkeypatch):
    import src.data.weekly_gex_collect as collector

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 10, 20, tzinfo=UTC).astimezone(tz or UTC)

    monkeypatch.setattr(collector, "datetime", Clock)
    monkeypatch.setattr(collector.asyncio, "sleep", AsyncMock())

    async def get(url, params, headers):
        if "mapa_gamma" in url:
            payload = raw_map()
        elif "/greeks/" in url:
            payload = {"ticker": "QQQ", "gex": {"ticker": "QQQ", "ts_iso": SOURCE,
                       "spot": 679., "bars": aggregate()["bars"]}}
        else:
            payload = {"ticker": "QQQ", "data": [{"ticker": "QQQ",
                       "ts": params["date"]+"T15:00:00Z", "ndf": 123e6}]}
            assert params["limit"] == 20000 and params["every"] == 1
        return SimpleNamespace(status_code=200, json=lambda: payload)

    client = SimpleNamespace(get=AsyncMock(side_effect=get))
    path = tmp_path/"weekly.sqlite"
    result = await collector.collect_once("QQQ", "test", cache=path, client=client)
    assert result["maps_added"] == 1 and result["ndf_added"] == 2
    assert sorted(result["ndf_days"]) == ["2026-11-09", "2026-11-10"]
    assert client.get.await_count == 4


@pytest.mark.asyncio
async def test_explicit_collector_stops_on_429_without_touching_saved_data(tmp_path):
    from src.data.weekly_gex_collect import collect_once

    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), observed_at=OBSERVED)
    client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=429)))
    with pytest.raises(ValueError, match="120s"):
        await collect_once("QQQ", "test", cache=store.path, client=client)
    assert client.get.await_count == 1
    assert len(store.snapshots("QQQ", "2026-11-09")) == 1


def test_window_opens_offline_with_expiry_selection_and_one_timer(tmp_path, monkeypatch):
    import tkinter as tk

    from scripts.weekly_gex_window import WeeklyGexWindow

    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), flow=flow(), observed_at=OBSERVED)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    monkeypatch.setattr("httpx.AsyncClient",
                        lambda *a, **k: pytest.fail("Offline window used network"))
    monkeypatch.setattr("scripts.weekly_gex_window.read_watch", lambda symbol: {})
    try:
        win = WeeklyGexWindow(root, cache=store.path)
        root.update()
        assert win.scope.get() == "2026-11-13"
        assert len(win.expiry_table.get_children()) == 3
        assert len(win.profile.rows) == 2
        assert len(win.profile.canvas.find_withtag("gex_bar")) == 2
        assert len(win.profile.canvas.find_withtag("spot")) == 2
        assert "SPOT 679.05" in win.spot_label.cget("text")
        assert "MAP spot" in win.spot_label.cget("text")
        assert win.profile.scroll.cget("troughcolor") == "#1a1a1a"
        assert "all expiries" not in win.header.cget("text")  # no false expiry attribution
        win.scope.set("0DTE")
        win.draw()
        assert win.profile.rows[0][:2] == (680., 1e9)
        win.refresh()
        assert len(root.tk.call("after", "info")) == 1
        assert "not certified equivalent" in win.read.cget("text")
        before = win.body.sash_coord(0)[0]
        win.body.sash_place(0, before+50, 0)
        root.update()
        moved = win.body.sash_coord(0)[0]
        assert moved > before
        win.refresh()
        root.update()
        assert win.body.sash_coord(0)[0] == moved  # refresh doesn't reset chosen widths
    finally:
        root.destroy()


def test_weekly_spot_uses_only_fresh_watch_and_never_borrows_into_frozen_view():
    from scripts.weekly_gex_window import display_spot

    now = datetime.fromisoformat(OBSERVED)
    frame = normalize_expiry_map(raw_map(), "QQQ")
    state = {"symbol": "QQQ", "price": 681.25, "flow_stale": False,
             "flow_as_of": OBSERVED, "written_at": OBSERVED}
    price, label = display_spot(frame, state, now=now)
    assert price == 681.25 and "WATCH spot" in label
    assert display_spot(frame, state, frozen=True, now=now)[0] == 679.05
    for change in ({"flow_as_of": SOURCE}, {"written_at": SOURCE},
                   {"flow_stale": True}, {"symbol": "SPY"}, {"price": float("nan")}):
        assert display_spot(frame, {**state, **change}, now=now)[0] == 679.05


def test_strike_profile_preserves_scroll_and_centers_only_on_request():
    import tkinter as tk

    from scripts.weekly_gex_window import StrikeProfile

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    try:
        root.geometry("650x350")
        profile = StrikeProfile(root, ("monospace", 11))
        profile.pack(fill="both", expand=True)
        rows = [(float(s), (s-675)*1e7, 0., 0.) for s in range(705, 644, -1)]
        profile.set_data(rows, 675.43)
        root.update()
        if not profile.canvas.winfo_viewable() or profile.canvas.winfo_height() <= 20:
            assert profile.center_pending  # center once the real canvas becomes visible
            pytest.skip("Window manager left the test canvas minimized/unlaid out")
        assert profile.canvas.yview()[0] > .1  # starts near spot, not far OTM strikes
        profile.canvas.yview_moveto(.1)
        before = profile.canvas.yview()
        profile.set_data(rows, 675.50)
        assert profile.canvas.yview() == before
        profile.center_spot()
        assert profile.canvas.yview()[0] > before[0]
    finally:
        root.destroy()


@pytest.mark.parametrize("size", [11, 18])
def test_profile_measures_headers_and_large_values_without_overlap(size):
    import tkinter as tk

    from scripts.weekly_gex_window import StrikeProfile

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    try:
        root.geometry("1400x400")
        profile = StrikeProfile(root, ("monospace", size))
        profile.pack(fill="both", expand=True)
        profile.set_data([(7050., -999.99e6, -888.87e6, -12.34e9),
                          (7049., 10e3, 1e9, 0.)], 7050.)
        root.update()
        for canvas, tags in ((profile.head, [f"header_{i}" for i in range(4)]),
                              (profile.canvas, [f"cell_0_{i}" for i in range(4)])):
            bounds = [canvas.bbox(tag) for tag in tags]
            assert all(a[2]+10 < b[0] for a, b in zip(bounds, bounds[1:]))
            assert bounds[-1][2]+10 < profile.bar_left
    finally:
        root.destroy()


def test_resize_reuses_canvas_items_and_does_not_remeasure_font(tmp_path, monkeypatch):
    import tkinter as tk

    from scripts.weekly_gex_window import WeeklyGexWindow

    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), flow=flow(), observed_at=OBSERVED)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    monkeypatch.setattr("scripts.weekly_gex_window.read_watch", lambda symbol: {})
    try:
        win = WeeklyGexWindow(root, cache=store.path)
        root.update()
        ids = (win.profile.canvas.find_all(), win.profile.head.find_all(), win.chart.find_all())
        series = win._chart_series
        measured = Mock(side_effect=AssertionError("Font remeasured during resize"))
        monkeypatch.setattr(win.profile.measured_font, "measure", measured)
        assert not int(win.body.cget("opaqueresize"))  # thin proxy, repaint on release
        before = win.body.sash_coord(0)[0]
        for offset in (40, -30, 20):
            win.body.sash_place(0, before+offset, 0)
            root.update()
            assert (win.profile.canvas.find_all(), win.profile.head.find_all(),
                    win.chart.find_all()) == ids
            assert win._chart_series is series  # no repeated NDF sample preprocessing
        assert measured.call_count == 0
    finally:
        root.destroy()


def test_refresh_skips_unchanged_cache_and_pauses_while_dragging(tmp_path, monkeypatch):
    import tkinter as tk

    from scripts.weekly_gex_window import WeeklyGexWindow

    store = WeeklyGexStore(tmp_path/"weekly.sqlite")
    store.capture("QQQ", raw_map(), flow=flow(), observed_at=OBSERVED)
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    monkeypatch.setattr("scripts.weekly_gex_window.read_watch", lambda symbol: {})
    try:
        win = WeeklyGexWindow(root, cache=store.path)
        root.update()
        read = Mock(side_effect=AssertionError("Unnecessary SQLite decode"))
        monkeypatch.setattr(win.store, "view", read)
        win.refresh()
        assert read.call_count == 0
        draw = Mock(wraps=win.draw)
        monkeypatch.setattr(win, "draw", draw)
        win._dragging = True
        win._cache_key = None  # even changed data must wait for the drag to end
        win.refresh()
        assert read.call_count == 0 and draw.call_count == 0
        monkeypatch.setattr(win.body, "identify", lambda x, y: (0, "sash"))
        win.sash_press(SimpleNamespace(x=1, y=1))
        assert win._dragging
        win.sash_release(SimpleNamespace())
        assert not win._dragging
        root.update()
    finally:
        root.destroy()
