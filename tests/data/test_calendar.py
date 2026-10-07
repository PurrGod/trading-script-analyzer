"""Tests for the FRED economic calendar fetcher."""

from datetime import date

from src.data import calendar as cal


def test_no_key_returns_empty_without_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("should not call network without a key")

    monkeypatch.setattr(cal.requests, "get", boom)
    assert cal.fetch_events(None) == []
    assert cal.fetch_events("") == []


def test_filters_to_major_releases(monkeypatch):
    payload = {
        "release_dates": [
            {"release_id": 10, "release_name": "Consumer Price Index", "date": date.today().isoformat()},
            {"release_id": 11, "release_name": "Some Obscure Survey", "date": date.today().isoformat()},
            {"release_id": 12, "release_name": "FOMC Press Release", "date": date.today().isoformat()},
        ]
    }

    class Resp:
        status_code = 200

        def json(self):
            return payload

    monkeypatch.setattr(cal.requests, "get", lambda *a, **k: Resp())
    events = cal.fetch_events("fake-key")
    names = [e["name"] for e in events]
    assert "Consumer Price Index" in names
    assert "FOMC Press Release" in names
    assert "Some Obscure Survey" not in names
    # time hints attached
    cpi = next(e for e in events if e["name"] == "Consumer Price Index")
    assert cpi["time"] == "08:30 ET"


def test_has_event_today():
    today = date.today().isoformat()
    assert cal.has_event_today([{"name": "CPI", "date": today, "time": ""}]) is True
    assert cal.has_event_today([{"name": "CPI", "date": "2000-01-01", "time": ""}]) is False
    assert cal.has_event_today([]) is False
