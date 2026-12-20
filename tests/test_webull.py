"""Offline provider, safety, routing and shadow-validation regressions."""
from unittest.mock import MagicMock

import pandas as pd
import pytest

from scripts.check_webull import compare_bars
from src.data.ticks import TickFeed, normalize_ticks
from src.data.webull import OHLCV, WebullBars, WebullError, normalize_bars


def bar(time="2026-10-28T13:30:00.000+0000", **kwargs):
    return {"time": time, "open": "100", "high": "102", "low": "99",
            "close": "101", "volume": "10", "trading_session": "RTH", **kwargs}


def envelope(*rows, **kwargs):
    return {"result": [{"symbol": "QQQ", "delay_minutes": 0,
                        "result": list(rows), **kwargs}]}


def response(payload=None, status=200, headers=None):
    r = MagicMock(status_code=status, headers=headers or {})
    r.json.return_value = payload
    return r


def frame(times=("2026-10-28 09:30", "2026-10-28 09:31")):
    return pd.DataFrame([[100, 102, 99, 101, 10]] * len(times),
                        columns=OHLCV, index=pd.DatetimeIndex(times), dtype=float)


def test_normalization_contract_and_duplicates():
    df = normalize_bars(envelope(bar("2026-10-28T13:31:00+0000"), bar(), bar()),
                        "QQQ", "RTH")
    assert df.index.tz is None
    assert str(df.index[0]) == "2026-10-28 09:30:00"
    assert df.index.is_monotonic_increasing and df.index.is_unique
    assert list(df) == OHLCV
    assert all(str(t) == "float64" for t in df.dtypes)
    assert df.attrs["bars_provider"] == "webull"


@pytest.mark.parametrize("timestamp,expected", [
    ("2026-01-05T14:30:00+0000", "2026-01-05 09:30:00"),
    ("2026-10-28T13:30:00+0000", "2026-10-28 09:30:00"),
])
def test_dst(timestamp, expected):
    assert str(normalize_bars(envelope(bar(timestamp)), "QQQ", "RTH").index[0]) == expected


@pytest.mark.parametrize("row", [
    bar(volume="-1"), bar(close="NaN"), bar(high="inf"), bar(high="99"),
    bar(open="0"), bar(time="2026-10-28 13:30:00"),
    bar(time="not a date"), bar(trading_session="PRE"),
])
def test_invalid_rows_rejected(row):
    with pytest.raises(WebullError):
        normalize_bars(envelope(row), "QQQ", "RTH")


@pytest.mark.parametrize("kwargs", [{"delay_minutes": 15}, {"delay_minutes": None},
                                   {"symbol": "SPY"}])
def test_delayed_missing_or_wrong_symbol(kwargs):
    with pytest.raises(WebullError):
        normalize_bars(envelope(bar(), **kwargs), "QQQ", "RTH")


def test_conflicting_duplicates_fail_closed():
    with pytest.raises(WebullError):
        normalize_bars(envelope(bar(), bar(close="102")), "QQQ", "RTH")


def test_combined_request_uses_batch_endpoint():
    md = MagicMock()
    md.get_batch_history_bar.return_value = response(envelope(bar()))
    df = WebullBars(market_data=md).get_bars_full_session("qqq")
    assert len(df) == 1
    args, kw = md.get_batch_history_bar.call_args
    assert args == (["QQQ"], "US_STOCK", "M1")
    assert kw["trading_sessions"] == "PRE,RTH,ATH"
    assert kw["count"] == "500"
    md.get_history_bar.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"count": 0}, {"count": 1201},
                                   {"interval": "5s"}, {"session": "POST"}])
def test_invalid_request_does_not_authenticate(kwargs):
    md = MagicMock()
    with pytest.raises(ValueError):
        WebullBars(market_data=md).get_bars("QQQ", **kwargs)
    md.get_batch_history_bar.assert_not_called()


def test_retry_and_rate_cooldown(mocker):
    mocker.patch("src.data.webull.time.sleep")
    md = MagicMock()
    md.get_tick.side_effect = [response(status=503), response({"ok": True})]
    assert WebullBars(market_data=md).request("get_tick") == {"ok": True}
    assert md.get_tick.call_count == 2
    md.get_tick.side_effect = None
    md.get_tick.return_value = response(status=429, headers={"Retry-After": "60"})
    client = WebullBars(market_data=md)
    with pytest.raises(WebullError):
        client.request("get_tick")
    calls = md.get_tick.call_count
    with pytest.raises(WebullError):
        client.request("get_tick")
    assert md.get_tick.call_count == calls


def test_auth_errors_sanitized(mocker):
    client = WebullBars()
    mocker.patch.object(client, "_connect", side_effect=RuntimeError("secret-token"))
    with pytest.raises(WebullError) as exc:
        client.request("get_tick")
    assert "secret-token" not in str(exc.value)


def test_range_pagination(mocker):
    client = WebullBars()
    newest = frame(pd.date_range("2026-10-27 10:00", periods=1200, freq="min"))
    oldest = frame(["2026-10-27 09:59"])
    get = mocker.patch.object(client, "get_bars", side_effect=[newest, oldest])
    df = client.get_range("QQQ", "2026-10-27", "2026-10-28")
    assert len(df) == 1201
    assert get.call_count == 2
    assert get.call_args.kwargs["end_time"] < get.call_args_list[0].kwargs["end_time"]
    assert df.index.is_monotonic_increasing


def test_ignored_range_bounds_rejected(mocker):
    client = WebullBars()
    mocker.patch.object(client, "get_bars", return_value=frame())
    with pytest.raises(WebullError, match="pagination"):
        client.get_range("QQQ", "2026-10-20", "2026-10-20")


async def test_default_live_does_not_touch_webull(mocker):
    from src.config import settings
    from src.data.bars import fetch_live_bars

    mocker.patch.object(settings, "bars_provider", "yfinance")
    wb = mocker.patch("src.data.webull.get_webull")
    download = mocker.patch("src.data.bars.yf.download", return_value=frame())
    df = await fetch_live_bars("QQQ")
    wb.assert_not_called()
    assert download.call_args.kwargs["period"] == "5d"  # enough history for 50x15m
    assert df.attrs["bars_provider"] == "yfinance"


async def test_live_whole_frame_fallback(mocker):
    from src.config import settings
    from src.data.bars import fetch_live_bars

    mocker.patch.object(settings, "bars_provider", "webull")
    wb = mocker.patch("src.data.webull.get_webull").return_value
    wb.get_bars_full_session.side_effect = WebullError("test failure")
    download = mocker.patch("src.data.bars.yf.download", return_value=frame())
    df = await fetch_live_bars("QQQ")
    assert len(df) == 2
    assert df.attrs["bars_provider"] == "yfinance"
    download.assert_called_once()


async def test_webull_live_selected(mocker):
    from src.config import settings
    from src.data.bars import fetch_live_bars

    mocker.patch.object(settings, "bars_provider", "webull")
    mocker.patch("src.data.bars.validate_live_freshness")
    wb = mocker.patch("src.data.webull.get_webull").return_value
    expected = frame()
    expected.attrs["bars_provider"] = "webull"
    wb.get_bars_full_session.return_value = expected
    download = mocker.patch("src.data.bars.yf.download")
    actual = await fetch_live_bars("QQQ")
    pd.testing.assert_frame_equal(actual, expected)
    download.assert_not_called()


async def test_cache_provider_isolation_and_no_cached_fallback(mocker, tmp_path):
    from src.config import settings
    from src.data.history import fetch_cached

    mocker.patch.object(settings, "bars_provider", "yfinance")
    fetch = mocker.patch("src.data.history.fetch_extended", return_value=frame())
    await fetch_cached("QQQ", "2026-10-28", "2026-10-28", cache_dir=str(tmp_path))
    assert len(list(tmp_path.glob("*.parquet"))) == 1
    mocker.patch.object(settings, "bars_provider", "webull")
    await fetch_cached("QQQ", "2026-10-28", "2026-10-28", cache_dir=str(tmp_path))
    assert fetch.call_count == 2  # not the yfinance cache
    assert len(list(tmp_path.glob("*.parquet"))) == 1  # fallback never poisons Webull cache
    wb = frame()
    wb.attrs["bars_provider"] = "webull"
    fetch.return_value = wb
    await fetch_cached("QQQ", "2026-10-28", "2026-10-28", cache_dir=str(tmp_path))
    assert len(list(tmp_path.glob("*.parquet"))) == 2


def tick_payload():
    return {"symbol": "QQQ", "result": [
        {"time": "1793194200000", "price": "101", "volume": "10", "side": "B",
         "trading_session": "RTH"},
        {"time": "1793194260000", "price": "101", "volume": "3", "side": "S",
         "trading_session": "RTH"},
    ]}


def test_tick_unknown_semantics_and_multiplicity():
    payload = tick_payload()
    payload["result"].append(payload["result"][0].copy())
    df = normalize_ticks(payload, "QQQ")
    assert len(df) == 3  # identical prints must NOT be discarded
    assert (df["side"] == "N").all()
    assert df.attrs["unknown_volume"] == 23
    assert df.index.tz is None


def test_verified_mapping_uses_existing_delta_convention():
    df = normalize_ticks(tick_payload(), "QQQ", verified_side_map={"B": "B", "S": "A"})
    assert list(df["side"]) == ["B", "A"]
    assert df.attrs["side_mapping_verified"]


def test_cvd_blocked_by_default():
    with pytest.raises(WebullError, match="semantics"):
        TickFeed(MagicMock()).delta_window("QQQ")


def test_cvd_bounded_and_unknown_rejected(mocker):
    feed = TickFeed(MagicMock(), verified_side_map={"B": "B", "S": "A"})
    df = normalize_ticks(tick_payload(), "QQQ", verified_side_map=feed.verified_side_map)
    mocker.patch.object(feed, "get_ticks", return_value=df)
    since = df.index.min().tz_localize("America/New_York")
    until = df.index.max().tz_localize("America/New_York") + pd.Timedelta(seconds=1)
    assert feed.cvd("QQQ", since, until=until) == 7
    with pytest.raises(WebullError, match="cover"):
        feed.cvd("QQQ", since - pd.Timedelta(minutes=1), until=until)
    df.iloc[0, df.columns.get_loc("side")] = "N"
    with pytest.raises(WebullError, match="unclassified"):
        feed.cvd("QQQ", since, until=until)


def test_comparison_excludes_forming_bars_and_keeps_price_difference():
    wb = frame(["2026-10-28 09:30", "2026-10-28 09:31", "2026-10-28 09:34"])
    yf = wb.copy()
    wb.loc[pd.Timestamp("2026-10-28 09:31"), "close"] += 0.13
    summary, rows = compare_bars(wb, yf, now="2026-10-28 09:35:00-04:00")
    assert summary["common_minutes"] == 2
    assert not summary["price_gate_pass"]
    assert summary["max_close_difference"] == pytest.approx(0.13)
    assert len(rows) == 2
    assert summary["full_session_approved"] is False


def test_no_overlap_is_not_success():
    summary, _ = compare_bars(frame(), frame(["2026-10-28 10:00"]),
                              now="2026-10-28 16:30-04:00")
    assert not summary["price_gate_pass"]
    assert not summary["coverage_gate_pass"]


@pytest.mark.parametrize("now,valid", [
    ("2026-10-28 09:32-04:00", True),
    ("2026-10-28 09:40-04:00", False),
    ("2026-10-28 21:00-04:00", True),
    ("2026-10-28 09:29-04:00", False),
])
def test_live_staleness_gate(now, valid):
    from src.data.bars import validate_live_freshness

    if valid:
        validate_live_freshness(frame(), now=now)
    else:
        with pytest.raises(ValueError):
            validate_live_freshness(frame(), now=now)


async def test_stale_live_whole_frame_fallback(mocker):
    from src.config import settings
    from src.data.bars import fetch_live_bars

    mocker.patch.object(settings, "bars_provider", "webull")
    provider = mocker.patch("src.data.webull.get_webull").return_value
    provider.get_bars_full_session.return_value = frame()
    mocker.patch("src.data.bars.validate_live_freshness", side_effect=ValueError("stale"))
    download = mocker.patch("src.data.bars.yf.download", return_value=frame())
    df = await fetch_live_bars("QQQ")
    assert df.attrs["bars_provider"] == "yfinance"
    download.assert_called_once()


def test_default_live_provider_is_webull():
    """Webull is the verified zero-delay feed, so it is the shipped default.

    yfinance remains the automatic fallback in bars.py; this asserts the field
    default without reloading the module (which would disturb other tests).
    """
    import os

    from src.config import Settings

    if os.environ.get("BARS_PROVIDER"):
        pytest.skip("BARS_PROVIDER is set in the environment")
    fresh = Settings(_env_file=None)  # type: ignore[call-arg]
    assert fresh.bars_provider == "webull"


def test_option_contracts_follows_pagination_and_w_retry():
    """The listing caps at 200 rows/page; every page must be collected."""
    w = WebullBars.__new__(WebullBars)
    pages = {
        None: {"data": [{"symbol": "SPXW261215C06900000", "strike_price": "6900"}],
               "pagination_key": "k1"},
        "k1": {"data": [{"symbol": "SPXW261215P06930000", "strike_price": "6930"},
                        {"symbol": "SPXW261215C06900000", "strike_price": "6900"}],
               "pagination_key": None},
    }
    calls = []

    def fake(method, **params):
        calls.append(dict(params))
        return pages[params.get("pagination_key")]

    w.request = fake
    rows = w.option_contracts("SPXW", start="2026-12-15", end="2026-12-15")
    assert [r["symbol"] for r in rows] == ["SPXW261215C06900000", "SPXW261215P06930000"]
    assert "pagination_key" not in calls[0] and calls[1]["pagination_key"] == "k1"

    calls2 = []

    def fake2(method, **params):
        calls2.append(dict(params))
        if params["root_symbol"] == "SPX":
            return {"data": []}
        return pages[params.get("pagination_key")]

    w.request = fake2
    rows = w.option_contracts("SPX", start="2026-12-15", end="2026-12-15")
    assert len(rows) == 2
    assert calls2[0]["root_symbol"] == "SPX" and calls2[1]["root_symbol"] == "SPXW"


def test_repair_candidates_grid_and_exclusion():
    from src.data.wb_chain import _grid_step, repair_candidates

    assert _grid_step("SPXW") == 5.0 and _grid_step("QQQ") == 1.0
    cached = {"SPXW261214P06930000"}
    cands = repair_candidates(cached, 6932.0, "SPXW", "2026-12-14", band=10)
    syms = {c[0] for c in cands}
    assert "SPXW261214P06930000" not in syms          # already cached
    assert "SPXW261214C06930000" in syms              # same strike, other side
    assert "SPXW261214P06925000" in syms and "SPXW261214P06940000" in syms
    assert all(c[1] % 5 == 0 for c in cands)
    q = repair_candidates(set(), 630.4, "QQQ", "2026-12-10", band=2)
    assert {c[1] for c in q} == {628.0, 629.0, 630.0, 631.0, 632.0, 633.0}
    assert all(len(c[0]) == len("QQQ261210C00630000") for c in q)
