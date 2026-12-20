"""Tests for the GEX archive written by watch.

The shared state file is overwritten every write, so it only ever holds the
latest frame — everything the dashboard displayed earlier in the day was
lost. The vendor history API is not a substitute: it caps at 3000 records
(observed covering only 09:29-11:10 of a 364-frame session). The archive
keeps a full day at one frame per 30s.
"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import src.runner.watch as watch_mod
from scripts.gex_replay_window import fetch_archive


def _ctx(**over):
    base = {
        "gex_spot": 722.5, "gex_net": 3.2, "gex_regime": "positive",
        "gex_flip": 722.9, "ndf": 450e6, "fep": 721.0,
        "threshold_long": 16e6, "threshold_short": 20e6,
        "gex_velocity": 0.12, "_stale": False,
        "_greeks": {"gex": {"bars": [
            {"strike": 722.0, "total": 9e9},
            {"strike": 721.0, "total": 3e9},
        ]}},
    }
    base.update(over)
    return base


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(watch_mod, "_ARCHIVE_EVERY", 0.0)
    watch_mod._archive_last.clear()
    watch_mod._archive_sig.clear()
    (tmp_path / "data").mkdir()
    return tmp_path


def test_archive_appends_every_frame(workspace):
    watch_mod._archive_gex_frame("QQQ", _ctx())
    watch_mod._archive_gex_frame("QQQ", _ctx(ndf=500e6))

    # The archive is keyed by today's date, so the test must not hardcode one.
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    path = workspace / "data" / f"gex_archive_QQQ_{today}.jsonl"
    assert path.exists()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 2
    assert [r["ndf"] for r in rows] == [450e6, 500e6]


def test_archive_records_everything_the_replay_needs(workspace):
    watch_mod._archive_gex_frame("QQQ", _ctx())
    path = next((workspace / "data").glob("gex_archive_*.jsonl"))
    row = json.loads(path.read_text().splitlines()[0])
    for key in ("ts", "price", "net_gex", "flip", "ndf", "fep",
                "threshold_long", "threshold_short", "velocity", "ladder"):
        assert key in row, key
    assert len(row["ladder"]) == 2


def test_archive_is_rate_limited(workspace, monkeypatch):
    monkeypatch.setattr(watch_mod, "_ARCHIVE_EVERY", 30.0)
    watch_mod._archive_gex_frame("QQQ", _ctx())
    watch_mod._archive_gex_frame("QQQ", _ctx(ndf=1.0))
    path = next((workspace / "data").glob("gex_archive_*.jsonl"))
    assert len(path.read_text().splitlines()) == 1


def test_fetch_archive_returns_rows(workspace):
    watch_mod._archive_gex_frame("QQQ", _ctx())
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    rows = fetch_archive("QQQ", today)
    assert len(rows) == 1
    assert rows[0]["ndf"] == 450e6


def test_fetch_archive_missing_file_is_empty(workspace):
    assert fetch_archive("QQQ", "2026-01-01") == []


def test_archive_collapses_a_frozen_feed(workspace, monkeypatch):
    """A dead feed used to append the identical stale snapshot every 5 s.

    2026-12-17: 3,921 identical rows by 12:19, all stale=True, which buried the
    real morning gap and made the window look live when it was frozen.
    """
    monkeypatch.setattr(watch_mod, "_ARCHIVE_STALE_EVERY", 60.0)
    watch_mod._archive_sig.clear()
    frozen = _ctx(_stale=True)
    watch_mod._archive_gex_frame("QQQ", frozen)
    watch_mod._archive_gex_frame("QQQ", dict(frozen))   # same snapshot, no time
    watch_mod._archive_gex_frame("QQQ", dict(frozen))
    path = next((workspace / "data").glob("gex_archive_*.jsonl"))
    assert len(path.read_text().splitlines()) == 1

    # A live (non-stale) frame is still written every time.
    watch_mod._archive_gex_frame("QQQ", _ctx(_stale=False))
    watch_mod._archive_gex_frame("QQQ", _ctx(_stale=False, ndf=1e6))
    assert len(path.read_text().splitlines()) == 3


def test_archive_collapses_frozen_feed_whose_age_counter_ticks(workspace, monkeypatch):
    """`_freshness_seconds` changes every poll even when the snapshot is frozen.

    TSLA 2026-12-18 post-close wrote 202 identical stale rows every ~5 s
    because the age counter was part of the dedupe signature.
    """
    monkeypatch.setattr(watch_mod, "_ARCHIVE_STALE_EVERY", 60.0)
    watch_mod._archive_sig.clear()
    for age in (10, 15, 20, 25):
        watch_mod._archive_gex_frame(
            "QQQ", _ctx(_stale=True, _freshness_seconds=age,
                        _ladder_prev_seconds=300 + age))
    path = next((workspace / "data").glob("gex_archive_*.jsonl"))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 1


def test_archive_writes_first_stale_frame_after_live(workspace, monkeypatch):
    monkeypatch.setattr(watch_mod, "_ARCHIVE_STALE_EVERY", 60.0)
    watch_mod._archive_sig.clear()
    watch_mod._archive_gex_frame("QQQ", _ctx(_stale=False))
    for age in (1, 2, 3):
        watch_mod._archive_gex_frame("QQQ", _ctx(_stale=True, _freshness_seconds=age))
    path = next((workspace / "data").glob("gex_archive_*.jsonl"))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["stale"] for r in rows] == [False, True]
