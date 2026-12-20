"""Taken-signal markers — the human half of the record."""
import json

from src.journal.taken import (
    is_taken,
    load_taken,
    record_taken,
    signal_key,
    taken_path,
)


def rec(bar_ts="2026-10-29 12:48:00", type_="PUT_BREAKOUT"):
    return {"symbol": "qqq", "type": type_, "bar_ts": bar_ts, "price": 714.67,
            "verdict": "SKIP", "tier": "C", "score": 40}


def test_key_is_stable_and_shared():
    assert signal_key(rec()) == "QQQ|PUT_BREAKOUT|2026-10-29 12:48:00"


def test_record_and_reload(tmp_path):
    f = str(tmp_path / "taken.jsonl")
    record_taken(rec(), file=f)
    taken = load_taken(f)
    assert signal_key(rec()) in taken
    assert taken[signal_key(rec())]["verdict"] == "SKIP"


def test_is_taken_roundtrip(tmp_path):
    f = str(tmp_path / "taken.jsonl")
    assert is_taken(rec(), file=f) is False
    record_taken(rec(), file=f)
    assert is_taken(rec(), file=f) is True


def test_last_write_wins(tmp_path):
    f = str(tmp_path / "taken.jsonl")
    record_taken(rec(), file=f, note="first")
    record_taken(rec(), file=f, note="second")
    taken = load_taken(f)
    assert len(taken) == 1
    assert taken[signal_key(rec())]["note"] == "second"


def test_missing_file_is_empty():
    assert load_taken("/nonexistent/does-not-exist.jsonl") == {}


def test_corrupt_line_skipped(tmp_path):
    f = tmp_path / "taken.jsonl"
    f.write_text('{"key": "A|B|C"}\nnot json\n{"key": "D|E|F"}\n')
    taken = load_taken(str(f))
    assert set(taken) == {"A|B|C", "D|E|F"}


def test_record_is_valid_json_line(tmp_path):
    f = str(tmp_path / "taken.jsonl")
    record_taken(rec(), file=f)
    line = json.loads(open(f).read().strip())
    assert line["symbol"] == "QQQ"
    assert "taken_at" in line


def test_path_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("TAKEN_FILE", str(tmp_path / "x.jsonl"))
    assert taken_path() == tmp_path / "x.jsonl"
