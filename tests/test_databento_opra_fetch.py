"""Unit tests for Databento OPRA 0DTE fetch helpers (pure/offline)."""

import json
from datetime import date

import pandas as pd


def test_archive_dates_and_spot_bounds(tmp_path):
    from scripts.databento_opra_fetch import archive_dates, archive_spot_bounds

    p = tmp_path / "gex_archive_QQQ_2026-12-04.jsonl"
    p.write_text("\n".join([
        json.dumps({"ts": "2026-12-04T01:55:00-05:00", "price": 672.14}),  # overnight
        json.dumps({"ts": "2026-12-04T03:00:00-05:00", "price": 600.00}),  # overnight
        json.dumps({"ts": "2026-12-04T05:00:00-05:00", "price": 640.00}),  # premarket low
        json.dumps({"ts": "2026-12-04T08:15:00-05:00", "price": 668.00}),  # premarket high
        json.dumps({"ts": "2026-12-04T09:34:00-05:00", "price": 663.83}),  # RTH high
        json.dumps({"ts": "2026-12-04T15:25:00-05:00", "price": 652.12}),  # RTH low
        json.dumps({"ts": "2026-12-04T17:30:00-05:00", "price": 660.00}),  # after-hours
    ]))
    dates = archive_dates("QQQ", date(2026, 12, 3), date(2026, 12, 5), tmp_path)
    assert dates == [date(2026, 12, 4)]
    # Default window is 07:30-16:00: the 08:15 print counts; 05:00, overnight and
    # after-hours do not.
    assert archive_spot_bounds("QQQ", date(2026, 12, 4), tmp_path) == (652.12, 668.00)
    # Widening to the 04:00 underlying open picks up the 05:00 print.
    assert archive_spot_bounds("QQQ", date(2026, 12, 4), tmp_path,
                               window=(4 * 60, 16 * 60)) == (640.00, 668.00)
    # RTH-only window still available and unaffected.
    assert archive_spot_bounds("QQQ", date(2026, 12, 4), tmp_path,
                               window=(9 * 60 + 30, 16 * 60)) == (652.12, 663.83)


def test_archive_spot_bounds_ignores_stale_carryover(tmp_path):
    from scripts.databento_opra_fetch import archive_spot_bounds

    p = tmp_path / "gex_archive_QQQ_2026-11-23.jsonl"
    p.write_text("\n".join([
        json.dumps({"ts": "2026-11-23T04:00:01-05:00", "price": 608.22, "stale": True}),
        json.dumps({"ts": "2026-11-23T05:00:00-05:00", "price": 626.73, "stale": True}),
        json.dumps({"ts": "2026-11-23T09:41:00-05:00", "price": 642.60, "stale": False}),
        json.dumps({"ts": "2026-11-23T10:25:00-05:00", "price": 657.41, "stale": False}),
    ]))
    assert archive_spot_bounds("QQQ", date(2026, 11, 23), tmp_path) == (642.60, 657.41)


def test_resolve_bounds_prefers_webull_then_falls_back(monkeypatch):
    import scripts.databento_opra_fetch as m

    monkeypatch.setattr(m, "webull_spot_bounds", lambda *a, **k: (626.73, 657.50))
    assert m.resolve_bounds("QQQ", date(2026, 11, 23), (240, 960), "auto") == \
        ((626.73, 657.50), "webull")

    monkeypatch.setattr(m, "webull_spot_bounds", lambda *a, **k: None)
    monkeypatch.setattr(m, "archive_spot_bounds", lambda *a, **k: (642.6, 657.41))
    assert m.resolve_bounds("QQQ", date(2026, 11, 23), (240, 960), "auto") == \
        ((642.6, 657.41), "gex")


def test_filter_zero_dte_definitions_by_expiry_and_spot_window():
    from scripts.databento_opra_fetch import filter_zero_dte_definitions

    df = pd.DataFrame([
        {"raw_symbol": "QQQ   261204P00650000",
         "expiration": "2026-12-04T00:00:00+00:00", "strike_price": 650.0},
        {"raw_symbol": "QQQ   261204C00750000",
         "expiration": "2026-12-04T00:00:00+00:00", "strike_price": 750.0},
        {"raw_symbol": "QQQ   261207P00655000",
         "expiration": "2026-12-07T00:00:00+00:00", "strike_price": 655.0},
    ])
    got = filter_zero_dte_definitions(df, date(2026, 12, 4), (652.0, 664.0), span=20.0)
    assert list(got["raw_symbol"]) == ["QQQ   261204P00650000"]


def test_dedupe_open_interest_keeps_one_row_per_symbol():
    from scripts.databento_opra_fetch import dedupe_open_interest

    idx = pd.to_datetime(["2026-12-04T11:30:00Z", "2026-12-04T11:30:01Z",
                          "2026-12-04T11:30:02Z"])
    stats = pd.DataFrame([
        {"symbol": "QQQ   261204P00650000", "stat_type": 9, "quantity": 1200},
        {"symbol": "QQQ   261204P00650000", "stat_type": 9, "quantity": 1200},
        {"symbol": "QQQ   261204P00650000", "stat_type": 1, "quantity": 999},  # not OI
    ], index=idx)
    out = dedupe_open_interest(stats, oi_stat_type=9)
    assert len(out) == 1
    assert out.iloc[0]["symbol"] == "QQQ   261204P00650000"
    assert int(out.iloc[0]["open_interest"]) == 1200
