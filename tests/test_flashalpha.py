"""FlashAlpha contract, quota and advisory-display tests (no live requests)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from flashalpha import RateLimitError, TierRestrictedError

from src.data.flashalpha import FlashAlphaProvider, normalize_gex, snapshot_context
from src.runner import watch

NOW = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)


def responses(*, age=10, flip_status="available"):
    stamp = (NOW - timedelta(seconds=age)).isoformat()
    feeds = {"equity_feed": stamp, "equity_options_feed": stamp,
             "oi_feed": "2026-10-19T20:00:00Z"}
    return (
        {"symbol": "AAPL", "net_gex": -634_000_000, "underlying_price": 200,
         "data_as_of": feeds},
        {"symbol": "AAPL", "data_as_of": feeds,
         "levels": {"gamma_flip": 201, "gamma_flip_status": flip_status,
                    "call_wall": 205, "put_wall": 195}},
    )


def provider(tmp_path, **kwargs):
    client = Mock()
    client.gex.return_value, client.exposure_levels.return_value = responses()
    return FlashAlphaProvider("", client=client,
                              budget_path=tmp_path / "usage.db", **kwargs)


def test_normalization_units_and_no_invented_ratio():
    ctx = snapshot_context(normalize_gex(*responses(), now=NOW), 200, now=NOW)
    assert ctx["gex_net"] == -0.634
    assert ctx["_units"] == "bn$/1%"
    assert ctx["gex_regime"] == "negative"
    assert "gex_ratio" not in ctx
    assert ctx["above_gamma_flip"] is False
    assert ctx["_freshness_seconds"] == 10
    assert not ctx["_stale"]  # yesterday's OI is not stale quote data


def test_withheld_flip_is_not_published():
    ctx = normalize_gex(*responses(flip_status="uncertain_root_path"), now=NOW)
    assert ctx["gex_flip"] is None


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), "oops"])
def test_invalid_exposure_rejected(value):
    gex, levels = responses()
    gex["net_gex"] = value
    with pytest.raises(ValueError):
        normalize_gex(gex, levels)


def test_missing_feed_timestamp_is_unknown_not_fresh():
    gex, levels = responses()
    levels.pop("data_as_of")
    ctx = snapshot_context(normalize_gex(gex, levels), now=NOW)
    assert ctx["_stale"]
    assert ctx["_freshness_seconds"] is None


def test_cached_age_and_proximity_are_updated(tmp_path):
    p = provider(tmp_path)
    p.get_gex_context("AAPL", 200, now=NOW)
    ctx = p.get_gex_context("AAPL", 205, now=NOW + timedelta(seconds=300))
    assert p.client.gex.call_count == 1
    assert p.client.exposure_levels.call_count == 1
    assert ctx["_stale"]
    assert ctx["_freshness_seconds"] == 310
    assert ctx["above_gamma_flip"]
    assert ctx["near_call_wall"]


def test_budget_survives_restart_and_is_shared(tmp_path):
    p = provider(tmp_path, daily_budget=2, refresh_seconds=60)
    assert p.get_gex_context("AAPL", now=NOW)
    restarted = provider(tmp_path, daily_budget=2)
    assert restarted.get_gex_context("MSFT", now=NOW) is None
    restarted.client.gex.assert_not_called()
    assert restarted.get_gex_context("AAPL", now=NOW + timedelta(days=1))


def test_no_key_makes_no_requests(tmp_path):
    p = FlashAlphaProvider("", budget_path=tmp_path / "unused.db")
    assert p.get_gex_context("SPY") is None
    assert not (tmp_path / "unused.db").exists()


def test_tier_error_not_retried_each_poll(tmp_path):
    p = provider(tmp_path)
    p.client.gex.side_effect = TierRestrictedError("restricted", status_code=403)
    assert p.get_gex_context("SPY", now=NOW) is None
    assert p.get_gex_context("SPY", now=NOW + timedelta(hours=1)) is None
    assert p.client.gex.call_count == 1
    p.client.exposure_levels.assert_not_called()


def test_error_keeps_cache_with_real_age(tmp_path):
    p = provider(tmp_path, refresh_seconds=60)
    p.get_gex_context("AAPL", now=NOW)
    p.client.gex.side_effect = TimeoutError()
    ctx = p.get_gex_context("AAPL", now=NOW + timedelta(seconds=180))
    assert ctx["_stale"]
    assert ctx["_freshness_seconds"] == 190


def test_rate_limit_obeys_retry_after(tmp_path):
    p = provider(tmp_path, refresh_seconds=60)
    p.client.gex.side_effect = RateLimitError("quota", status_code=429, retry_after=3600)
    assert p.get_gex_context("AAPL", now=NOW) is None
    assert p.get_gex_context("AAPL", now=NOW + timedelta(minutes=10)) is None
    assert p.client.gex.call_count == 1


def test_refresh_after_ttl(tmp_path):
    p = provider(tmp_path, refresh_seconds=60)
    p.get_gex_context("AAPL", now=NOW)
    p.get_gex_context("AAPL", now=NOW + timedelta(seconds=61))
    assert p.client.gex.call_count == 2
    assert p.client.exposure_levels.call_count == 2


def test_stale_vendor_snapshot_is_not_hidden_by_fallback(monkeypatch):
    import src.data.flashalpha as fa

    ctx = {"_stale": True, "_provider": "flashalpha"}
    monkeypatch.setattr(fa, "get_gex_context", lambda *args: ctx)
    fallback = Mock()
    monkeypatch.setattr(watch, "_fetch_gex", fallback)
    assert watch._get_gex_context("AAPL", 200) is ctx
    fallback.assert_not_called()


def test_wrapper_uses_flashalpha_without_fallback(monkeypatch):
    import src.data.flashalpha as fa

    ctx = {"_stale": False, "_provider": "flashalpha"}
    monkeypatch.setattr(fa, "get_gex_context", lambda *args: ctx)
    fallback = Mock()
    monkeypatch.setattr(watch, "_fetch_gex", fallback)
    assert watch._get_gex_context("AAPL", 200) is ctx
    fallback.assert_not_called()


def test_wrapper_labels_and_caches_fallback(monkeypatch):
    import src.data.flashalpha as fa

    monkeypatch.setattr(fa, "get_gex_context", lambda *args: None)
    monkeypatch.setattr(watch, "_GEX_FALLBACK_CACHE", {})
    fallback = Mock(return_value={"_provider": "yfinance", "gex_net": 0.1,
                                 "gex_flip": None, "gex_regime": "positive"})
    monkeypatch.setattr(watch, "_fetch_gex", fallback)
    ctx = watch._get_gex_context("SPY", 200)
    watch._get_gex_context("SPY", 201)
    assert fallback.call_count == 1
    text = watch._format_gex("CALL_BREAKOUT", ctx)
    assert "yfinance" in text
    assert "STALE/UNKNOWN" in text
    assert "local model estimate" in text


def test_gex_does_not_change_verdict():
    ctx = {"regime": "trending_up", "momentum": "building up", "tier": "A"}
    before = watch.explain("CALL_BREAKOUT", ctx)
    ctx["gex"] = snapshot_context(normalize_gex(*responses()), now=NOW)
    assert watch.explain("CALL_BREAKOUT", ctx) == before
    text = watch._format_gex("CALL_BREAKOUT", ctx["gex"])
    assert "flashalpha" in text
    assert "bn$/1%" in text
    assert "advisory" in text
