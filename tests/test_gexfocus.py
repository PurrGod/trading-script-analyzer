import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.data.gexfocus import GexFocusProvider, normalize_maps, normalize_stream
from src.engine.scoring import score_signal

NOW = datetime(2026, 10, 21, 15, 0, tzinfo=UTC)


def maps(stamp=NOW):
    return {"ticker": "SPY", "gex": {
        "ticker": "SPY", "ts_iso": stamp.isoformat(), "spot": 773,
        "net_exposure": 2e9, "max_strike": 775,
        "bars": [{"strike": 775, "calls": 4e9, "puts": -2e9,
                  "total": 2e9, "gross": None}]}, "vanna": None}


def stream(stamp=NOW):
    return {"ticker": "SPY", "ts": stamp.isoformat(), "price": 773,
            "gex_total": -1e9, "gamma_flip": 770, "ndf": 20,
            "threshold_long": 10, "threshold_short": -10, "fep": 772}


def provider():
    result = GexFocusProvider("not-a-real-key")
    result.maps["SPY"] = normalize_maps(maps(), "SPY")
    result.streams["SPY"] = normalize_stream(stream(), "SPY")
    return result


def test_normalize_nulls_and_no_invented_flip():
    result = normalize_maps(maps(), "SPY")
    assert "vanna" not in result
    assert result["gex"]["bars"][0]["gross"] is None
    p = GexFocusProvider("")
    p.maps["SPY"] = result
    ctx = p.context("SPY", now=NOW)
    assert ctx["gex_flip"] is None
    assert ctx["gex_net"] == 2
    assert ctx["gex_net_raw"] == 2e9
    assert ctx["gex_call_wall"] == 775
    assert ctx["gex_put_wall"] == 775
    assert ctx["_units"] == "bn vendor units"


def test_context_normalizes_symbol_case():
    # `watch` may be launched with a lower-case ticker (`watch --symbol qqq`),
    # but maps/streams are keyed UPPER-CASE by select_symbols. context() must
    # normalise the lookup or every read returns an empty map (no spot, no
    # ladder) — the 2026-12-10 "no ladder data yet" bug.
    p = provider()
    upper = p.context("SPY", now=NOW)
    lower = p.context("spy", now=NOW)
    assert lower["gex_net"] == upper["gex_net"] == -1
    assert lower["gex_spot"] == upper["gex_spot"] == 773
    assert len(lower["ladder"]) == len(upper["ladder"]) == 1
    assert lower["_stale"] == upper["_stale"] is False


def test_independent_freshness_and_stale_stream():
    p = provider()
    ctx = p.context("SPY", now=NOW)
    assert ctx["gex_net"] == -1
    assert ctx["gex_flip"] == 770
    assert ctx["_flow_stale"] is False
    ctx = p.context("SPY", now=NOW + timedelta(seconds=40))
    assert ctx["gex_net"] == 2  # REST still valid, WS no longer valid
    assert ctx["_stale"] is False
    assert ctx["_flow_stale"] is True
    assert ctx["gex_flip"] is None
    ctx = p.context("SPY", now=NOW + timedelta(days=1))
    assert ctx["_stale"] is True
    assert ctx["gex_regime"] == "unknown"


def test_reject_symbol_mismatch_and_missing_time():
    with pytest.raises(ValueError):
        normalize_maps(maps(), "QQQ")
    with pytest.raises(ValueError):
        normalize_stream({"ticker": "SPY"}, "SPY")


def test_future_time_and_nonfinite_values():
    p = provider()
    p.streams["SPY"] = normalize_stream(stream(NOW + timedelta(minutes=5)), "SPY")
    assert p.context("SPY", now=NOW)["_flow_stale"] is True
    data = stream()
    data["ndf"] = float("nan")
    data["gamma_flip"] = True
    result = normalize_stream(data, "SPY")
    assert result["ndf"] is None
    assert result["gamma_flip"] is None


def test_bounded_score_adjustments_and_baseline_switch():
    gex = provider().context("SPY", now=NOW)
    context = {"gex": gex}
    base = score_signal("CALL_BREAKOUT", context).total
    context["gex_score_eligible"] = True

    # The ladder factors are on by default now, so isolate them to assert the
    # ±5 regime/flow contract on its own.
    gex["_ladder_enabled"] = False
    adjusted = score_signal("CALL_BREAKOUT", context)
    assert adjusted.total == base + 10
    assert adjusted.breakdown["gex_structure"] == 5
    assert adjusted.breakdown["options_flow"] == 5

    # With the ladder enabled the adjustment may be larger, but stays bounded.
    gex["_ladder_enabled"] = True
    with_ladder = score_signal("CALL_BREAKOUT", context)
    assert 0 <= with_ladder.total <= 100
    assert with_ladder.total >= adjusted.total

    gex["_score_enabled"] = False
    assert score_signal("CALL_BREAKOUT", context).total == base


def test_previously_discarded_fields_surface_in_context():
    """Roadmap step #2: the premium splits, 0DTE flow and Greeks are logged.

    They must appear in the context (so the audit/feature snapshot captures
    them) and must NOT change a score — they are candidate factors only.
    """
    data = stream()
    data.update({
        "buy_premium": 5e6, "sell_premium": 3e6,
        "net_call_premium": 2e6, "net_put_premium": -1e6,
        "net_premium_0dte": 1.5e6, "gex_calls": 4e9, "gex_puts": -3e9,
        "delta_exposure": 8e8, "vanna_exposure": 1e7, "charm_exposure": -2e7,
        "max_gamma_strike": 775, "call_wall_gamma": 4e9, "put_wall_gamma": -2e9,
    })
    p = GexFocusProvider("not-a-real-key")
    p.maps["SPY"] = normalize_maps(maps(), "SPY")
    p.streams["SPY"] = normalize_stream(data, "SPY")

    ctx = p.context("SPY", now=NOW)
    for field in ("buy_premium", "sell_premium", "net_call_premium",
                  "net_put_premium", "net_premium_0dte", "gex_calls",
                  "gex_puts", "delta_exposure", "vanna_exposure",
                  "charm_exposure", "max_gamma_strike", "call_wall_gamma",
                  "put_wall_gamma"):
        assert ctx.get(field) is not None, field

    # Logged, but not scored: the same score with or without them.
    base = score_signal("CALL_BREAKOUT",
                        {"gex": provider().context("SPY", now=NOW)}).total
    with_new = score_signal("CALL_BREAKOUT",
                            {"gex": ctx, "gex_score_eligible": True}).total
    plain = score_signal("CALL_BREAKOUT",
                         {"gex": provider().context("SPY", now=NOW),
                          "gex_score_eligible": True}).total
    # The new fields do not add a scored factor: the only difference between
    # `with_new` and `plain` must be nothing attributable to them.
    assert with_new == plain
    assert base is not None


def test_stale_absent_or_replay_data_never_changes_score():
    context = {"gex_score_eligible": True}
    base = score_signal("PUT_BREAKOUT", context).total
    context["gex"] = provider().context("SPY", now=NOW + timedelta(days=1))
    assert score_signal("PUT_BREAKOUT", context).total == base
    context["gex"] = provider().context("SPY", now=NOW)
    context["gex_score_eligible"] = False
    assert score_signal("PUT_BREAKOUT", context).total == base


def test_flow_can_disagree_with_structure_and_scores_are_clamped():
    context = {"gex_score_eligible": True, "regime": "trending_up",
               "htf_15m_trend": "up", "session": "morning", "above_vwap": True,
               "above_prior_close": True, "vp_inside_value_area": False,
               "gex": provider().context("SPY", now=NOW)}
    assert score_signal("CALL_BREAKOUT", context).total <= 100
    # Negative gamma is NOT bearish: it favors expansion in either direction.
    result = score_signal("PUT_BREAKOUT", context)
    assert result.breakdown["gex_structure"] == 5
    assert result.breakdown["options_flow"] == -5


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_tasks():
    p = GexFocusProvider("test")
    p.client = AsyncMock()
    task = asyncio.create_task(asyncio.sleep(100))
    p.tasks = [task]
    await p.close()
    assert task.cancelled()
    p.client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_rest_auth_failure_backs_off_instead_of_latching(monkeypatch):
    """A 401 must retry, never kill the feed for the life of the process.

    Regression: 2026-12-17, one rejection after midnight set auth_failed, every
    loop exited, and the publisher rewrote its last cached snapshot as
    stale=True for 12 hours while the live windows sat frozen.
    """
    from src.data import gexfocus

    monkeypatch.setattr(gexfocus, "AUTH_RETRY_SECONDS", 0.01)
    p = gexfocus.GexFocusProvider("secret")
    response = type("Response", (), {"status_code": 401})()
    p.client = AsyncMock()
    p.client.get.return_value = response

    task = asyncio.create_task(p._poll_maps("SPY"))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert p.client.get.await_count >= 2      # kept retrying
    assert not p.auth_failed                  # and did not latch the feed off
    assert "rejected" in (p.statuses.get("SPY") or "")


@pytest.mark.asyncio
async def test_ws_auth_rejection_retries_not_returns(monkeypatch):
    """WS 1008/403 should retry with backoff, not exit permanently."""
    from unittest.mock import patch

    p = GexFocusProvider("secret")
    p.ws_logger = __import__("logging").getLogger("test.silent")

    class RejectingConnection:
        async def __aenter__(self):
            exc = Exception("simulated")
            exc.rcvd = type("Close", (), {"code": 1008})()
            raise exc

        async def __aexit__(self, *args):
            pass

    with patch("src.data.gexfocus.websockets.connect",
               lambda *a, **kw: RejectingConnection()):
        task = __import__("asyncio").create_task(p._stream("SPY"))
        for _ in range(50):
            await __import__("asyncio").sleep(0)
        # After a 1008 the loop must NOT have exited — it should be sleeping
        # through its backoff before reconnecting.
        assert not task.done(), "stream task exited permanently after 1008"
        assert "retrying" in p.status.lower()
        task.cancel()
        await __import__("asyncio").gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_parsing_out_of_order_and_cancellation(monkeypatch):
    import json
    import logging

    from src.data import gexfocus

    p = provider()
    p.ws_logger = logging.Logger("test.silent")

    class Socket:
        def __init__(self):
            self.messages = [json.dumps(stream(NOW + timedelta(seconds=1))),
                             json.dumps(stream(NOW - timedelta(seconds=1))),
                             '{"ticker":"QQQ"}']

        async def recv(self):
            if self.messages:
                return self.messages.pop(0)
            await asyncio.sleep(100)

    class Connection:
        async def __aenter__(self):
            return Socket()

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(gexfocus.websockets, "connect", lambda *a, **kw: Connection())
    task = asyncio.create_task(p._stream("SPY"))
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert p.streams["SPY"]["timestamp"] == (NOW + timedelta(seconds=1)).isoformat()


@pytest.mark.asyncio
async def test_watch_replay_never_starts_vendor(monkeypatch):
    from src.config import settings
    from src.runner import watch as module

    monkeypatch.setattr(settings, "gexfocus_api_key", "test-key")
    start = AsyncMock()
    monkeypatch.setattr(GexFocusProvider, "start", start)
    feed = AsyncMock()
    monkeypatch.setattr(module, "_watch_feed", feed)
    await module.watch(replay=True)
    start.assert_not_awaited()
    assert feed.call_args.kwargs["gexfocus"] is None


@pytest.mark.asyncio
async def test_watch_always_closes_vendor_on_failure(monkeypatch):
    from src.config import settings
    from src.runner import watch as module

    monkeypatch.setattr(settings, "gexfocus_api_key", "test-key")
    monkeypatch.setattr(GexFocusProvider, "start", AsyncMock())
    close = AsyncMock()
    monkeypatch.setattr(GexFocusProvider, "close", close)
    monkeypatch.setattr(module, "_watch_feed", AsyncMock(side_effect=RuntimeError("test")))
    with pytest.raises(RuntimeError):
        await module.watch()
    close.assert_awaited_once()
