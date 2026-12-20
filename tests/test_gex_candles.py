"""Candles from GEXfocus price samples (used where Webull has no index bars)."""

import json

from src.data import gex_candles


def _archive(tmp_path, rows):
    p = tmp_path / "gex_archive_QQQ_x.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows))
    return p


def test_candles_bucket_price_samples(tmp_path, monkeypatch):
    rows = [
        {"ts": "2026-12-04T09:30:05-05:00", "price": 100.0},
        {"ts": "2026-12-04T09:30:40-05:00", "price": 101.0},
        {"ts": "2026-12-04T09:30:55-05:00", "price": 99.5},
        {"ts": "2026-12-04T09:31:10-05:00", "price": 98.0},
    ]
    p = _archive(tmp_path, rows)
    monkeypatch.setattr(gex_candles, "_latest_archive", lambda s, d=None: p)
    out = gex_candles.candles_from_archive("QQQ", "1m")
    bars = out["bars"]["QQQ"]
    assert bars[0] == ["2026-12-04T09:30:00", 100.0, 101.0, 99.5, 99.5]  # O,H,L,C
    assert bars[1] == ["2026-12-04T09:31:00", 98.0, 98.0, 98.0, 98.0]
    assert out["session"] == "2026-12-04"


def test_candles_five_minute_bucket(tmp_path, monkeypatch):
    rows = [{"ts": f"2026-12-04T09:3{m}:00-05:00", "price": 100.0 + m}
            for m in range(6)]
    monkeypatch.setattr(gex_candles, "_latest_archive", lambda s, d=None: _archive(tmp_path, rows))
    bars = gex_candles.candles_from_archive("QQQ", "5m")["bars"]["QQQ"]
    assert bars[0] == ["2026-12-04T09:30:00", 100.0, 104.0, 100.0, 104.0]
    assert bars[1][0] == "2026-12-04T09:35:00" and bars[1][1] == 105.0


def test_missing_archive_returns_none(monkeypatch):
    monkeypatch.setattr(gex_candles, "_latest_archive", lambda s, d=None: None)
    assert gex_candles.candles_from_archive("SPX", "5m") is None
