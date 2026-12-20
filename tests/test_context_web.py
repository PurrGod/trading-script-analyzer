"""Web context dashboard: API shapes, ET->epoch conversion, staleness, launcher.

The GTK launcher must stay importable under the SYSTEM python (stdlib + gi
only); the data server must never block on vendor calls or leak raw payloads.
"""

import ast
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src.web.dashboard import create_app, et_naive_to_epoch

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")


class StubController:
    """Offline stand-in for ContextRefresh (same surface the routes use)."""

    def __init__(self, data=None, history=None):
        self.data = data if data is not None else {
            "source_fetched_at": {}, "source_errors": {}}
        self.ai_history = history or []
        self.ai_text = None
        self.ai_captured_at = None
        self.ai_error = None
        self.ai_key = None
        self.summarize = None
        self.closed = False

    def key(self):
        return "stub-key"

    def tick(self):
        pass

    def close(self):
        self.closed = True


def make_client(tmp_path, *, data=None, history=None, gex=None, bars=None,
                watchlist=None, ladder_history=None, weekly_db=None):
    # Never let the background ladder-history loop read the repo's real archive
    # (it would make these tests depend on whatever session is newest on disk).
    from src.data import ladder_history as _lh
    _lh.ARCHIVE = tmp_path
    gex_path = tmp_path / "gex_live_QQQ.json"
    if gex is not None:
        gex_path.write_text(json.dumps(gex))
    app = create_app("QQQ", controller=StubController(data, history),
                     gex_path=gex_path, model="stub-model", bars=bars,
                     watchlist=watchlist, ladder_history=ladder_history,
                     weekly_db=weekly_db or tmp_path / "no-such.sqlite")
    # Keep the sticky WS max-gamma memo out of the real data dir.
    app.state.stream_maxg_path = tmp_path / "stream_maxg_QQQ.json"
    return TestClient(app)


def _make_weekly_db(tmp_path, symbol="QQQ"):
    import sqlite3
    from datetime import timedelta

    # Column 0 must be the FRONT (today's) expiry, so derive the dates from the
    # actual ET session date instead of hardcoding them (a fixed "today" made
    # this fixture pick the wrong column whenever the suite ran after ~19:00 ET).
    today = datetime.now(ET).date().isoformat()
    tomorrow = (datetime.now(ET).date() + timedelta(days=1)).isoformat()
    later = (datetime.now(ET).date() + timedelta(days=8)).isoformat()

    db = tmp_path / "gex_weekly.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE expiry_maps(id INTEGER PRIMARY KEY, symbol TEXT, week TEXT, "
        "source_ts TEXT, observed_at TEXT, hash TEXT, normalized TEXT, raw TEXT, "
        "comparison TEXT)")
    norm = {"symbol": symbol, "spot": 664.9, "unit": "dollar_gex_1pct",
            "expirations": [today, tomorrow, later],
            "strikes": [660.0, 665.0],
            "matrix": [[1.0e9, 5.0e8, 7.0e8], [-2.0e9, -1.0e8, 3.0e8]]}
    conn.execute(
        "INSERT INTO expiry_maps(symbol, week, source_ts, observed_at, hash, "
        "normalized, raw, comparison) VALUES (?,?,?,?,?,?,?,?)",
        (symbol, "2026-11-30", "2026-12-02T15:00:00+00:00",
         "2026-12-02T15:00:01+00:00", "h", json.dumps(norm), "{}", "{}"))
    conn.commit()
    conn.close()
    return db


def bars_cache(session, per_symbol, *, interval="5m"):
    """Seed app.state.bars the way the background loop would."""
    return {interval: {"data": {"bars": per_symbol, "session": session},
                       "at": time.monotonic(), "error": None}}


GEX_FILE = {
    "symbol": "QQQ", "provider": "gexfocus", "available": True,
    "price": 657.23, "flip": None, "fep": 658.13,
    "max_gamma_strike": 656.0, "call_wall_gamma": 660.0, "put_wall_gamma": 655.0,
    "net_gex": 35.11, "ndf": -22512197.55,
    "ladder": [{"strike": 610.0, "total": 222897.18},
               {"strike": 660.0, "total": -1.2e9, "calls": 0.3e9, "puts": -1.5e9, "gross": 1.8e9},
               {"strike": "bad", "total": 5}],
    "ladder_stale": True, "stale": True, "flow_stale": True,
    "data_as_of": "2026-11-30T20:59:00+00:00",
    "written_at": "2026-11-30T21:07:54+00:00",
    "threshold_long": 14625651.0, "threshold_short": 11455398.0,
    "regime": "positive", "shape_regime": "unknown",
    "gex_calls": 1.2e9, "gex_puts": -0.4e9,
    "delta_exposure": 3.3e9, "vanna_exposure": -1.1e9,
    "net_gex_velocity": 0.12, "ladder_poll_seconds": 15,
    "status": "stream receiving",
    "_greeks": {"gex": {"bars": []}},        # raw maps must NOT be exposed
    "secret_key": "abc123",                  # unknown keys must NOT be exposed
}


def test_health(tmp_path):
    with make_client(tmp_path) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "symbol": "QQQ"}


def test_state_shape_and_gex_filtering(tmp_path):
    with make_client(tmp_path, gex=GEX_FILE) as client:
        body = client.get("/api/state").json()
        assert body["symbol"] == "QQQ"
        assert body["server_time_et"].endswith("ET")
        gex = body["gex"]
        assert gex["available"] is True
        assert gex["flip"] is None                    # missing flip stays null
        assert gex["ladder_stale"] is True
        assert gex["stale"] is True                   # stale never rewritten live
        assert gex["price"] == 657.23
        # malformed ladder rows dropped; numeric rows kept with the call/put
        # split (null when the vendor row lacks it — never invented as zero)
        assert gex["ladder"] == [
            {"strike": 610.0, "total": 222897.18, "calls": None, "puts": None, "gross": None},
            {"strike": 660.0, "total": -1.2e9, "calls": 0.3e9, "puts": -1.5e9, "gross": 1.8e9}]
        # curated scalars are exposed; raw maps and unknown keys are not
        assert gex["threshold_long"] == 14625651.0
        assert gex["regime"] == "positive"
        assert gex["delta_exposure"] == 3.3e9
        assert "_greeks" not in gex
        assert "secret_key" not in gex
        assert isinstance(body["gex_changes"], dict)
        assert isinstance(body["gex_read"], list)
        for key in ("read", "headlines", "macro", "flow",
                    "calendar", "moves", "news_status",
                    "source_fetched_at"):
            assert key in body
        assert "read_history" not in body
        assert "sr" not in body
        assert body["read"]["model"] == "stub-model"


def test_state_missing_gex_file_is_unavailable_not_zero(tmp_path):
    with make_client(tmp_path) as client:
        gex = client.get("/api/state").json()["gex"]
        assert gex == {"available": False}


def test_state_empty_ladder(tmp_path):
    gex = {**GEX_FILE, "ladder": []}
    with make_client(tmp_path, gex=gex) as client:
        assert client.get("/api/state").json()["gex"]["ladder"] == []


def test_read_history_passthrough(tmp_path):
    history = [{"captured_at": "2026-11-30T14:30:00+00:00", "text": "first"},
               {"captured_at": "2026-11-30T15:00:00+00:00", "text": "latest"}]
    with make_client(tmp_path, history=history) as client:
        body = client.get("/api/state").json()
        assert "read_history" not in body  # large history is a separate request
        assert body["read"]["text"] == "latest"
        assert body["read"]["captured_at"] == "2026-11-30T15:00:00+00:00"
        hist = client.get("/api/read_history").json()
        assert hist["history"] == history
        assert hist["symbol"] == "QQQ"


def test_gex_changes_and_read_track_the_ladder(tmp_path):
    """Δ since the last distinct map, plus the GEX READ lines (migrated panel)."""
    gex_path = tmp_path / "gex_live_QQQ.json"
    base = {**GEX_FILE, "price": 657.23,
            "ladder": [{"strike": 660.0, "total": 1.0e9},
                       {"strike": 656.0, "total": -0.5e9}]}
    gex_path.write_text(json.dumps(base))
    app = create_app("QQQ", controller=StubController(), gex_path=gex_path, model="m")
    with TestClient(app) as client:
        first = client.get("/api/state").json()
        assert first["gex_changes"] == {}          # nothing observed before it
        assert any("AGGREGATE" in ln or "POS ABOVE" in ln for ln in first["gex_read"])
        assert not any("DIRECTION" in ln for ln in first["gex_read"])  # compact read
        gex_path.write_text(json.dumps({**base, "ladder": [
            {"strike": 660.0, "total": 3.0e9},
            {"strike": 656.0, "total": -1.5e9}]}))
        second = client.get("/api/state").json()
        got = {float(k): v for k, v in second["gex_changes"].items()}
        assert got == {660.0: 2.0e9, 656.0: -1.0e9}


# ── calendar notes + weekly payload ───────────────────────────────────────

def test_calendar_note_for_known_and_unknown():
    from src.data.calendar_notes import note_for

    cpi = note_for("CPI m/m")
    assert "QQQ" in cpi["affects"] and cpi["mechanism"] and cpi["watch"]
    fomc = note_for("Federal Funds Rate")
    assert "TLT" in fomc["affects"]
    # A release outside the curated list -> no note (not a guess).
    assert note_for("Coffee Inventories") == {}
    assert note_for("") == {}


def test_state_serves_weekly_calendar(tmp_path, monkeypatch):
    from scripts import live_context

    week = [{"name": "CPI m/m", "date": "2026-12-01", "time": "08:30 ET",
             "impact": "high", "forecast": "0.3%", "previous": "0.2%",
             "actual": "", "note": {"affects": "QQQ SPY", "mechanism": "x",
                                    "watch": "core m/m"}}]
    # The background calendar loop would otherwise refetch and clobber the
    # value set below (a network race). Pin it to the same fixture.
    monkeypatch.setattr(live_context, "gather_calendar_week", lambda: week)
    with make_client(tmp_path) as client:
        client.app.state.calendar_week = {"events": week, "at": time.monotonic()}
        body = client.get("/api/state").json()
        assert body["calendar_week"][0]["name"] == "CPI m/m"
        assert body["calendar_week"][0]["note"]["affects"] == "QQQ SPY"
        assert body["calendar_week_age_s"] is not None
        assert body["calendar"] == []  # today-only list stays separate


# ── watchlist ─────────────────────────────────────────────────────────────

def test_move_since_from_headline_time():
    from src.data.watchlist import move_since

    bars = [["2026-11-30T11:45:00", 395, 396, 394, 396],
            ["2026-11-30T11:50:00", 396, 399, 395, 398],
            ["2026-11-30T11:55:00", 398, 401, 397, 400]]
    # 16:50 UTC == 11:50 ET (EST) -> first bar at/after is 11:50.
    mv = move_since(bars, "2026-11-30T16:50:00+00:00")
    assert mv["from"] == "11:50" and mv["to"] == "11:55"
    assert abs(mv["points"] - (400 - 396)) < 1e-9
    assert mv["minutes"] == 5
    assert move_since(bars, "") is None
    assert move_since([], "2026-11-30T16:50:00+00:00") is None


def test_watchlist_assembly_sorts_fresh_first(monkeypatch):
    from datetime import UTC, datetime

    import src.data.watchlist as wl

    fresh = (datetime.now(UTC)).isoformat()

    def fake_news(symbols, **_kw):
        return {"TSLA": [{"title": "Tesla jumps on upgrade", "source": "CNBC",
                          "published": fresh, "url": "http://x",
                          "impact": "high", "affects": ["QQQ"]}],
                "NVDA": []}

    def fake_snap(sym):
        if sym == "TSLA":
            return {"price": 400.0, "chg_pct": 3.5, "atr_5m": 1.0,
                    "day_high": 401.0, "day_low": 388.0, "bars": []}
        return {"price": 180.0, "chg_pct": -0.5, "atr_5m": 1.0, "bars": []}

    monkeypatch.setattr(wl, "fetch_company_news", fake_news)
    monkeypatch.setattr(wl, "snapshot", fake_snap)
    rows = wl.build_watchlist(["NVDA", "TSLA"])
    assert [r["symbol"] for r in rows] == ["TSLA", "NVDA"]  # fresh headline first
    assert rows[0]["headlines"][0]["title"] == "Tesla jumps on upgrade"
    assert rows[0]["chg_pct"] == 3.5
    assert rows[1]["headlines"] == []
    assert wl.build_watchlist([]) == []


def test_state_serves_watchlist(tmp_path):
    rows = [{"symbol": "TSLA", "price": 400.0, "chg_pct": 3.5,
             "headlines": [{"title": "Tesla jumps", "age_minutes": 4,
                            "source": "CNBC"}]}]
    with make_client(tmp_path, watchlist={"rows": rows, "at": time.monotonic()}) as client:
        body = client.get("/api/state").json()
        assert body["watchlist"][0]["symbol"] == "TSLA"
        assert body["watchlist_age_s"] is not None


# ── ladder history ────────────────────────────────────────────────────────

def test_ladder_history_downsample_keeps_span():
    from src.data.ladder_history import _downsample

    frames = [{"i": i} for i in range(1000)]
    out = _downsample(frames, 100)
    assert len(out) == 100
    assert out[0]["i"] == 0
    # The newest frame must always survive the grid: it is the live right edge
    # of the ladder/FLOW history.
    assert out[-1]["i"] == 999
    assert _downsample(frames[:10], 100) == frames[:10]   # smaller than limit


def test_ladder_history_downsample_is_uniform_in_time_not_row_index():
    """Mixed 1/min backfill + 5 s live frames must not open with a 17m jump."""
    from src.data.ladder_history import _downsample

    start = datetime(2026, 12, 18, 9, 30, tzinfo=ET)
    frames = [{"time": int((start + timedelta(minutes=i)).timestamp()),
               "t": (start + timedelta(minutes=i)).strftime("%H:%M")}
              for i in range(42)]                          # 09:30..10:11 backfill
    live0 = start + timedelta(minutes=42)
    frames += [{"time": int((live0 + timedelta(seconds=5 * i)).timestamp()),
                "t": (live0 + timedelta(seconds=5 * i)).strftime("%H:%M")}
               for i in range(2400)]                       # 5 s live to ~13:32
    out = _downsample(frames, 240)
    assert len(out) == 240
    assert out[0]["time"] == frames[0]["time"]
    assert out[-1]["time"] == frames[-1]["time"]
    step = (out[-1]["time"] - out[0]["time"]) / (len(out) - 1)
    gaps = [b["time"] - a["time"] for a, b in zip(out, out[1:])]
    # Every gap is about one wall-clock slot (~2 min), never 17 minutes.
    assert max(gaps) <= step * 2.6
    assert out[1]["time"] - out[0]["time"] < 4 * 60


def test_ladder_history_endpoint(tmp_path):
    hist = {"symbol": "QQQ", "date": "2026-11-30",
            "frames": [{"t": "09:30", "spot": 654.5,
                        "ladder": [[650.0, 1e9], [660.0, -2e9]]}],
            "max_abs": 2e9, "strike_min": 650.0, "strike_max": 660.0}
    with make_client(tmp_path, ladder_history=hist) as client:
        body = client.get("/api/ladder_history").json()
        assert body["date"] == "2026-11-30"
        assert body["frames"][0]["ladder"] == [[650.0, 1e9], [660.0, -2e9]]
        assert body["max_abs"] == 2e9


# ── 0DTE (front-expiry) ladder from the weekly cache ──────────────────────

def test_read_zero_dte_picks_front_expiry(tmp_path):
    from src.web.dashboard import read_zero_dte

    z = read_zero_dte(_make_weekly_db(tmp_path), "QQQ")
    assert z["available"] is True
    assert z["unit"] == "dollar_gex_1pct"
    # column 0 = the front (today's) expiry, per strike
    assert z["ladder"] == [{"strike": 660.0, "total": 1.0e9},
                           {"strike": 665.0, "total": -2.0e9}]


def test_zero_dte_endpoint(tmp_path):
    with make_client(tmp_path, weekly_db=_make_weekly_db(tmp_path)) as client:
        z = client.get("/api/state").json()["zero_dte"]
        assert z["available"] is True
        assert z["ladder"][0] == {"strike": 660.0, "total": 1.0e9}


def test_zero_dte_unavailable_without_cache(tmp_path):
    with make_client(tmp_path) as client:
        assert client.get("/api/state").json()["zero_dte"] == {"available": False}


def test_zero_dte_strict_today_and_stale(tmp_path):
    import sqlite3

    from src.web.dashboard import read_zero_dte
    db = _make_weekly_db(tmp_path)
    z = read_zero_dte(db, "QQQ")
    assert z["stale"] is True and z["age_s"] is not None   # fixture clock is old
    conn = sqlite3.connect(db)
    conn.execute("UPDATE expiry_maps SET source_ts=?", (datetime.now(ET).isoformat(),))
    conn.commit()
    conn.close()
    z = read_zero_dte(db, "QQQ")
    assert z["stale"] is False and z["age_s"] <= 5
    # Today's expiry absent -> unavailable with a reason, never a front fallback
    conn = sqlite3.connect(db)
    n = json.loads(conn.execute("SELECT normalized FROM expiry_maps").fetchone()[0])
    n["expirations"] = n["expirations"][1:]
    conn.execute("UPDATE expiry_maps SET normalized=?", (json.dumps(n),))
    conn.commit()
    conn.close()
    z = read_zero_dte(db, "QQQ")
    assert z == {"available": False, "reason": "no 0DTE expiry today",
                 "front": n["expirations"][0]}


def test_zero_dte_week_ladder_sums_only_this_week(tmp_path):
    from src.web.dashboard import read_zero_dte
    z = read_zero_dte(_make_weekly_db(tmp_path), "QQQ")
    day = datetime.now(ET).date()
    friday = (day + timedelta(days=(4 - day.weekday()) % 7)).isoformat()
    tomorrow = (day + timedelta(days=1)).isoformat()
    incl = tomorrow <= friday          # Saturday's column is NOT this week
    assert z["week_through"] == friday
    assert z["week_ladder"] == [
        {"strike": 660.0, "total": 1.0e9 + (5.0e8 if incl else 0)},
        {"strike": 665.0, "total": -2.0e9 + (-1.0e8 if incl else 0)}]


def _make_expiry_history_db(tmp_path):
    """25 RTH snapshots of a Monday session: mon-fri columns + next Monday."""
    import sqlite3
    db = tmp_path / "hist.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE expiry_maps(id INTEGER PRIMARY KEY, symbol TEXT, week TEXT, "
        "source_ts TEXT, observed_at TEXT, hash TEXT, normalized TEXT, raw TEXT, "
        "comparison TEXT)")
    exps = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
            "2026-12-04", "2026-12-07"]
    for i in range(25):
        ts = datetime(2026, 11, 30, 9, 30, tzinfo=ET) + timedelta(minutes=i)
        norm = {"symbol": "QQQ", "spot": 660.0 + i, "unit": "dollar_gex_1pct",
                "expirations": exps, "strikes": [660.0, 665.0],
                "matrix": [[1e9 + i, 2e8, 3e8, 4e8, 5e8, 9e9],
                           [-2e9 - i, -1e8, -1e8, -1e8, -1e8, -9e9]]}
        conn.execute(
            "INSERT INTO expiry_maps(symbol, week, source_ts, observed_at, hash, "
            "normalized, raw, comparison) VALUES (?,?,?,?,?,?,?,?)",
            ("QQQ", "2026-11-30", ts.isoformat(), ts.isoformat(), f"h{i}",
             json.dumps(norm), "{}", "{}"))
    conn.commit()
    conn.close()
    return db


def test_expiry_history_scopes(tmp_path):
    from src.data.ladder_history import build_expiry_history
    db = _make_expiry_history_db(tmp_path)
    z = build_expiry_history(db, "QQQ", scope="0dte")
    assert z["date"] == "2026-11-30" and len(z["frames"]) == 25
    assert z["frames"][0]["ladder"] == [[660.0, 1e9], [665.0, -2e9]]
    assert z["frames"][24]["ladder"][0] == [660.0, 1e9 + 24]
    w = build_expiry_history(db, "QQQ", scope="week")
    # mon..fri summed; next Monday's 9e9 column excluded
    assert w["frames"][0]["ladder"] == [[660.0, 1e9 + 2e8 + 3e8 + 4e8 + 5e8],
                                        [665.0, -2e9 - 4e8]]
    assert w["scope"] == "week"


def test_expiry_history_reads_dates_beyond_newest_4000_rows(tmp_path):
    """A LIMIT 4000 query only covered recent sessions; older dates came back empty."""
    import sqlite3

    from src.data.ladder_history import build_expiry_history

    db = _make_expiry_history_db(tmp_path)
    exps = ["2026-11-30", "2026-12-01", "2026-12-02"]
    norm = {"symbol": "QQQ", "spot": 660.0, "unit": "dollar_gex_1pct",
            "expirations": exps, "strikes": [660.0],
            "matrix": [[1e9, 2e8, 3e8]]}
    conn = sqlite3.connect(db)
    base = datetime(2026, 12, 15, 9, 30, tzinfo=ET)
    conn.executemany(
        "INSERT INTO expiry_maps(symbol, week, source_ts, observed_at, hash, "
        "normalized, raw, comparison) VALUES (?,?,?,?,?,?,?,?)",
        [("QQQ", "2026-12-14", (base + timedelta(seconds=i)).isoformat(),
          (base + timedelta(seconds=i)).isoformat(), f"new{i}", json.dumps(norm),
          "{}", "{}") for i in range(4100)])
    conn.commit()
    conn.close()
    old = build_expiry_history(db, "QQQ", scope="0dte", date="2026-11-30")
    assert old["date"] == "2026-11-30" and len(old["frames"]) == 25


def test_ladder_history_endpoint_scope(tmp_path):
    db = _make_expiry_history_db(tmp_path)
    with make_client(tmp_path, weekly_db=db) as client:
        body = client.get("/api/ladder_history?scope=0dte").json()
        assert body["scope"] == "0dte" and len(body["frames"]) == 25
        # No aggregate archive in the isolated temp dir -> no frames.
        assert not (client.get("/api/ladder_history").json().get("frames") or [])


# ── bars: ET-naive -> UNIX seconds ─────────────────────────────────────────

def test_et_naive_to_epoch_known_values():
    # 2026-11-30 is EST (UTC-5): 09:30 ET == 14:30 UTC.
    assert et_naive_to_epoch("2026-11-30T09:30:00") == 1796049000
    # 2026-07-15 is EDT (UTC-4): 09:30 ET == 13:30 UTC (DST-aware).
    assert et_naive_to_epoch("2026-07-15T09:30:00") == 1784122200
    # Cross-check against zoneinfo, not just hardcoded constants.
    expected = int(datetime(2026, 11, 30, 9, 30, tzinfo=ET).timestamp())
    assert et_naive_to_epoch("2026-11-30T09:30:00") == expected


def test_bars_shape_unix_integer_times(tmp_path):
    bars = bars_cache("2026-11-30", {
        "QQQ": [["2026-11-30T09:30:00", 659.55, 660.1, 659.2, 659.9],
                ["2026-11-30T09:35:00", 659.9, 660.4, 659.7, 660.2]],
        "SPY": [["2026-11-30T09:30:00", 680.0, 680.5, 679.8, 680.3]],
    })
    with make_client(tmp_path, bars=bars) as client:
        body = client.get("/api/bars").json()
        assert body["symbol"] == "QQQ"
        assert body["session"] == "2026-11-30"
        assert body["interval"] == "5m"
        assert body["bars"][0] == {"time": 1796049000, "open": 659.55,
                                   "high": 660.1, "low": 659.2, "close": 659.9}
        assert all(isinstance(b["time"], int) for b in body["bars"])
        # paired ETF is served too, from the same cached frame
        spy = client.get("/api/bars", params={"symbol": "SPY"}).json()
        assert spy["symbol"] == "SPY" and len(spy["bars"]) == 1


def test_bars_interval_switch_and_fallback(tmp_path):
    bars = {
        "5m": {"data": {"bars": {"QQQ": [["2026-11-30T09:30:00", 1, 2, 0.5, 1.5]]},
                        "session": "2026-11-30"}, "at": time.monotonic(), "error": None},
        "1m": {"data": {"bars": {"QQQ": [["2026-11-30T09:30:00", 1, 2, 0.5, 1.5],
                                         ["2026-11-30T09:31:00", 1.5, 2, 1.0, 1.8]]},
                        "session": "2026-11-30"}, "at": time.monotonic(), "error": None},
    }
    with make_client(tmp_path, bars=bars) as client:
        one = client.get("/api/bars", params={"interval": "1m"}).json()
        assert one["interval"] == "1m" and len(one["bars"]) == 2
        bad = client.get("/api/bars", params={"interval": "3m"}).json()
        assert bad["interval"] == "5m" and len(bad["bars"]) == 1


def test_bars_empty_when_not_fetched_yet(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/bars").json()
        assert body["bars"] == []
        assert body["session"] is None
        assert body["fetched_age_s"] is None


def test_bars_skips_malformed_timestamps(tmp_path):
    bars = bars_cache("2026-11-30", {"QQQ": [["not-a-time", 1, 2, 0.5, 1.5],
                                             ["2026-11-30T09:30:00", 1, 2, 0.5, 1.5]]})
    with make_client(tmp_path, bars=bars) as client:
        bars_out = client.get("/api/bars").json()["bars"]
        assert len(bars_out) == 1
        assert bars_out[0]["time"] == 1796049000


# ── static page + launcher constraints ─────────────────────────────────────

def test_page_served_with_vendored_charts(tmp_path):
    with make_client(tmp_path) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "lightweight-charts.standalone.production.js" in r.text
        vendor = ROOT / "src/web/static/vendor/lightweight-charts.standalone.production.js"
        assert vendor.exists() and vendor.stat().st_size > 100_000
        assert client.get("/app.js").status_code == 200
        assert client.get("/style.css").status_code == 200


def test_gtk_launcher_imports_only_stdlib_and_gi():
    """The launcher runs under the SYSTEM python: no project/venv imports."""
    path = ROOT / "scripts/context_web_window.py"
    tree = ast.parse(path.read_text())
    allowed = set(sys.stdlib_module_names) | {"gi"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name in allowed, f"non-stdlib import in GTK launcher: {name}"


def test_vault_tk_window_still_loadable():
    """The archived fallback keeps its repo-root sys.path insert."""
    from src.runner.tools import VAULT, _load

    assert (VAULT / "live_context_window_tk.py").exists()
    assert not (ROOT / "scripts/live_context_window.py").exists()
    module = _load("live_context_window_tk", VAULT)
    assert hasattr(module, "LiveContextWindow")
    assert hasattr(module, "main")


def test_chat_endpoint_requires_a_message(tmp_path):
    with make_client(tmp_path) as client:
        body = client.post("/api/chat", json={"message": "   "}).json()
        assert body["error"] is True


def _canned_chat(monkeypatch, text="ok"):
    from src.data import openrouter

    async def fake_chat(messages, tools=None, **kw):
        return {"role": "assistant", "content": text, "tool_calls": None}

    monkeypatch.setattr(openrouter, "chat_once", fake_chat)


def test_chat_works_with_local_tools_without_mcp_key(tmp_path, monkeypatch):
    # The app's own tools answer even with no GEXfocus MCP key.
    from src.config import settings
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "")
    _canned_chat(monkeypatch, "spot 657.2, flip 656.3")
    with make_client(tmp_path) as client:
        body = client.post("/api/chat", json={"message": "overview?"}).json()
        assert body.get("error") is not True
        assert "657.2" in body["answer"]


def test_chat_history_roundtrip(tmp_path, monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "gexfocus_mcp_api_key", "")
    monkeypatch.setattr(settings, "mcp_chat_db", str(tmp_path / "chat.sqlite"))
    _canned_chat(monkeypatch, "answer")
    with make_client(tmp_path) as client:
        client.post("/api/chat", json={"message": "ISM actual?"})
        h = client.get("/api/chat/history").json()
        assert h["is_today"] is True
        assert [m["role"] for m in h["messages"]] == ["user", "assistant"]
        assert "ISM actual?" in h["messages"][0]["content"]
        d = client.delete("/api/chat/history").json()
        assert d["deleted"] == 2
        assert client.get("/api/chat/history").json()["messages"] == []


def test_section_endpoint_default_and_other_symbol(tmp_path, monkeypatch):
    """One server can serve a section for its own symbol OR another ticker."""
    gex = {**GEX_FILE}
    client = make_client(tmp_path, gex=gex,
                         ladder_history={"frames": [{"t": "09:30", "spot": 640.0,
                                                     "price": 640.0, "ndf": 1e7,
                                                     "ladder": [[640.0, 1e9]]}],
                                         "date": "2026-01-02"})
    default = client.get("/api/section").json()
    assert default["symbol"] == "QQQ" and default["default"] is True
    assert default["gex"]["ladder"] == client.get("/api/state").json()["gex"]["ladder"]
    assert default["series"][0]["price"] == 640.0

    # A DIFFERENT symbol is read from its own files (patched here) and cached.
    calls = []

    def fake_ladder(sym):
        calls.append(sym)
        return {"frames": [{"t": "09:30", "spot": 111.0, "price": 111.0,
                            "ndf": -2e7, "ladder": [[111.0, -5e8]]}],
                "date": "2026-01-02"}

    monkeypatch.setattr("src.data.ladder_history.build_ladder_history", fake_ladder)
    other = client.get("/api/section?symbol=amd").json()
    assert other["symbol"] == "AMD" and other["default"] is False
    assert other["series"][0]["price"] == 111.0
    assert calls == ["AMD"]
    again = client.get("/api/section?symbol=AMD").json()   # served from the TTL cache
    assert calls == ["AMD"] and again["series"] == other["series"]


def test_structure_interval_rth_vs_offhours():
    from zoneinfo import ZoneInfo

    from src.web.dashboard import (
        _STRUCTURE_OFFHOURS_SECONDS,
        _STRUCTURE_RTH_SECONDS,
        _structure_interval,
    )

    et = ZoneInfo("America/New_York")
    # Wednesday 10:30 ET -> RTH (60s); Wednesday 22:00 ET & Saturday -> off-hours (600s)
    rth = _structure_interval(datetime(2026, 12, 16, 10, 30, tzinfo=et))
    night = _structure_interval(datetime(2026, 12, 16, 22, 0, tzinfo=et))
    sat = _structure_interval(datetime(2026, 12, 19, 11, 0, tzinfo=et))
    assert rth == _STRUCTURE_RTH_SECONDS
    assert night == _STRUCTURE_OFFHOURS_SECONDS and sat == _STRUCTURE_OFFHOURS_SECONDS


def test_overlay_structure_attaches_intraday_plan(tmp_path):
    client = make_client(tmp_path, gex=GEX_FILE)
    client.app.state.structure = {
        "available": True, "symbol": "QQQ", "expiration": "2026-12-16",
        "as_of": "2026-12-16T15:00:00+00:00",
        "call_wall_gamma": 665.0, "put_wall_gamma": 650.0,
        "call_wall": 670.0, "put_wall": 645.0, "max_pain": 660.0,
        "flip": 655.0, "max_gamma_strike": 660.0,
        "expected_move": 6.5, "range_min": 650.0, "range_max": 663.0,
        "iv_atm_pct": 24.0, "pcr_vol": 1.1, "pcr_oi": 1.2,
        "sma20": 656.0, "summary_headline": "Supportive",
        "summary_text": "Above flip 655.", "top_pos_bars": [{"strike": 660.0, "total": 1e9}],
        "top_neg_bars": [{"strike": 650.0, "total": -1e9}],
    }
    gex = client.get("/api/state").json()["gex"]
    assert gex["intraday_plan"]["max_pain"] == 660.0
    assert gex["intraday_plan"]["expected_move"] == 6.5
    assert "655.00" in gex["intraday_plan"]["bull"]


def test_session_phase_and_premarket_cadences():
    """Premarket must be alive (the windows stay open) but much slower than RTH."""
    from src.web.dashboard import (
        _BARS_TTL_SECONDS,
        _GREEKS_SECONDS,
        _STRUCTURE_PREMARKET_SECONDS,
        _STRUCTURE_RTH_SECONDS,
        _session_phase,
        _structure_interval,
    )

    def wed(h, m):
        return datetime(2026, 12, 16, h, m, tzinfo=ET)

    assert _session_phase(wed(2, 30)) == "closed"
    assert _session_phase(wed(4, 0)) == "premarket"
    assert _session_phase(wed(9, 29)) == "premarket"
    assert _session_phase(wed(9, 30)) == "rth"
    assert _session_phase(wed(15, 59)) == "rth"
    assert _session_phase(wed(16, 0)) == "closed"
    assert _session_phase(datetime(2026, 12, 19, 11, 0, tzinfo=ET)) == "closed"

    # RTH keeps the established fast cadences; premarket is slower but awake.
    assert _GREEKS_SECONDS["rth"] == 30.0
    assert _GREEKS_SECONDS["premarket"] < _GREEKS_SECONDS["closed"]
    assert _BARS_TTL_SECONDS["premarket"] < _BARS_TTL_SECONDS["closed"]
    # MCP intraday plan: every 30 min premarket, 60s in RTH.
    assert _structure_interval(wed(8, 0)) == _STRUCTURE_PREMARKET_SECONDS == 1800.0
    assert _structure_interval(wed(10, 0)) == _STRUCTURE_RTH_SECONDS == 60.0


def test_bars_entry_never_blanks_a_good_chart():
    """An empty payload must not replace the session already on screen."""
    from src.web.dashboard import _bars_entry

    good = {"data": {"bars": {"SPX": [["2026-12-16T09:30:00", 1, 2, 0.5, 1.5]]},
                     "session": "2026-12-16"}, "at": 1.0, "error": "old"}
    kept = _bars_entry(good, {"bars": {"SPX": []}}, "SPX", 99.0)
    assert kept["data"]["bars"]["SPX"][0][0].startswith("2026-12-16")
    assert kept["at"] == 99.0 and kept["error"] is None

    fresh = _bars_entry(good, {"bars": {"SPX": [["2026-12-17T09:30:00", 1, 2, 0.5, 1.5]]}},
                        "spx", 5.0)
    assert fresh["data"]["bars"]["SPX"][0][0].startswith("2026-12-17")

    init = _bars_entry(None, {"bars": {"SPX": []}}, "SPX", 5.0)
    assert init["data"]["bars"]["SPX"] == []


def test_last_rth_session_drops_overnight_carryover():
    """Archive frames run 04:00-20:00 with a stale overnight print; keep RTH."""
    from scripts.live_context import _last_rth_session

    junk = [("2026-12-17T01:05:00", 6900, 6900, 6900, 6900),
            ("2026-12-16T09:35:00", 6890, 6895, 6888, 6894),
            ("2026-12-16T15:55:00", 6894, 6899, 6893, 6898),
            ("2026-12-15T12:00:00", 6800, 6810, 6790, 6805)]
    kept = _last_rth_session(junk)
    assert [b[0] for b in kept] == ["2026-12-16T09:35:00", "2026-12-16T15:55:00"]
    assert _last_rth_session([("2026-12-17T01:05:00", 1, 1, 1, 1)]) == []


def test_greeks_endpoint_serves_a_sections_own_symbol(tmp_path, monkeypatch):
    """A section must not draw the server symbol's DEX/VANNA/CHARM bars."""
    from src.web import dashboard as dash

    client = make_client(tmp_path, gex=GEX_FILE)
    server_greeks = {"maps": {"gex": {"bars": [[600, 1]]}}, "at": 0.0, "error": None}
    client.app.state.greeks = server_greeks
    assert client.get("/api/greeks").json()["maps"] == server_greeks["maps"]

    calls = []

    def fake_fetch(sym):
        calls.append(sym)
        return {"maps": {"delta": {"bars": [[7000, 2]]}}, "error": None}

    monkeypatch.setattr(dash, "fetch_greeks_maps", fake_fetch)
    other = client.get("/api/greeks?symbol=spx").json()
    assert other["symbol"] == "SPX" and other["maps"]["delta"]["bars"] == [[7000, 2]]
    assert calls == ["SPX"]
    again = client.get("/api/greeks?symbol=SPX").json()   # served from the TTL cache
    assert again["maps"] == other["maps"] and calls == ["SPX"]


def test_section_bars_do_not_steer_the_background_loop(tmp_path):
    """/api/bars?symbol=OTHER&interval=1m must not switch the window's interval."""
    client = make_client(tmp_path, gex=GEX_FILE, bars={})
    client.get("/api/bars?interval=1m")
    assert client.app.state.bars_interval == "1m"
    client.get("/api/bars?symbol=SPX&interval=5m")
    assert client.app.state.bars_interval == "1m"


def test_ladder_history_cadence_is_live_in_rth():
    from src.web.dashboard import _HISTORY_SECONDS

    assert _HISTORY_SECONDS["rth"] == 60.0
    assert _HISTORY_SECONDS["premarket"] < _HISTORY_SECONDS["closed"]


def test_entry_card_saves_locally_and_computes_r(tmp_path, monkeypatch):
    """The pre-trade card is written before the entry, with the exit plan."""
    from src.config import settings

    monkeypatch.setattr(settings, "entry_cards_dir", str(tmp_path / "cards"))
    monkeypatch.setattr(settings, "gexfocus_journal_url", "")
    client = make_client(tmp_path, gex=GEX_FILE)

    bad = client.post("/api/entry_card", json={"side": "LONG", "trigger": 1}).json()
    assert bad["ok"] is False and "CALL or PUT" in bad["error"]
    same = client.post("/api/entry_card",
                       json={"side": "CALL", "trigger": 6900, "invalidation": 6900}).json()
    assert same["ok"] is False

    ok = client.post("/api/entry_card", json={
        "symbol": "SPX", "side": "CALL", "trigger": 6900.0, "invalidation": 6894.0,
        "target1": 6912.0, "contract": "SPXW 0DTE C 6900", "size": 2,
        "risk_usd": 300, "exit_rule": "close below 6894", "setup": "flip retest",
    }).json()
    assert ok["ok"] is True
    card = ok["card"]
    assert card["side"] == "CALL" and card["risk_pts"] == 6.0
    assert card["r_target1"] == 2.0          # 12 pts of room / 6 pts of risk
    assert ok["remote"]["skipped"]         # no vendor URL configured
    assert Path(ok["path"]).exists()
    assert oct(Path(ok["path"]).stat().st_mode)[-3:] == "600"

    listed = client.get("/api/entry_cards").json()
    assert listed["cards"][-1]["contract"] == "SPXW 0DTE C 6900"


def test_entry_card_forwards_to_a_configured_journal(tmp_path, monkeypatch):
    """When a journal URL exists the card is POSTed there too (never blocking)."""
    import httpx

    from src.config import settings

    monkeypatch.setattr(settings, "entry_cards_dir", str(tmp_path / "cards"))
    monkeypatch.setattr(settings, "gexfocus_journal_url", "https://journal.example/x")
    monkeypatch.setattr(settings, "gexfocus_journal_token", "")
    seen = {}

    class Resp:
        status_code = 201
        text = "created"

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update({"url": url, "json": json, "headers": headers})
        return Resp()

    monkeypatch.setattr(httpx, "post", fake_post)
    client = make_client(tmp_path, gex=GEX_FILE)
    out = client.post("/api/entry_card", json={
        "symbol": "QQQ", "side": "PUT", "trigger": 660.0, "invalidation": 662.0,
    }).json()
    assert out["ok"] is True and out["remote"]["status"] == 201
    assert seen["url"] == "https://journal.example/x"
    assert seen["json"]["ticker"] == "QQQ" and seen["json"]["direction"] == "put"
    assert seen["json"]["stop"] == 662.0

    # "save" (no_remote) must not touch the vendor at all
    seen.clear()
    again = client.post("/api/entry_card", json={
        "symbol": "QQQ", "side": "PUT", "trigger": 660.0, "invalidation": 662.0,
        "no_remote": True}).json()
    assert again["ok"] is True and seen == {}


def test_prefs_are_mirrored_server_side(tmp_path, monkeypatch):
    """The layout must not depend on the page origin (port), so it also lives on disk."""
    from src.config import settings

    monkeypatch.setattr(settings, "web_prefs_dir", str(tmp_path / "prefs"))
    client = make_client(tmp_path, gex=GEX_FILE)
    assert client.get("/api/prefs").json()["prefs"] == {}

    rows = [["sec-alerts", "read-panel"], ["ladder-panel", "gex-panel"]]
    out = client.post("/api/prefs", json={"symbol": "spx",
                                          "prefs": {"SPX.ctxweb.rows": rows}}).json()
    assert out["ok"] is True and out["symbol"] == "SPX"

    got = client.get("/api/prefs?symbol=SPX").json()
    assert got["prefs"]["SPX.ctxweb.rows"] == rows
    path = Path(settings.web_prefs_dir) / "SPX.json"
    assert path.exists() and oct(path.stat().st_mode)[-3:] == "600"

    assert client.post("/api/prefs", json={"symbol": "SPX", "prefs": []}).json()["ok"] is False


def test_structure_retention_keeps_the_plan_through_a_bad_poll():
    """A failed/partial MCP poll must not blank the plan or its levels."""
    from src.web.dashboard import _merge_structure, _overlay_structure

    good = {"available": True, "flip": 7150.0, "call_wall_gamma": 7175.0,
            "put_wall_gamma": 7130.0, "max_pain": 7265.0, "call_wall": 7165.0,
            "put_wall": 6950.0, "sma20": 7171.0, "spot": 7162.0,
            "top_pos_bars": [{"strike": 7175.0, "total": 1e9}],
            "top_neg_bars": [{"strike": 7130.0, "total": -1e9}],
            "as_of": "2026-12-17T17:40:00+00:00"}
    gex = {"available": True, "price": 7162.0}
    _overlay_structure(gex, good)
    plan = gex["intraday_plan"]
    assert plan["bull"].startswith("hold > 7150") and "retained" not in plan

    failed = _merge_structure(good, {"available": False, "error": "timeout"})
    assert failed["flip"] == 7150.0 and failed["call_wall"] == 7165.0
    assert failed["stale"] is True and failed["available"] is True

    gex2 = {"available": True, "price": 7162.0}
    _overlay_structure(gex2, failed)
    assert gex2["intraday_plan"]["bull"].startswith("hold > 7150")
    assert gex2["intraday_plan"].get("retained") is True
    assert gex2.get("structure_stale") is True


def test_structure_partial_payload_fills_from_the_previous_copy():
    from src.web.dashboard import _merge_structure

    prev = {"available": True, "flip": 7150.0, "call_wall": 7165.0,
            "put_wall": 6950.0, "at": 1.0}
    # The vendor sometimes answers without the level fields; that produced
    # "MCP PLAN [unknown]" with BULL/BEAR "—".
    partial = _merge_structure(prev, {"available": True, "spot": 7160.0, "flip": None,
                                      "call_wall": None, "put_wall": None})
    assert partial["flip"] == 7150.0 and partial["call_wall"] == 7165.0
    assert partial["stale"] is False           # this poll DID answer


def test_backfill_button_endpoint_runs_and_reports(tmp_path, monkeypatch):
    """The GEX panel's backfill button repairs the aggregate ladder + NDF."""
    import subprocess
    import time

    class Done:
        returncode = 0
        stdout = ("backfill SPX:\n  2026-12-17: merged +165 "
                  "(kept 67, dropped 3934 stale, flow 123)")
        stderr = ""

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    client = make_client(tmp_path, gex=GEX_FILE)
    assert client.get("/api/backfill").json()["running"] is False

    out = client.post("/api/backfill", json={"days": 2}).json()
    assert out["ok"] is True and out["days"] == 2
    for _ in range(80):
        state = client.get("/api/backfill").json()
        if not state.get("running"):
            break
        time.sleep(0.05)
    assert state["running"] is False and state["ok"] is True
    assert "merged +165" in state["output"]
    assert any("scripts/gex_backfill.py" in str(c) for c in calls)
    assert any("--merge" in str(c) for c in calls)


def test_ws_max_gamma_dot_persists_across_reloads(tmp_path):
    """The gold WS dot holds the last strike instead of blinking out.

    It must survive (a) a poll that drops the field, (b) a page reload / server
    restart (disk memo), and must NOT resurrect a strike from a previous session
    or one older than 30 minutes.
    """
    import json as _json
    import time as _time

    from src.web.dashboard import _stream_maxg_value

    memo = tmp_path / "stream_maxg_QQQ.json"
    client = make_client(tmp_path, gex=GEX_FILE)
    client.app.state.stream_maxg_path = memo
    gex_path = client.app.state.gex_path

    # 1. A stream value present with no MCP structure: still exposed as the dot.
    gex_path.write_text(_json.dumps({**GEX_FILE, "max_gamma_strike": 694.0}))
    gex = client.get("/api/state").json()["gex"]
    assert gex["max_gamma_strike_stream"] == 694.0
    assert not gex.get("stream_maxg_stale")
    assert memo.exists()          # persisted for the next reload

    # 2. The next poll drops the field: the last strike is KEPT, flagged.
    gex_path.write_text(_json.dumps({**GEX_FILE, "max_gamma_strike": None}))
    gex = client.get("/api/state").json()["gex"]
    assert gex["max_gamma_strike_stream"] == 694.0
    assert gex["stream_maxg_stale"] is True
    assert gex["stream_maxg_age_s"] >= 0

    # 3. A brand-new server (reload/restart) reads the disk memo instead of
    #    opening with no dot at all.
    reloaded = make_client(tmp_path, gex={**GEX_FILE, "max_gamma_strike": None})
    reloaded.app.state.stream_maxg_path = memo
    fresh = reloaded.get("/api/state").json()["gex"]
    assert fresh["max_gamma_strike_stream"] == 694.0
    assert fresh["stream_maxg_stale"] is True

    # 4. Never carry a strike from a previous session.
    old = {"k": 6975.0, "ts": _time.time() - 26 * 3600}
    memo.write_text(_json.dumps(old))
    stale_app = make_client(tmp_path, gex={**GEX_FILE, "max_gamma_strike": None})
    stale_app.app.state.stream_maxg_path = memo
    assert stale_app.get("/api/state").json()["gex"].get("max_gamma_strike_stream") is None

    # 5. ...nor one older than the age cap inside the same session.
    import datetime as _dt

    clock = _time.time()
    app_like = type("App", (), {})()
    app_like.state = type("St", (), {"symbol": "QQQ"})()
    aged_path = tmp_path / "aged.json"
    aged_path.write_text(_json.dumps({"k": 700.0, "ts": clock - 3600}))
    got = _stream_maxg_value(
        app_like, None, now=clock, path=aged_path, symbol="QQQ",
        et_date=_dt.datetime.fromtimestamp(clock, ET).date())
    assert got == (None, False, None)


def test_section_returns_its_own_scanner_levels(tmp_path, monkeypatch):
    """A SPX section must not print the server symbol's level grid."""
    from src.web import dashboard as dash

    async def fake_levels(app, sym):
        if sym.upper() == "SPX":
            return [{"name": "GEX MAX GAMMA", "price": 7180.0, "kind": "GEX_MAX_GAMMA"}]
        return []

    monkeypatch.setattr(dash, "_scanner_levels_for", fake_levels)
    client = make_client(tmp_path, gex=GEX_FILE,
                         ladder_history={"frames": [], "date": "2026-12-17"})
    sec = client.get("/api/section?symbol=SPX").json()
    assert sec["levels"] == [{"name": "GEX MAX GAMMA", "price": 7180.0,
                              "kind": "GEX_MAX_GAMMA"}]
    own = client.get("/api/section").json()
    assert own["levels"] == []


def test_parse_expiry_scope_grammar():
    from src.data.ladder_history import parse_expiry_scope

    day = datetime(2026, 11, 30, tzinfo=ET).date()     # Monday
    exps = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
            "2026-12-04", "2026-12-07"]
    assert parse_expiry_scope("0dte", day, exps) == [0]
    assert parse_expiry_scope("1dte", day, exps) == [1]
    assert parse_expiry_scope("2dte", day, exps) == [2]
    assert parse_expiry_scope("dte:0,1", day, exps) == [0, 1]
    assert parse_expiry_scope("dte:1,3", day, exps) == [1, 3]
    assert parse_expiry_scope("week", day, exps) == [0, 1, 2, 3, 4]  # thru Fri
    assert parse_expiry_scope("exp:2026-12-02,2026-12-03", day, exps) == [2, 3]
    # Never silently substitute another expiry.
    assert parse_expiry_scope("0dte", day, exps[1:]) == []
    assert parse_expiry_scope("99dte", day, exps) == []
    assert parse_expiry_scope("aggregate", day, exps) == []


def test_expiry_history_supports_multi_expiry_scopes(tmp_path):
    from src.data.ladder_history import build_expiry_history
    db = _make_expiry_history_db(tmp_path)
    one = build_expiry_history(db, "QQQ", scope="1dte")
    assert one["date"] == "2026-11-30" and len(one["frames"]) == 25
    assert one["frames"][0]["ladder"] == [[660.0, 2e8], [665.0, -1e8]]
    assert one["expiries"] == ["2026-12-01"]
    both = build_expiry_history(db, "QQQ", scope="dte:0,1")
    assert both["frames"][0]["ladder"] == [[660.0, 1e9 + 2e8],
                                           [665.0, -2e9 - 1e8]]
    assert both["expiries"] == ["2026-11-30", "2026-12-01"]
    exp = build_expiry_history(db, "QQQ", scope="exp:2026-12-02,2026-12-03")
    assert exp["frames"][0]["ladder"] == [[660.0, 3e8 + 4e8],
                                          [665.0, -1e8 - 1e8]]
    assert exp["available_expiries"][0] == "2026-11-30"


def test_expiry_ladder_endpoint_scopes(tmp_path):
    db = _make_weekly_db(tmp_path)
    with make_client(tmp_path, weekly_db=db) as client:
        z = client.get("/api/expiry_ladder?scope=0dte").json()
        assert z["available"] is True and z["scope"] == "0dte"
        assert z["ladder"] == [{"strike": 660.0, "total": 1.0e9},
                               {"strike": 665.0, "total": -2.0e9}]
        assert len(z["available_expiries"]) == 3
        one = client.get("/api/expiry_ladder?scope=1dte").json()
        assert one["expiries"] == [z["available_expiries"][1]]
        assert one["ladder"][0] == {"strike": 660.0, "total": 5.0e8}
        both = client.get("/api/expiry_ladder?scope=dte:0,1").json()
        assert both["ladder"][0]["total"] == 1.0e9 + 5.0e8
        assert both["ladder"][1]["total"] == -2.0e9 - 1.0e8
        bad = client.get("/api/expiry_ladder?scope=7dte").json()
        assert bad["available"] is False and "reason" in bad


def test_ladder_history_endpoint_accepts_new_scopes(tmp_path):
    db = _make_expiry_history_db(tmp_path)
    with make_client(tmp_path, weekly_db=db) as client:
        one = client.get("/api/ladder_history?scope=1dte").json()
        assert one["scope"] == "1dte" and len(one["frames"]) == 25
        assert one["frames"][0]["ladder"] == [[660.0, 2e8], [665.0, -1e8]]
        exp = client.get("/api/ladder_history?scope=exp:2026-12-02").json()
        assert exp["frames"][0]["ladder"][0][1] == 3e8
