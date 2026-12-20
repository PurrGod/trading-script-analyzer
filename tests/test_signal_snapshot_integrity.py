"""Live capture is immutable; later bars update outcomes, not decisions."""
from contextlib import asynccontextmanager
from copy import deepcopy

import pandas as pd
import pytest
from sqlalchemy import select

from src.data.outcome_collector import build_outcome
from src.db.models import SignalFeature, SignalOutcome
from src.db.repository import SignalFeatureRepository, SignalOutcomeRepository
from src.engine.context import add_all_context
from src.runner.watch import _collect_outcomes, _current_signal_bar, _gex_session_bar, _naive_utc


def frame(n=40, start="2020-11-09 10:00"):
    return pd.DataFrame(
        {"open": 100., "high": 102., "low": 99., "close": 101., "volume": 1000.},
        index=pd.date_range(start, periods=n, freq="min"),
    )


def test_provider_survives_context_enrichment():
    bars = frame(120)
    bars.attrs = {"bars_provider": "webull", "delay_minutes": 0}
    assert bars.tail(110).copy().attrs == bars.attrs
    assert add_all_context(bars).attrs == bars.attrs


def test_recency_guard_rejects_old_future_and_weekend_bars():
    now = pd.Timestamp("2026-11-09 19:21", tz="America/New_York")
    assert _current_signal_bar("2026-11-09 19:20", now=now)
    assert not _current_signal_bar("2026-11-09 15:59", now=now)
    assert not _current_signal_bar("2026-11-09 19:22", now=now)
    assert not _current_signal_bar("2026-11-07 10:00", now="2026-11-07 10:01")
    assert _gex_session_bar("2026-11-09 15:59")
    assert not _gex_session_bar("2026-11-09 19:20")
    assert not _gex_session_bar("2026-11-09 08:20")


async def test_feature_snapshot_is_first_write_wins(test_session):
    repo = SignalFeatureRepository()
    args = dict(symbol="QQQ", signal_type="CALL_BREAKOUT", bar_ts=_naive_utc("2020-11-09 10:00"))
    original = repo.to_feature(**args, verdict="TAKE", ctx={
        "score": 75, "gex_score_eligible": True, "gex": {"ndf": 100., "gex_net": 2.}})
    await repo.upsert(test_session, original)
    text = original.features
    later = repo.to_feature(**args, verdict="SKIP", ctx={
        "score": 10, "gex_score_eligible": False, "gex": {"ndf": -500., "gex_net": -5.}})
    stored = await repo.upsert(test_session, later)
    assert stored is original
    assert stored.features == text
    assert stored.verdict == "TAKE" and stored.score == 75
    assert stored.ndf == 100.


def test_partial_window_is_not_a_resolved_30_bar_label():
    row = build_outcome(symbol="QQQ", signal_type="CALL_BREAKOUT", bar_ts="2020-11-09 10:00",
                        entry_price=100., bars=frame(5), entry_index=0, atr=1.)
    assert row.bars_available == 4
    assert not row.resolved


def test_rth_outcome_does_not_consume_afterhours_or_next_day():
    bars = pd.concat([frame(45, "2020-11-09 15:50"), frame(40, "2020-11-10 09:30")])
    row = build_outcome(symbol="QQQ", signal_type="CALL_BREAKOUT", bar_ts="2020-11-09 15:50",
                        entry_price=100., bars=bars, entry_index=0, atr=1.)
    assert row.bars_available == 9
    assert not row.resolved


async def test_completed_outcome_cannot_be_downgraded(test_session):
    args = dict(symbol="QQQ", signal_type="CALL_BREAKOUT", bar_ts="2020-11-09 10:00",
                entry_price=100., entry_index=0, atr=1.)
    repo = SignalOutcomeRepository()
    original = await repo.upsert(test_session, build_outcome(**args, bars=frame(40)))
    await repo.upsert(test_session, build_outcome(**args, bars=frame(2)))
    assert original.resolved and original.bars_available == 30


@pytest.fixture
def isolated_collector(monkeypatch, test_session):
    import src.db.database as database
    import src.data.outcome_collector as collector

    @asynccontextmanager
    async def session_scope():
        yield test_session

    monkeypatch.setattr(database, "get_async_session_factory", lambda: session_scope)
    monkeypatch.setattr(collector, "append_sidecar", lambda *a, **k: None)


async def test_resolve_without_redetection_preserves_original_inputs(
    test_session, isolated_collector, monkeypatch,
):
    import src.runner.watch as watch

    monkeypatch.setattr(watch, "_current_signal_bar", lambda ts: True)
    ctx = {"snapshot_version": 2, "verdict": "TAKE", "score": 75, "entry_price": 100., "outcome_atr": 2.,
           "gex_score_eligible": True, "gex": {"ndf": 100.}}
    signal = {"symbol": "QQQ", "type": "CALL_BREAKOUT", "bar_ts": frame().index[0],
              "price": 100., "ctx": ctx, "_bars": frame(1), "_index": 0, "_atr": 2.}
    await _collect_outcomes([signal], symbol="QQQ", bars=frame(1))
    stored = (await test_session.execute(select(SignalFeature))).scalar_one()
    frozen = stored.features
    later = deepcopy(signal)
    later.update(price=500., _bars=frame(), _atr=100.)
    later["ctx"].update(verdict="SKIP", score=5, gex_score_eligible=False)
    await _collect_outcomes([later], symbol="QQQ", bars=frame())
    assert stored.features == frozen
    outcome = (await test_session.execute(select(SignalOutcome))).scalar_one()
    assert outcome.resolved
    assert outcome.entry_price == 100.
    assert outcome.mfe_atr == 1.  # (102 - frozen 100) / frozen ATR 2
    # Still resolves correctly even when no signals fire on this poll.
    await _collect_outcomes([], symbol="QQQ", bars=frame())
    assert stored.features == frozen


async def test_afterhours_poll_cannot_insert_old_signals(test_session, isolated_collector):
    signal = {"symbol": "QQQ", "type": "CALL_BREAKOUT", "bar_ts": frame().index[0],
              "price": 100., "ctx": {"verdict": "TAKE"},
              "_bars": frame(), "_index": 0, "_atr": 1.}
    await _collect_outcomes([signal], symbol="QQQ", bars=frame())
    assert (await test_session.execute(select(SignalFeature))).scalars().all() == []
    assert (await test_session.execute(select(SignalOutcome))).scalars().all() == []


async def test_pending_labels_start_after_detection_minute(test_session, isolated_collector, monkeypatch):
    import src.runner.watch as watch

    monkeypatch.setattr(watch, "_current_signal_bar", lambda ts: True)
    ctx = {"snapshot_version": 2, "verdict": "TAKE", "entry_price": 100., "outcome_atr": 1.,
           "outcome_window_anchor": "2020-11-09 10:01:00"}
    signal = {"symbol": "QQQ", "type": "CALL_BREAKOUT", "bar_ts": frame().index[0],
              "price": 100., "ctx": ctx, "_bars": frame(1), "_index": 0, "_atr": 1.}
    await _collect_outcomes([signal], symbol="QQQ", bars=frame(1))
    forward = frame()
    forward["close"] = [100. + i for i in range(len(forward))]
    forward["high"] = forward["close"] + 1.
    forward["low"] = forward["close"] - 1.
    await _collect_outcomes([], symbol="QQQ", bars=forward)
    outcome = (await test_session.execute(select(SignalOutcome))).scalar_one()
    assert outcome.resolved
    assert outcome.exit_price == 131.  # 30 full minutes after 10:01, not after 10:00


def test_missing_minute_cannot_be_hidden_by_thirty_later_bars():
    bars = frame().drop(frame().index[10])
    row = build_outcome(symbol="QQQ", signal_type="CALL_BREAKOUT", bar_ts="2020-11-09 10:00",
                        entry_price=100., bars=bars, entry_index=0, atr=1.)
    assert row.bars_available == 30
    assert not row.resolved


def test_archive_preserves_source_clocks_and_stale_flags(tmp_path, monkeypatch):
    import json
    from src.runner.watch import _archive_gex_frame, _archive_last

    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(_archive_last, "TEST", 0.)
    _archive_gex_frame("TEST", {"_data_as_of": "2020-11-09T16:00:00-05:00",
                              "_ladder_as_of": "2020-11-09T15:59:00-05:00",
                              "_stale": True, "_ladder_stale": True})
    record = json.loads(next((tmp_path / "data").glob("*.jsonl")).read_text())
    assert record["stale"] and record["ladder_stale"]
    assert record["data_as_of"] != record["ts"]
    assert record["schema_version"] == 3
    assert record["scoring_context"]["_stale"] is True
    assert isinstance(record["regular_hours"], bool)


async def test_live_watch_scores_latest_gex_and_retains_provider(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import src.data.bars as source
    import src.engine.signal_detector as detector
    import src.runner.watch as watch
    from src.config import settings

    now = pd.Timestamp.now(tz="America/New_York").tz_localize(None).floor("min")
    bars = frame(120, now - pd.Timedelta(minutes=120))
    bars.attrs = {"bars_provider": "webull"}
    monkeypatch.setattr(source, "fetch_live_bars", AsyncMock(return_value=bars))
    monkeypatch.setattr(watch, "_write_vp_state", lambda *a: None)
    monkeypatch.setattr(watch, "load_brief_state", lambda **k: None)
    monkeypatch.setattr(watch, "_confirmed_signal", lambda *a, **kw: None)
    monkeypatch.setattr(settings, "scoring_profile", "baseline")
    # Deterministic clock, independent of the weekday running these tests.
    monkeypatch.setattr(watch, "_current_signal_bar", lambda ts:
                        0 <= (now - pd.Timestamp(ts)).total_seconds() <= 120)
    monkeypatch.setattr(watch, "_gex_session_bar", lambda ts: True)

    class Detector:
        def evaluate(self, w, symbol):
            return [SimpleNamespace(signal_type=SimpleNamespace(value="CALL_BREAKOUT"),
                                    entry_price=101.)]

    monkeypatch.setattr(detector, "SignalDetector", Detector)
    gex = {"_stale": False, "_flow_stale": True, "_score_enabled": True,
           "_gex_points": 5, "gex_regime": "positive", "gex_spot": 101., "ladder": []}
    provider = SimpleNamespace(context=lambda *a: gex)
    _, signals, _, _ = await watch._load_today("QQQ", live=True, gexfocus=provider)
    current = [s for s in signals if s["ctx"].get("gex_score_eligible")]
    assert current
    for signal in current:
        ctx = signal["ctx"]
        assert ctx["bars_provider"] == "webull"
        assert ctx["gex_score_adjustment"] == -5
        assert ctx["snapshot_version"] == 2
        assert ctx["gex"] is not gex
    for signal in signals:
        if not signal["ctx"].get("gex_score_eligible"):
            assert "gex" not in signal["ctx"]
