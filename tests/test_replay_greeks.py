"""Replay greek exposure ladders (DEX / VANNA / CHARM) from vendor history."""

from fastapi.testclient import TestClient


def test_greeks_for_shapes_vanna_frames_and_caches(monkeypatch):
    import httpx

    import src.data.replay_source as rs
    rs._GREEK_CACHE.clear()
    payload = {"data": [
        {"ts_iso": "2026-12-17T09:30:00-05:00", "spot": 660.0,
         "net_exposure": 5e6, "max_strike": 665.0,
         "bars": [{"strike": 660.0, "total": 1.0e6},
                  {"strike": 665.0, "total": -2.0e6},
                  {"strike": 670.0, "total": 0.0}]},
        {"ts_iso": "2026-12-17T09:31:00-05:00", "spot": 661.0,
         "net_exposure": 4e6, "max_strike": 665.0,
         "bars": [{"strike": 660.0, "total": 1.5e6}]},
        # Outside RTH -> dropped.
        {"ts_iso": "2026-12-17T16:01:00-05:00", "spot": 662.0,
         "bars": [{"strike": 660.0, "total": 1.0}]},
    ]}

    class Resp:
        status_code = 200

        def json(self):
            return payload

    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, params))
        return Resp()

    monkeypatch.setattr(httpx, "get", fake_get)
    d = rs.greeks_for("QQQ", "2026-12-17", "vanna")
    assert d["available"] is True and d["greek"] == "vanna"
    assert len(d["frames"]) == 2
    f0 = d["frames"][0]
    assert f0["t"] == "09:30" and f0["spot"] == 660.0
    assert f0["max_strike"] == 665.0
    assert f0["bars"] == [[660.0, 1.0e6], [665.0, -2.0e6]]   # zero bars dropped
    assert calls[0][0].endswith("/trading/history/greeks/vanna")
    assert calls[0][1]["date"] == "2026-12-17"

    # Cached per session/greek: no second vendor call.
    assert rs.greeks_for("QQQ", "2026-12-17", "vanna") is d
    assert len(calls) == 1

    bad = rs.greeks_for("QQQ", "2026-12-17", "theta")
    assert bad["available"] is False and "unknown greek" in bad["reason"]


def test_greeks_for_accepts_the_dex_label(monkeypatch):
    """The UI button says DEX; the vendor history path is /greeks/delta."""
    import httpx

    import src.data.replay_source as rs
    rs._GREEK_CACHE.clear()
    seen = {}

    class Resp:
        status_code = 200

        def json(self):
            return {"data": []}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen["url"] = url
        return Resp()

    monkeypatch.setattr(httpx, "get", fake_get)
    d = rs.greeks_for("QQQ", "2026-12-17", "dex")
    assert d["greek"] == "delta"
    assert seen["url"].endswith("/trading/history/greeks/delta")


def test_greeks_for_reports_http_failure(monkeypatch):
    import httpx

    import src.data.replay_source as rs
    rs._GREEK_CACHE.clear()

    class Resp:
        status_code = 404

    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    d = rs.greeks_for("SPX", "2026-12-17", "charm")
    assert d["available"] is False and "HTTP 404" in d["reason"]


def test_replay_greeks_endpoint(monkeypatch):
    import src.data.replay_source as rs

    seen = {}

    def fake_greeks(symbol, date, greek):
        seen.update(symbol=symbol, date=date, greek=greek)
        return {"available": True, "greek": greek, "frames": []}

    monkeypatch.setattr(rs, "greeks_for", fake_greeks)
    client = TestClient(__import__("src.web.replay_app", fromlist=["create_app"]).create_app())
    d = client.get("/api/replay/greeks?symbol=SPX&date=2026-12-17&greek=charm").json()
    assert d["available"] is True and d["greek"] == "charm"
    assert seen == {"symbol": "SPX", "date": "2026-12-17", "greek": "charm"}


def test_replay_backfill_endpoint_runs_and_reports(monkeypatch):
    import time

    import scripts.gex_backfill as gb
    import src.web.replay_app as ra

    monkeypatch.setattr(
        gb, "backfill",
        lambda *a, **k: {"QQQ": {"2026-12-17": "merged +165 (kept 10, flow 10)"}})
    ra._BACKFILLS.clear()
    client = TestClient(ra.create_app())
    bad = client.post("/api/replay/backfill?symbol=QQQ&date=bad").json()
    assert bad["ok"] is False and "YYYY-MM-DD" in bad["error"]
    out = client.post("/api/replay/backfill?symbol=QQQ&date=2026-12-17").json()
    assert out["ok"] is True
    st = out
    for _ in range(100):
        st = client.get("/api/replay/backfill?symbol=QQQ&date=2026-12-17").json()
        if st.get("state") != "running":
            break
        time.sleep(0.05)
    assert st["state"] == "done" and "merged +165" in st["note"]
