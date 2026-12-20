"""Unit tests for the local OPRA options data reader (synthetic parquet)."""

from __future__ import annotations

import pandas as pd


def _session(tmp_path, date="2026-01-02"):
    base = tmp_path / "opra-qqq" / date
    base.mkdir(parents=True)
    ts = pd.to_datetime
    # Two venues publish the same contract-minute (OPRA ohlcv is per publisher).
    rows = [
        ("2026-01-02T12:30:00Z", 20, 1.0, 1.1, 0.9, 1.0, 7, "QQQ   260102C00600000"),
        ("2026-01-02T14:30:00Z", 20, 1.00, 1.20, 0.90, 1.10, 10, "QQQ   260102C00600000"),
        ("2026-01-02T14:30:00Z", 22, 1.05, 1.30, 1.00, 1.25, 20, "QQQ   260102C00600000"),
        ("2026-01-02T14:31:00Z", 20, 1.10, 1.10, 1.00, 1.05, 5, "QQQ   260102C00600000"),
        ("2026-01-02T14:30:00Z", 20, 3.00, 3.40, 2.90, 3.30, 8, "QQQ   260102P00605000"),
    ]
    ohlcv = pd.DataFrame(
        [{"ts_event": ts(t, utc=True), "publisher_id": p, "open": o, "high": h,
          "low": lo, "close": c, "volume": v, "symbol": s}
         for t, p, o, h, lo, c, v, s in rows]
    ).set_index("ts_event")
    ohlcv.to_parquet(base / "ohlcv-1m.parquet")

    defs = pd.DataFrame([
        {"raw_symbol": "QQQ   260102C00600000", "symbol": "QQQ   260102C00600000",
         "instrument_class": "C", "strike_price": 600.0,
         "expiration": ts("2026-01-02", utc=True), "contract_multiplier": 100},
        {"raw_symbol": "QQQ   260102P00605000", "symbol": "QQQ   260102P00605000",
         "instrument_class": "P", "strike_price": 605.0,
         "expiration": ts("2026-01-02", utc=True), "contract_multiplier": 2147483647},
    ])
    defs.to_parquet(base / "definition_0dte.parquet")
    pd.DataFrame([
        {"symbol": "QQQ   260102C00600000", "open_interest": 1234},
        {"symbol": "QQQ   260102P00605000", "open_interest": 56},
    ]).to_parquet(base / "open_interest.parquet")
    return base


def test_symbols_and_dates(tmp_path):
    from src.data.opra import opra_dates, opra_symbols

    _session(tmp_path)
    assert opra_symbols(tmp_path) == ["QQQ"]
    assert opra_dates("QQQ", tmp_path) == ["2026-01-02"]


def test_chain_sums_volume_and_sanitises_multiplier(tmp_path):
    from src.data.opra import opra_chain

    _session(tmp_path)
    ch = opra_chain("QQQ", "2026-01-02", tmp_path)
    by = {c["raw"]: c for c in ch["contracts"]}
    call = by["QQQ   260102C00600000"]
    # volume across two venues (10+20) + the 09:31 minute (5) + premarket (7).
    assert call["volume"] == 42
    assert call["oi"] == 1234
    assert call["multiplier"] == 100
    assert call["right"] == "C"
    assert call["minutes"] == 3                      # 12:30, 14:30, 14:31
    # INT32 sentinel multiplier is dropped, not surfaced as 2147483647.
    assert by["QQQ   260102P00605000"]["multiplier"] is None
    # sorted by strike
    assert [c["strike"] for c in ch["contracts"]] == [600.0, 605.0]


def test_contract_consolidates_venues_and_filters_rth(tmp_path):
    from src.data.opra import opra_contract

    _session(tmp_path)
    raw = "QQQ   260102C00600000"
    full = opra_contract("QQQ", "2026-01-02", raw, "1m", root=tmp_path)
    assert full["bar_count"] == 3                     # includes the 07:30 bar
    first = full["bars"][0]
    assert first["open"] == 1.0 and first["volume"] == 7

    rth = opra_contract("QQQ", "2026-01-02", raw, "1m", rth=True, root=tmp_path)
    assert rth["bar_count"] == 2                      # 09:30 + 09:31 only
    bar = rth["bars"][0]
    # high/low are the venue envelope; volume is summed; O/C from the busier venue.
    assert (bar["open"], bar["high"], bar["low"], bar["close"]) == (1.05, 1.30, 0.90, 1.25)
    assert bar["volume"] == 30

    meta = opra_contract("QQQ", "2026-01-02", raw, "1m", root=tmp_path)
    assert meta["strike"] == 600.0 and meta["oi"] == 1234


def test_strikes_split_call_put(tmp_path):
    from src.data.opra import opra_strikes

    _session(tmp_path)
    st = opra_strikes("QQQ", "2026-01-02", tmp_path)
    by = {s["strike"]: s for s in st["strikes"]}
    assert by[600.0]["call_volume"] == 42 and by[600.0]["put_volume"] == 0
    assert by[605.0]["put_volume"] == 8 and by[605.0]["call_volume"] == 0


def test_missing_session_is_graceful(tmp_path):
    from src.data.opra import opra_chain, opra_contract

    assert opra_chain("QQQ", "1999-01-01", tmp_path)["contracts"] == []
    out = opra_contract("QQQ", "1999-01-01", "x", root=tmp_path)
    assert out["bars"] == [] and "error" in out


def test_replay_app_opra_routes(tmp_path, monkeypatch):
    """Routes resolve against a temp OPRA root (source functions are patched)."""
    from fastapi.testclient import TestClient

    import src.data.opra as opra
    from src.web.replay_app import app

    _session(tmp_path)
    root = tmp_path
    o_syms, o_ov, o_ch = opra.opra_symbols, opra.opra_overview, opra.opra_chain
    o_st, o_ct = opra.opra_strikes, opra.opra_contract
    monkeypatch.setattr(opra, "opra_symbols", lambda *a, **k: o_syms(root))
    monkeypatch.setattr(opra, "opra_overview", lambda s, *a, **k: o_ov(s, root))
    monkeypatch.setattr(opra, "opra_chain", lambda s, d, *a, **k: o_ch(s, d, root))
    monkeypatch.setattr(opra, "opra_strikes", lambda s, d, *a, **k: o_st(s, d, root))
    monkeypatch.setattr(opra, "opra_contract",
                        lambda s, d, raw, interval="1m", rth=False, *a, **k:
                        o_ct(s, d, raw, interval, rth, root))

    c = TestClient(app)
    assert c.get("/api/opra/symbols").json() == {"symbols": ["QQQ"]}
    assert c.get("/api/opra/QQQ/overview").json()["sessions"][0]["date"] == "2026-01-02"
    ch = c.get("/api/opra/QQQ/2026-01-02/chain").json()
    assert ch["count"] == 2
    assert c.get("/api/opra/QQQ/2026-01-02/strikes").json()["strikes"][0]["strike"] == 600.0
    ct = c.get("/api/opra/QQQ/2026-01-02/contract",
               params={"raw": "QQQ   260102C00600000", "interval": "1m"}).json()
    assert ct["bar_count"] == 3


def test_opra_download_endpoints(monkeypatch):
    """Replay 'download chain' flow: endpoint contract + job runner.

    The Databento subprocess is replaced with a trivial command that prints an
    estimate, so no network or credits are used. The job body is run directly
    (asyncio.run) so the test does not depend on TestClient's loop timing.
    """
    import asyncio
    import sys

    from fastapi.testclient import TestClient

    import src.web.replay_app as ra

    monkeypatch.setattr(
        ra, "_opra_download_cmd",
        lambda sym, d, download: [sys.executable, "-c",
                                  "print('Estimated total: $1.23')"])
    key = "MSFT:2026-12-08"
    ra._DOWNLOADS.pop(key, None)
    c = TestClient(ra.app)

    assert c.get("/api/opra/MSFT/2026-12-08/download").json() == {"state": "idle"}
    assert "error" in c.post("/api/opra/MSFT/2026-12-08/download?action=nope").json()
    assert c.post("/api/opra/MSFT/2026-12-08/download?action=estimate"
                  ).json()["state"] == "starting"
    ra._DOWNLOADS.pop(key, None)            # drop the fire-and-forget task's job

    # Estimate pass -> "ready" with the parsed cost.
    ra._DOWNLOADS[key] = {"state": "starting", "estimate_usd": None, "log_tail": []}
    asyncio.run(ra._run_opra_download(key, "MSFT", "2026-12-08", False))
    job = ra._DOWNLOADS[key]
    assert job["state"] == "ready" and job["estimate_usd"] == 1.23

    # Download pass -> "done".
    asyncio.run(ra._run_opra_download(key, "MSFT", "2026-12-08", True))
    assert ra._DOWNLOADS[key]["state"] == "done"
    ra._DOWNLOADS.pop(key, None)


def test_opra_download_cmd_flags():
    from src.web.replay_app import _opra_download_cmd

    est = _opra_download_cmd("msft", "2026-12-08", download=False)
    assert "--dates" in est and "2026-12-08" in est and "--download" not in est
    dl = _opra_download_cmd("MSFT", "2026-12-08", download=True)
    assert "--download" in dl and "--force" in dl
    assert any("opra-msft" in part for part in dl)


def test_chain_hides_contracts_that_never_traded(tmp_path):
    from src.data.opra import opra_chain

    base = _session(tmp_path)
    defs = pd.read_parquet(base / "definition_0dte.parquet")
    extra = pd.DataFrame([{
        "raw_symbol": "QQQ   260102C00610000", "symbol": "QQQ   260102C00610000",
        "instrument_class": "C", "strike_price": 610.0,
        "expiration": pd.to_datetime("2026-01-02", utc=True),
        "contract_multiplier": 100}])
    pd.concat([defs, extra], ignore_index=True).to_parquet(
        base / "definition_0dte.parquet", index=False)
    ch = opra_chain("QQQ", "2026-01-02", tmp_path)
    assert 610.0 not in [c["strike"] for c in ch["contracts"]]
    assert {c["strike"] for c in ch["contracts"]} == {600.0, 605.0}
