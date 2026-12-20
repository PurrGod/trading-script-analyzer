"""The context window's view of the level scanner (src/web/scanner_feed.py)."""

import asyncio

import httpx

from src.web.scanner_feed import fetch_scanner_state


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_feed_mirrors_alerts_events_and_status():
    def handler(request):
        if request.url.path == "/alerts":
            return httpx.Response(200, json={"in_session": True, "setups": [{"ticker": "SPX"}]})
        if request.url.path == "/events":
            assert request.url.params["limit"] == "40"
            return httpx.Response(200, json=[{"kind": "BREAK"}])
        return httpx.Response(200, json={"symbols": {"SPX": {"stale": False}}})

    out = asyncio.run(fetch_scanner_state("http://scanner", client=_client(handler)))
    assert out["ok"] is True
    assert out["alerts"]["setups"][0]["ticker"] == "SPX"
    assert out["events"][0]["kind"] == "BREAK"
    assert out["status"]["symbols"]["SPX"]["stale"] is False


def test_feed_reports_offline_scanner_with_a_hint():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    out = asyncio.run(fetch_scanner_state("http://scanner", client=_client(handler)))
    assert out["ok"] is False and out["error"] == "ConnectError"
    assert "scanner" in out["hint"]
