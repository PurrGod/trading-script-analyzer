"""Swing positioning data: expiry discovery, gamma/delta exposure aggregation."""

import json
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

ET = ZoneInfo("America/New_York")


def _payload(spot, expiry, dte, gamma, delta):
    return {
        "ticker": "SPX", "timestamp": "2026-12-18T15:00:00-05:00",
        "expiration_target": expiry, "expiration_used": expiry,
        "warning_message": None, "current_price": spot,
        "gex_unit": "dollar_gex_1pct",
        "gamma_bars": [{"strike": s, "calls": c, "puts": p, "total": c + p,
                        "gross": abs(c) + abs(p)} for s, c, p in gamma],
        "delta_bars": [{"strike": s, "calls": c, "puts": p, "total": c - p}
                       for s, c, p in delta],
        "gamma": {"zero_gamma": spot - 10, "gamma_flip": spot - 10,
                  "max_gamma_used": gamma[0][0], "max_gamma_levels": {"net": gamma[0][0]}},
        "delta": {"net_total": sum(c - p for _, c, p in delta)},
        "levels": {"call_wall": gamma[0][0], "put_wall": gamma[-1][0],
                   "max_pain": spot, "put_call_volume_ratio": 0.5},
        "expected_move": {"atm_iv_percent": 20.0, "expected_move_abs": 50.0,
                          "expected_move_percent": 0.7, "days_to_expiration": dte},
        "ratios": {"put_call_volume_ratio": 0.5, "put_call_open_interest_ratio": 0.4},
        "metrics": {"option_volume": 1000},
        "ohlc": [],
    }


def _make_matrix_db(tmp_path, symbol, today):
    """Tiny expiry_maps table with one mapa_gamma row (2 expiries × 2 strikes)."""
    e1 = (today + timedelta(days=3)).isoformat()
    e2 = (today + timedelta(days=4)).isoformat()
    db = tmp_path / "weekly.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE expiry_maps(id INTEGER PRIMARY KEY, symbol TEXT, week TEXT, "
        "source_ts TEXT, observed_at TEXT, hash TEXT, normalized TEXT, raw TEXT, "
        "comparison TEXT)")
    norm = {"symbol": symbol, "spot": 7300.0, "unit": "dollar_gex_1pct",
            "expirations": [e1, e2], "strikes": [7290.0, 7300.0],
            "matrix": [[1e9, 2e9], [-3e9, 4e9]]}
    conn.execute(
        "INSERT INTO expiry_maps(symbol, week, source_ts, observed_at, hash, "
        "normalized, raw, comparison) VALUES (?,?,?,?,?,?,?,?)",
        (symbol, "2026-12-18", "2026-12-18T15:00:00+00:00",
         "2026-12-18T15:00:01+00:00", "h", json.dumps(norm), "{}", "{}"))
    conn.commit()
    conn.close()
    return db, e1, e2


def _reset_caches():
    import src.data.swing_source as ss
    ss._DATA_CACHE.clear()
    ss._META_CACHE.clear()
    ss._DISCOVERY.clear()


def test_shape_swing_conventions_and_totals():
    from src.data.swing_source import _shape_swing

    p = _payload(7300.0, "2026-12-21", 3,
                 gamma=[(7290.0, 5e8, -2e8), (7300.0, 1e8, -4e8)],
                 delta=[(7290.0, 1000.0, 200.0), (7300.0, 800.0, 500.0)])
    s = _shape_swing(p, "2026-12-21", 3)
    assert s["available"] is True
    assert s["net_gex"] == 5e8 - 2e8 + 1e8 - 4e8
    assert s["call_gex"] == 6e8 and s["put_gex"] == -6e8
    # delta: calls are positive magnitude, puts are positive magnitude,
    # vendor total = calls - puts; net_delta uses vendor net_total.
    assert s["net_delta"] == 1100.0          # 1800 - 700
    assert s["call_delta"] == 1800.0 and s["put_delta"] == 700.0
    assert s["max_gamma_strike"] == 7290.0
    assert [b["strike"] for b in s["gamma_bars"]] == [7290.0, 7300.0]
    assert s["levels"]["call_wall"] == 7290.0
    assert "expected_move" in s and "ohlc" not in s


def test_catalog_discovers_farther_expiries_and_summaries(tmp_path, monkeypatch):
    import src.data.swing_source as ss

    _reset_caches()
    today = datetime.now(ET).date()
    db, e1, e2 = _make_matrix_db(tmp_path, "SPX", today)
    # expiry schedule beyond the matrix two: +10, +11, +18, +25
    schedule = [today + timedelta(days=d) for d in (3, 4, 10, 11, 18, 25)]
    used_calls = []

    def fake_get(symbol, dte, base, key):
        used_calls.append(dte)
        target = today + timedelta(days=dte)
        for d in schedule:
            if d >= target:
                iso = d.isoformat()
                return _payload(7300.0, iso, dte,
                                gamma=[(7300.0, 10.0, -4.0)],
                                delta=[(7300.0, 5.0, 2.0)])
        return None

    monkeypatch.setattr(ss, "_swing_get", fake_get)
    cat = ss.expiry_catalog("SPX", horizon_days=14, today=today,
                            db_path=db, base_url="x", api_key="k",
                            ref_date=today)
    dates = [e["date"] for e in cat["expiries"]]
    assert dates == sorted(dates)
    assert {e1, e2}.issubset(set(dates))
    assert any((date.fromisoformat(d) - today).days == 10 for d in dates)
    assert all(e["source"] == "swing" for e in cat["expiries"])
    assert cat["spot"] == 7300.0
    # every entry carries a swing-scope net gamma (not the matrix number)
    assert all(e["net_gex"] is not None for e in cat["expiries"])
    # discovery walked only the missing expiries (not one call per calendar day)
    assert len(used_calls) <= 10
    # second call uses caches (no extra vendor calls)
    n = len(used_calls)
    ss.expiry_catalog("SPX", horizon_days=14, today=today,
                      db_path=db, base_url="x", api_key="k", ref_date=today)
    assert len(used_calls) == n


def test_positioning_merges_selected_expiries(monkeypatch):
    import src.data.swing_source as ss

    _reset_caches()
    today = datetime.now(ET).date()
    e1 = (today + timedelta(days=3)).isoformat()
    e2 = (today + timedelta(days=10)).isoformat()

    def fake_get(symbol, dte, base, key):
        target = today + timedelta(days=dte)
        if target <= today + timedelta(days=3):
            return _payload(7300.0, e1, dte,
                            gamma=[(7290.0, 5e8, -2e8), (7300.0, 1e8, -3e8)],
                            delta=[(7290.0, 1000.0, 200.0)])
        return _payload(7300.0, e2, dte,
                        gamma=[(7290.0, 1e8, 0.5e8), (7310.0, -2e8, -1e8)],
                        delta=[(7290.0, 300.0, 100.0), (7310.0, 50.0, 400.0)])

    monkeypatch.setattr(ss, "_swing_get", fake_get)
    res = ss.positioning("SPX", [e2, e1, e1, "bad"], today=today,
                         db_path="/nonexistent", base_url="x", api_key="k",
                         ref_date=today)
    assert res["selected"] == [e1, e2]
    assert len(res["per_expiry"]) == 2
    c = res["combined"]
    assert c["net_gex"] == (5e8 - 2e8 + 1e8 - 3e8) + (1e8 + 0.5e8 - 2e8 - 1e8)
    g7290 = next(b for b in c["gamma_bars"] if b["strike"] == 7290.0)
    assert g7290["calls"] == 6e8
    assert g7290["puts"] == -1.5e8
    assert g7290["total"] == 4.5e8
    d7290 = next(b for b in c["delta_bars"] if b["strike"] == 7290.0)
    assert d7290["calls"] == 1300.0 and d7290["puts"] == 300.0
    assert d7290["total"] == 1000.0
    assert c["net_delta"] == (1000.0 - 200.0) + (300.0 - 100.0) + (50.0 - 400.0)
    assert res["spot"] == 7300.0
    # empty selection is a clean empty response, not an error
    empty = ss.positioning("SPX", [], today=today, base_url="x", api_key="k")
    assert empty["selected"] == [] and empty["combined"]["gamma_bars"] == []


def test_swing_app_endpoints(monkeypatch):
    import src.data.swing_source as ss
    from src.web.swing_app import create_app

    seen = {}

    def fake_catalog(symbol, horizon_days=21):
        seen["catalog"] = (symbol, horizon_days)
        return {"symbol": symbol, "today": "2026-12-18", "spot": 7300.0,
                "expiries": [{"date": "2026-12-21", "dte": 3, "net_gex": 1.0}]}

    def fake_positioning(symbol, expiries):
        seen["positioning"] = (symbol, expiries)
        return {"symbol": symbol, "selected": expiries, "per_expiry": [],
                "combined": {"gamma_bars": [], "delta_bars": []}}

    monkeypatch.setattr(ss, "expiry_catalog", fake_catalog)
    monkeypatch.setattr(ss, "positioning", fake_positioning)
    client = TestClient(create_app())
    assert client.get("/api/health").json() == {"status": "ok"}
    cat = client.get("/api/swing/expiries?symbol=spx&days=14").json()
    assert cat["symbol"] == "SPX" and seen["catalog"] == ("SPX", 14)
    pos = client.get("/api/swing/positioning?symbol=spx&expiries=2026-12-21,2026-12-28").json()
    assert pos["selected"] == ["2026-12-21", "2026-12-28"]
    assert seen["positioning"] == ("SPX", ["2026-12-21", "2026-12-28"])
    # page served
    page = client.get("/swing.html")
    assert page.status_code == 200 and "Swing Positioning" in page.text


def test_dte_uses_vendor_utc_reference_date(monkeypatch):
    """After 19:00 ET the vendor's dte reference date is the next UTC date.

    Verified live 2026-12-18 19:02 ET: dte=2 -> 12-21, dte=3 -> 12-22.  Using
    the ET date (12-18) made every request resolve to the day AFTER the
    requested expiry (the UI showed "vendor returned 22, not 21").
    """
    import src.data.swing_source as ss

    _reset_caches()
    today_et = date(2026, 12, 18)      # Friday session
    ref = date(2026, 12, 19)           # 00:0x UTC Saturday (after 19:00 ET)
    expiry = "2026-12-21"
    seen = []

    def fake_get(sym, dte, base, key):
        seen.append(dte)
        if dte == 2:
            return _payload(7300.0, "2026-12-21", 3,
                            gamma=[(7300.0, 1.0, -0.5)],
                            delta=[(7300.0, 1.0, 0.5)])
        if dte == 3:
            return _payload(7300.0, "2026-12-22", 4,
                            gamma=[(7300.0, 1.0, -0.5)],
                            delta=[(7300.0, 1.0, 0.5)])
        return None

    monkeypatch.setattr(ss, "_swing_get", fake_get)
    d = ss.fetch_expiry_data("SPX", expiry, today=today_et, base_url="x",
                             api_key="k", ref_date=ref)
    assert seen == [2]                 # NOT 3 (the ET-date offset)
    assert d["available"] is True and d["expiration_used"] == "2026-12-21"
    # Display DTE is still measured from the ET trading date.
    assert d["dte"] == 3
