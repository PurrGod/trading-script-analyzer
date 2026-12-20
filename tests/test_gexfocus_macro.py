"""GEXfocus MCP calendar: tolerant extraction, normalisation, SQLite upsert."""

import json

from src.data import gexfocus_macro as gm

# ── extraction / normalisation ────────────────────────────────────────────


def test_extract_calendar_finds_nested_list_and_maps_fields():
    raw = {"yield_curve": {"spread": 0.2},
           "economic_calendar": [
               {"title": "ISM Services PMI", "date": "2026-12-03T10:00:00-05:00",
                "impact": "High", "forecast": "54.6", "previous": "54.5",
                "actual": "55.8"},
               {"title": "NFP", "date": "2026-12-04", "time": "08:30",
                "impact": "medium", "forecast": "200K"}]}
    evs = gm.extract_calendar(raw)
    assert len(evs) == 2
    ism = evs[0]
    assert ism["name"] == "ISM Services PMI"
    assert ism["date"] == "2026-12-03" and ism["time"] == "10:00 ET"
    assert ism["impact"] == "high" and ism["actual"] == "55.8"
    nfp = evs[1]
    assert nfp["date"] == "2026-12-04" and nfp["time"] == "03:30 ET"
    assert nfp["forecast"] == "200K" and nfp["actual"] == ""
    # A bare/naive vendor time is UTC (verified against the live feed: a 10-yr
    # auction listed 18:00 = 13:00 ET), so 08:30 UTC is 03:30 ET.


def test_extract_calendar_handles_spanish_keys():
    raw = {"macro": {"calendario": [
        {"evento": "Solicitudes de desempleo", "fecha": "2026-12-03",
         "hora": "08:30", "impacto": "alto", "prevision": "195K",
         "anterior": "191K", "real": "181K"}]}}
    evs = gm.extract_calendar(raw)
    assert len(evs) == 1
    e = evs[0]
    assert e["name"] == "Solicitudes de desempleo"
    assert e["impact"] == "high"
    assert e["forecast"] == "195K" and e["actual"] == "181K"


def test_extract_calendar_no_events_is_empty_not_error():
    assert gm.extract_calendar({"yield_curve": [1, 2, 3], "notes": "n/a"}) == []


def test_normalize_structure_maps_walls_flip_ndf():
    from src.data.gexfocus_macro import normalize_structure

    raw = {"ticker": "MSFT", "expiration_used": "2026-12-09",
           "gex_unit": "dollar_gex_1pct",
           "niveles": {"call_wall_gamma": 460.0, "put_wall_gamma": 455.0,
                       "max_pain": 470.0},
           "gamma": {"gamma_flip": 460.0, "max_gamma_used": 460.0,
                     "zero_gamma": 460.0, "max_gamma_levels": {"gross": 460.0}},
           "estructura": {"ndf": 120.0, "fep": 455.6, "net_call_premium": 8e6,
                          "net_put_premium": 4e6, "net_call_premium_0dte": 1e6,
                          "net_put_premium_0dte": -2e5}}
    s = normalize_structure(raw, "MSFT")
    assert s["available"]
    assert s["call_wall_gamma"] == 460.0 and s["put_wall_gamma"] == 455.0
    assert s["flip"] == 460.0 and s["max_gamma_strike"] == 460.0
    assert s["ndf"] == 1.2e8            # MCP ndf is in millions -> raw dollars
    assert s["fep"] == 455.6
    assert s["scope"] == "0DTE" and s["expiration"] == "2026-12-09"
    assert s["net_premium_0dte"] == 1e6 + (-2e5)
    assert normalize_structure(None, "msft")["available"] is False


# ── SQLite store ──────────────────────────────────────────────────────────


def test_save_and_load_upserts_by_name_and_date(tmp_path):
    db = tmp_path / "cal.sqlite"
    e1 = {"name": "ISM Services PMI", "date": "2026-12-03", "time": "10:00 ET",
          "impact": "high", "forecast": "54.6", "previous": "54.5", "actual": ""}
    assert gm.save_events([e1], db) == 1
    assert gm.load_events(db)[0]["actual"] == ""
    # Actual arrives later -> same (name, date) updates in place.
    e2 = {**e1, "actual": "55.8"}
    gm.save_events([e2], db)
    rows = gm.load_events(db)
    assert len(rows) == 1 and rows[0]["actual"] == "55.8"


def test_load_events_date_filter(tmp_path):
    db = tmp_path / "cal.sqlite"
    gm.save_events([
        {"name": "A", "date": "2026-12-03", "time": "08:30 ET", "impact": "high",
         "actual": "", "forecast": "", "previous": ""},
        {"name": "B", "date": "2026-12-10", "time": "08:30 ET", "impact": "high",
         "actual": "", "forecast": "", "previous": ""}], db)
    got = gm.load_events(db, start="2026-12-01", end="2026-12-05")
    assert [r["name"] for r in got] == ["A"]


def test_missing_db_loads_empty(tmp_path):
    assert gm.load_events(tmp_path / "nope.sqlite") == []


# ── mcp client parse ──────────────────────────────────────────────────────


def test_first_json_line_parses_sse():
    from src.data.mcp_client import _first_json_line
    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"x":1}}\n\n'
    assert _first_json_line(sse)["result"] == {"x": 1}
    assert _first_json_line('{"a": 1}') == {"a": 1}
    assert _first_json_line("garbage") is None


def test_dump_and_fetch_helpers_import():
    # The module must stay importable without a key (CLI reads it at runtime).
    assert callable(gm.fetch_calendar) and callable(gm.save_events)
    assert json.dumps(gm._FIELDS)  # stable field list


def test_normalize_structure_and_intraday_plan():
    from src.data.gexfocus_macro import build_intraday_plan, normalize_structure

    raw = {
        "ticker": "SPX",
        "precio_actual": 6974.08,
        "expiration_used": "2026-12-17",
        "gex_unit": "dollar_gex_1pct",
        "niveles": {"call_wall": 7200.0, "put_wall": 6900.0, "max_pain": 6985.0,
                    "call_wall_gamma": 7000.0, "put_wall_gamma": 6950.0},
        "gamma": {"gamma_flip": 6965.0, "max_gamma_used": 6975.0, "zero_gamma": 6965.0},
        "estructura": {"ndf": 4.0, "fep": 6949.82, "net_call_premium": -1e8,
                       "net_put_premium": -5e7, "net_call_premium_0dte": 2e7,
                       "net_put_premium_0dte": 1e7, "acelerador": 6.99},
        "rango": {"expected_move_abs": 80.17, "expected_move_pct": 1.15,
                  "range_min": 6893.9, "range_max": 7054.2, "iv_atm_pct": 21.96},
        "ratio": {"pcr_vol": 1.01, "pcr_oi": 1.04},
        "indicadores": {"sma20": 6968.5, "atr14": 7.2, "rsi14": 62.0},
        "resumen_estructura": {"state": "supportive", "headline_en": "Supportive structure",
                               "summary_en": "Price above Gamma Flip 6965."},
        "gamma_barras": [{"strike": 6980.0, "total": 5e9}, {"strike": 6960.0, "total": -3e9}],
    }
    st = normalize_structure(raw, "SPX")
    assert st["expected_move"] == 80.17 and st["iv_atm_pct"] == 21.96
    assert st["pcr_vol"] == 1.01 and st["pcr_oi"] == 1.04
    assert st["sma20"] == 6968.5 and st["summary_headline"] == "Supportive structure"
    plan = build_intraday_plan(st)
    assert plan["regime"].startswith("long gamma")
    assert "6965.00" in plan["bull"] and "6980" in plan["bull"]
    assert "6960" in plan["bear"] and "6950" in plan["bear"]
    assert "6960–6980" in plan["lateral"] and "SMA20 6968.5" in plan["lateral"]


def test_mcp_client_reuses_session_and_recovers_on_error(monkeypatch):
    from src.data.mcp_client import McpClient

    methods = []

    class FakeResp:
        def __init__(self, method, sid="s1"):
            self.status_code = 200
            self.headers = {"mcp-session-id": sid}
            if method == "tools/call":
                body = '{"ok":1}'
                self.text = json.dumps({"jsonrpc": "2.0", "id": 1,
                                        "result": {"content": [{"type": "text", "text": body}]}})
            else:
                self.text = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})

    class FakeHttp:
        is_closed = False

        def post(self, url, headers=None, json=None):
            m = json["method"]
            methods.append((m, headers.get("Mcp-Session-Id")))
            # Simulate session expiry on the 2nd tools/call once -> must re-init.
            if m == "tools/call" and sum(1 for x, _ in methods if x == "tools/call") == 2:
                raise RuntimeError("boom") if False else __import__("httpx").HTTPError("expired")
            return FakeResp(m)

        def close(self):
            pass

    c = McpClient("key")
    c._http = FakeHttp()
    assert c.call_tool("us_macro", {}) == {"ok": 1}
    # First call initialized + notified + called; 2nd call reused session, hit error, re-init.
    assert [m for m, _ in methods[:3]] == ["initialize", "notifications/initialized", "tools/call"]
    assert methods[2][1] == "s1"
    assert c.call_tool("us_macro", {}) == {"ok": 1}
    assert methods[3] == ("tools/call", "s1")     # tried existing session first
    assert [m for m, _ in methods[4:]] == [
        "initialize", "notifications/initialized", "tools/call"]


def test_bear_targets_sit_below_the_flip_not_below_spot():
    """The bear trigger is "< flip", so a level between flip and spot is not a target.

    SPX 2026-12-17 14:19: flip 7100, spot 7173.1 produced
    "bear -> 7170, 7085, 7080" — 7170 is ABOVE the trigger.
    """
    from src.data.gexfocus_macro import build_intraday_plan

    st = {"available": True, "spot": 7173.11, "flip": 7100.0,
          "call_wall": 7165.0, "put_wall": 6950.0,
          "call_wall_gamma": 7175.0, "put_wall_gamma": 7170.0,
          "top_pos_bars": [{"strike": 7180.0, "total": 1e9}],
          "top_neg_bars": [{"strike": 7085.0, "total": -1e9},
                           {"strike": 7080.0, "total": -9e8}],
          "sma20": 7173.3}
    p = build_intraday_plan(st, st["spot"])
    assert p["regime"].startswith("long gamma")
    assert "brew" not in p["bear"]
    targets = [x.strip() for x in p["bear"].split("->")[1].split(",")]
    assert targets and all(float(t) < 7100.0 for t in targets), p["bear"]
    assert "7170" not in p["bear"]
    # The range stays spot-relative (nearest levels around price).
    assert p["lateral"].startswith("chop 7170")
