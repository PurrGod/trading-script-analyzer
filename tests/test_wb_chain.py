"""Webull OPRA chain cache -> replay layout (src/data/wb_chain.py)."""
from src.data.wb_chain import (
    _bars_frame,
    _contract_rows,
    _oi_frame,
    candidate_roots,
    collect,
    session_bounds,
)


class _FakeWebull:
    def __init__(self, contracts, bars, snaps):
        self._c, self._b, self._s = contracts, bars, snaps

    def option_contracts(self, root, *, start=None, end=None, option_type=None, strike=None):
        return self._c if root.upper().startswith("QQQ") else []

    def option_bars(self, syms, *, timespan="M1", count=390, start=None, end=None):
        return self._b

    def option_snapshot(self, syms):
        return self._s


def _contracts():
    return [
        {"symbol": "QQQ261210C00650000", "strike_price": "650", "option_type": "CALL",
         "expiration_date": "2026-12-10", "multiplier": "100"},
        {"symbol": "QQQ261210P00650000", "strike_price": "650", "option_type": "PUT",
         "expiration_date": "2026-12-10", "multiplier": "100"},
    ]


def _bars():
    return [
        {"symbol": "QQQ261210C00650000", "result": [
            {"time": "2026-12-10T14:30:00.000+0000", "open": "1.0", "high": "1.2",
             "low": "0.9", "close": "1.1", "volume": "5"}]},
        {"symbol": "QQQ261210P00650000", "result": [
            {"time": "2026-12-10T14:30:00.000+0000", "open": "1.0", "high": "1.1",
             "low": "0.8", "close": "0.9", "volume": "3"}]},
    ]


def test_session_bounds_are_full_rth():
    a, b = session_bounds("2026-12-10")          # 07:30 -> 16:00 ET
    assert (b - a) == int(8.5 * 3600 * 1000)


def test_candidate_roots_adds_weekly():
    assert candidate_roots("SPX") == ["SPX", "SPXW"]
    assert candidate_roots("spxw") == ["SPXW"]


def test_frames_parse_webull_shapes():
    cons = _contract_rows(_contracts())
    assert list(cons["instrument_class"]) == ["C", "P"]
    assert list(cons["strike_price"]) == [650.0, 650.0]
    db = _bars_frame(_bars())
    assert len(db) == 2 and db.index.tz is not None
    assert db.loc[db["symbol"] == "QQQ261210C00650000", "high"].iloc[0] == 1.2
    oi = _oi_frame([{"symbol": "X", "open_interest": "42"}])
    assert int(oi["open_interest"].iloc[0]) == 42


def test_collect_writes_replay_layout(tmp_path, monkeypatch):
    fake = _FakeWebull(_contracts(), _bars(),
                       [{"symbol": "QQQ261210C00650000", "open_interest": "1200"},
                        {"symbol": "QQQ261210P00650000", "open_interest": "3400"}])
    monkeypatch.setattr("src.data.webull.get_webull", lambda: fake)
    r = collect("QQQ", "2026-12-10", root=tmp_path)
    assert r["contracts"] == 2 and "error" not in r
    d = tmp_path / "opra-qqq" / "2026-12-10"
    for f in ("definition_0dte.parquet", "ohlcv-1m.parquet",
              "open_interest.parquet", "_source.json"):
        assert (d / f).exists(), f
    # the replay reader opens it unchanged and labels the source correctly
    from src.data.opra import opra_chain
    ch = opra_chain("QQQ", "2026-12-10", root=tmp_path)
    assert ch["count"] == 2 and ch["source"] == "webull-opra"
    assert {c["right"] for c in ch["contracts"]} == {"C", "P"}


def test_collect_skips_without_force(tmp_path, monkeypatch):
    fake = _FakeWebull(_contracts(), _bars(), [])
    monkeypatch.setattr("src.data.webull.get_webull", lambda: fake)
    assert "written" in collect("QQQ", "2026-12-10", root=tmp_path)
    assert collect("QQQ", "2026-12-10", root=tmp_path).get("skipped") is True
