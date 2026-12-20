"""Local chat tools: read our own ladder/history/heatmap/price/move data."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.data import chat_tools as ct

ET = ZoneInfo("America/New_York")


def _today(hm: str) -> str:
    d = datetime.now(ET).date()
    h, m = (int(x) for x in hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET).isoformat()


def test_gex_overview_reads_live_map(tmp_path, monkeypatch):
    p = tmp_path / "gex_live_QQQ.json"
    p.write_text(json.dumps({
        "price": 657.2, "net_gex": -1.5, "flip": 656.3, "fep": 650.0,
        "call_wall_gamma": 660.0, "put_wall_gamma": 653.0, "max_gamma_strike": 657.0,
        "ndf": -55e6, "net_call_premium": -21e6, "net_put_premium": 58e6,
        "net_premium_0dte": 18e6, "regime": "negative",
        "ladder": [{"strike": 657.0, "total": -1.1e9, "calls": 0.1e9, "puts": -1.2e9},
                   {"strike": 660.0, "total": 0.9e9, "calls": 1.0e9, "puts": -0.1e9}]}))
    monkeypatch.setattr(ct, "_live_path", lambda s: p)
    o = ct.gex_overview("QQQ")
    assert o["spot"] == 657.2 and o["flip"] == 656.3
    assert o["ndf_musd"] == -55.0
    assert {b["strike"] for b in o["near_strikes"]} == {657.0, 660.0}


def test_gex_history_and_price_from_archive(tmp_path, monkeypatch):
    arch = tmp_path / "gex_archive_QQQ_today.jsonl"
    rows = []
    for hm, px, flip in (("11:00", 660.0, 659.4), ("11:30", 658.0, 658.0),
                         ("12:00", 657.0, 657.7)):
        rows.append(json.dumps({"ts": _today(hm), "price": px, "net_gex": -1.0,
                                "flip": flip, "call_wall_gamma": 660.0}))
    arch.write_text("\n".join(rows))
    monkeypatch.setattr(ct, "_archive_path", lambda s: arch)
    h = ct.gex_history("QQQ", minutes=1440)
    assert h["spot_first"] == 660.0 and h["spot_last"] == 657.0
    assert h["flip_first"] == 659.4 and h["flip_last"] == 657.7
    assert h["spot_min"] == 657.0 and h["spot_max"] == 660.0
    pw = ct.price_window("QQQ", minutes=1440)
    assert pw["change"] == -3.0 and pw["last"] == 657.0


def test_moves_news_reads_state_log(tmp_path, monkeypatch):
    log = tmp_path / "context_state.jsonl"
    log.write_text(json.dumps({"move_news": [
        {"symbol": "QQQ", "start": _today("12:10"), "end": _today("12:40"),
         "points": -2.98, "atr_multiple": 2.1, "direction": "down",
         "headlines": [{"published": _today("12:12"), "source": "Reuters",
                        "title": "Wall St slides as Nvidia fuels AI jitters"}]}]}))
    monkeypatch.setattr(ct, "_state_log", lambda day=None: log)
    out = ct.moves_news(hours=24)
    assert out["moves"][0]["points"] == -2.98
    assert "Nvidia" in out["moves"][0]["headlines"][0]["title"]


def _heatmap_db(tmp_path):
    import sqlite3
    db = tmp_path / "gex_weekly.sqlite"
    today = datetime.now(ET).date()
    later = (today + timedelta(days=3)).isoformat()
    norm = {"symbol": "QQQ", "spot": 657.0, "unit": "dollar_gex_1pct",
            "expirations": [today.isoformat(), later],
            "strikes": [655.0, 657.0, 660.0],
            "matrix": [[-5e8, 1e8], [1.2e9, 1e8], [4e8, 1e8]]}
    norm_old = {"symbol": "QQQ", "spot": 660.0, "unit": "dollar_gex_1pct",
                "expirations": [today.isoformat(), later],
                "strikes": [655.0, 657.0, 660.0],
                "matrix": [[-5e8, 1e8], [2e8, 1e8], [4e8, 1e8]]}
    now = datetime.now(ET)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE expiry_maps(id INTEGER PRIMARY KEY, symbol TEXT, "
                 "week TEXT, source_ts TEXT, observed_at TEXT, hash TEXT, "
                 "normalized TEXT, raw TEXT, comparison TEXT)")
    for observed, n in ((now.isoformat(), norm),
                        ((now - timedelta(minutes=40)).isoformat(), norm_old)):
        conn.execute("INSERT INTO expiry_maps(symbol, week, source_ts, observed_at, "
                     "hash, normalized, raw, comparison) VALUES (?,?,?,?,?,?,?,?)",
                     ("QQQ", "2026-12-01", observed, observed, "h",
                      json.dumps(n), "{}", "{}"))
    conn.commit()
    conn.close()
    return db


def test_expiry_heatmap_gamma_and_shifts(tmp_path):
    db = _heatmap_db(tmp_path)
    h = ct.expiry_heatmap("QQQ", scope="0dte", db=str(db))
    gamma = h["gamma"]
    top = {p["strike"]: p["bn"] for p in gamma["top_positive"]}
    assert top[657.0] == 1.2 and top[660.0] == 0.4
    assert gamma["net_bn"] == 1.1  # -0.5 + 1.2 + 0.4
    # 657 gained +1.0bn vs the ~40m-earlier row (shift_min default 15 still reaches it)
    shifts = {s["strike"]: s["delta_musd"] for s in h["gamma_shift_musd"]}
    assert h["shift_min"] == 15 and shifts.get(657.0) == 1000.0


def test_local_dispatch_and_schema_names():
    names = {t["function"]["name"] for t in ct.local_tool_schemas()}
    assert names == {"gex_overview", "gex_history", "price_window",
                     "gamma_shifts", "expiry_heatmap", "moves_news"}
    assert ct.call_local("nope", {})["error"].startswith("unknown tool")


def test_gamma_shifts_finds_the_blinking_strikes(tmp_path, monkeypatch):
    arch = tmp_path / "gex_archive_QQQ_today.jsonl"
    rows = [
        json.dumps({"ts": _today("11:00"), "price": 655.0,
                    "ladder": [{"strike": 655.0, "total": -0.2e9},
                               {"strike": 660.0, "total": 0.1e9}]}),
        json.dumps({"ts": _today("11:05"), "price": 654.5,
                    "ladder": [{"strike": 655.0, "total": -1.5e9},
                               {"strike": 660.0, "total": 0.1e9}]}),
    ]
    arch.write_text("\n".join(rows))
    monkeypatch.setattr(ct, "_archive_path", lambda s: arch)
    g = ct.gamma_shifts("QQQ", lookback_min=30, window_min=5, threshold_bn=0.1)
    top = {x["strike"]: x for x in g["top_gainers"]}
    assert 655.0 in top                       # 0.2 -> 1.5 bn growth fired
    assert top[655.0]["last_t"] == "11:05"
    assert top[655.0]["last_spot"] == 654.5
    assert 660.0 not in top                   # flat strike did not blink


def test_expiry_heatmap_vanna_charm_via_live_fetch(tmp_path, monkeypatch):
    today = datetime.now(ET).date().isoformat()
    later = (datetime.now(ET).date() + timedelta(days=3)).isoformat()

    def fake_live(symbol, greek):
        return ([today, later], [654.0, 655.0],
                [[1e8, 2e8], [-3e8, 1e8]])

    monkeypatch.setattr(ct, "_live_greek", fake_live)
    h = ct.expiry_heatmap("QQQ", scope="0dte", greeks="vanna", db="/nonexistent.sqlite")
    assert h["vanna"]["top_positive"][0]["strike"] == 654.0
    assert h["vanna"]["top_negative"][0]["strike"] == 655.0
