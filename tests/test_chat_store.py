"""Persistent MCP chat log: append, per-day read, day list, clear."""

from datetime import datetime
from zoneinfo import ZoneInfo

from src.data import chat_store

ET = ZoneInfo("America/New_York")


def test_append_and_read_day(tmp_path):
    db = tmp_path / "chat.sqlite"
    t = datetime(2026, 12, 4, 10, 0, tzinfo=ET)
    chat_store.append("user", "ISM actual?", db=db, now=t)
    chat_store.append("assistant", "55.8", ["us_macro"], db=db, now=t)
    msgs = chat_store.day_messages("2026-12-04", db=db)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[1]["tools"] == ["us_macro"]
    assert msgs[1]["content"] == "55.8"


def test_days_grouping_and_clear(tmp_path):
    db = tmp_path / "chat.sqlite"
    chat_store.append("user", "a", db=db, now=datetime(2026, 12, 4, 9, 0, tzinfo=ET))
    chat_store.append("user", "b", db=db, now=datetime(2026, 12, 4, 11, 0, tzinfo=ET))
    chat_store.append("user", "c", db=db, now=datetime(2026, 12, 5, 9, 0, tzinfo=ET))
    assert chat_store.days(db=db) == [{"day": "2026-12-04", "count": 2},
                                      {"day": "2026-12-05", "count": 1}]
    assert chat_store.clear_day("2026-12-04", db=db) == 2
    assert chat_store.day_messages("2026-12-04", db=db) == []
    assert chat_store.day_messages("2026-12-05", db=db)[0]["content"] == "c"


def test_missing_db_is_empty(tmp_path):
    assert chat_store.day_messages("2026-12-04", db=tmp_path / "no.sqlite") == []
    assert chat_store.days(db=tmp_path / "no.sqlite") == []
