"""Tests for the free RSS headline fetcher."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from src.data import news


def _rss(items):
    parts = ['<?xml version="1.0"?><rss><channel>']
    for title, pub in items:
        parts.append(f"<item><title>{title}</title><pubDate>{pub}</pubDate></item>")
    parts.append("</channel></rss>")
    return "".join(parts)


def test_parse_feed_filters_old_items():
    now = datetime.now(timezone.utc)
    fresh = format_datetime(now - timedelta(hours=1))
    old = format_datetime(now - timedelta(hours=48))
    xml = _rss([("Fresh headline", fresh), ("Old headline", old)])
    items = news._parse_feed("Test", xml, max_age_hours=18)
    titles = [i["title"] for i in items]
    assert "Fresh headline" in titles
    assert "Old headline" not in titles
    assert items[0]["source"] == "Test"


def test_parse_feed_handles_bad_xml():
    assert news._parse_feed("Test", "not xml", 18) == []


def test_fetch_headlines_dedupes_and_limits(monkeypatch):
    now = datetime.now(timezone.utc)
    pub = format_datetime(now)
    xml = _rss([("Same title", pub), ("Same title", pub), ("Other", pub)])

    class Resp:
        status_code = 200
        text = xml

    monkeypatch.setattr(news.requests, "get", lambda *a, **k: Resp())
    out = news.fetch_headlines(limit=5)
    titles = [h["title"] for h in out]
    assert titles.count("Same title") == 1
    assert len(out) == 2


def test_fetch_headlines_survives_network_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no network")

    monkeypatch.setattr(news.requests, "get", boom)
    assert news.fetch_headlines() == []
