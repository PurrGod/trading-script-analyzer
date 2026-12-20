"""Live-context clock helpers — every shown time carries its date.

An undated calendar line is how an FOMC release was read onto the wrong day,
and a UTC HH:MM put headline times three hours off. These lock both.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from scripts.live_context import event_when, headline_when

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=ET)      # Nov 2 2026 is EST (UTC-5)


def test_headline_time_is_ET_and_dated_when_not_today():
    assert headline_when("2026-11-02T18:40:00+00:00", NOW) == "13:40"   # UTC-5
    assert headline_when("2026-10-30T13:00:00+00:00", NOW) == "10-30 09:00"
    assert headline_when("", NOW) == "  :  "
    assert headline_when("not-a-date", NOW) == "  :  "


def test_event_date_is_never_dropped():
    assert event_when("2026-11-02", "14:00 ET", NOW) == "TODAY 14:00 ET"
    assert event_when("2026-11-05", "08:30 ET", NOW) == "THU 11-05 08:30 ET"
    assert event_when("", "08:30 ET", NOW) == "08:30 ET"      # no date given
