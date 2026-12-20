import json

from src.data.gex_replay import ArchiveGexReplay
from src.engine.scoring import score_signal


def context():
    return {"_data_as_of": "2026-11-09T15:00:00Z", "_ladder_as_of": "2026-11-09T15:00:00Z",
            "_flow_as_of": "2026-11-09T15:00:00Z", "_stale": False, "_ladder_stale": False,
            "_flow_stale": False, "_score_enabled": True, "_gex_points": 5, "_flow_points": 5,
            "_ladder_enabled": True, "_structure_enabled": True, "gex_regime": "negative",
            "gex_shape": "negative", "gex_spot": 700., "gex_flip": None, "ndf": 1e8,
            "fep": 699., "threshold_long": 1e7, "threshold_short": -1e7,
            "ladder": [{"strike": 699., "total": -1e9}, {"strike": 704., "total": 2e9}]}


def test_normalized_context_replays_same_score_without_machine_clock(tmp_path):
    path = tmp_path / "archive.jsonl"
    ctx = context()
    ctx["_ladder_prev"] = {699.: -5e8, 704.: 1e9}
    path.write_text(json.dumps({"ts": "2026-11-09T10:00:01-05:00", "scoring_context": ctx}) + "\n")
    replay = ArchiveGexReplay(path)
    saved = replay.at("2026-11-09T10:00:10-05:00", price=700.)
    assert saved["_replay_valid"] is True
    assert saved["_ladder_prev"][699.] == -5e8
    for profile in ("baseline", "experimental"):
        live = score_signal("CALL_BREAKOUT", {"gex": ctx, "gex_score_eligible": True},
                            profile=profile)
        restored = score_signal("CALL_BREAKOUT", {"gex": saved, "gex_score_eligible": True},
                                profile=profile)
        assert live.total == restored.total
        assert live.breakdown == restored.breakdown
    saved["ladder"][0]["total"] = 999
    assert replay.at("2026-11-09T10:00:10-05:00")["ladder"][0]["total"] == -1e9


def test_no_future_or_distant_frame(tmp_path):
    path = tmp_path / "archive.jsonl"
    path.write_text(json.dumps({"ts": "2026-11-09T10:00:05-05:00", "scoring_context": context()}))
    replay = ArchiveGexReplay(path)
    assert replay.at("2026-11-09T10:00:04-05:00") is None
    assert replay.at("2026-11-09T10:00:30-05:00") is None
    assert replay.at("2026-11-09T19:00:05-05:00") is None


def test_legacy_write_time_never_certifies_vendor_freshness(tmp_path):
    path = tmp_path / "archive.jsonl"
    path.write_text(json.dumps({"ts": "2026-11-09T10:00:05-05:00", "regime": "negative",
                                "net_gex": -1., "ladder": context()["ladder"]}))
    ctx = ArchiveGexReplay(path).at("2026-11-09T10:00:10-05:00")
    assert ctx["_stale"] is True
    assert ctx["_replay_valid"] is False
    assert ctx["ladder"] == []


def test_future_source_clock_is_rejected_even_in_past_frame(tmp_path):
    path = tmp_path / "archive.jsonl"
    ctx = context()
    ctx["_data_as_of"] = "2026-11-09T16:00:00Z"
    path.write_text(json.dumps({"ts": "2026-11-09T15:00:01Z", "scoring_context": ctx}))
    saved = ArchiveGexReplay(path).at("2026-11-09T15:00:10Z")
    assert saved["_replay_valid"] is False


def test_source_clocks_independent(tmp_path):
    path = tmp_path / "archive.jsonl"
    ctx = context()
    ctx["_ladder_as_of"] = "2026-11-09T14:55:00Z"
    path.write_text(json.dumps({"ts": "2026-11-09T15:00:01Z", "scoring_context": ctx}))
    saved = ArchiveGexReplay(path).at("2026-11-09T15:00:10Z")
    assert not saved["_stale"] and not saved["_flow_stale"]
    assert saved["_ladder_stale"] and not saved["ladder"]


async def test_watch_replay_uses_archived_context_and_never_collects(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pandas as pd

    import src.data.databento as databento
    import src.engine.regime as regimes
    import src.engine.signal_detector as detector
    import src.runner.watch as watch
    from src.config import settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "scoring_profile", "baseline")
    bars = pd.DataFrame({"open": 101., "high": 102., "low": 99., "close": 101., "volume": 1000.},
                        index=pd.date_range("2026-11-09 08:00", periods=120, freq="min"))
    monkeypatch.setattr(databento, "available", lambda: True)
    monkeypatch.setattr(databento, "load_range", lambda *a: bars.copy())
    monkeypatch.setattr(watch, "_prepend_warmup", lambda frame, *a: frame)
    monkeypatch.setattr(watch, "load_brief_state", lambda **kw: None)
    monkeypatch.setattr(watch, "_confirmed_signal", lambda *a, **kw: None)
    monkeypatch.setattr(regimes, "detect_regime", lambda *a: SimpleNamespace(value="trending_up"))
    live = AsyncMock(side_effect=AssertionError("replay must not request live GEX"))
    collect = AsyncMock()
    monkeypatch.setattr(watch, "_get_gex_context", live)
    monkeypatch.setattr(watch, "_collect_outcomes", collect)

    class Detector:
        def evaluate(self, *args):
            return [SimpleNamespace(signal_type=SimpleNamespace(value="CALL_BREAKOUT"),
                                    entry_price=101.)]

    monkeypatch.setattr(detector, "SignalDetector", Detector)
    ctx = context()
    ctx.update(_data_as_of="2026-11-09T14:58:50Z", _ladder_as_of="2026-11-09T14:58:50Z",
               _flow_as_of="2026-11-09T14:58:50Z", _flow_stale=True,
               _ladder_enabled=False, _structure_enabled=False,
               gex_spot=101., gex_regime="positive", ladder=[])
    (tmp_path / "data").mkdir()
    path = tmp_path / "data/gex_archive_QQQ_2026-11-09.jsonl"
    path.write_text(json.dumps({"ts": "2026-11-09T14:58:55Z", "scoring_context": ctx}))
    _, signals, _, _ = await watch._load_today("QQQ", day="2026-11-09", collect=True)
    captured = [s for s in signals if s["ctx"].get("gex_score_eligible")]
    assert captured
    assert captured[-1]["ctx"]["gex_score_adjustment"] == -5
    assert captured[-1]["ctx"]["detected_at"] == "2026-11-09T14:59:00+00:00"
    assert captured[-1]["ctx"]["snapshot_origin"] == "historical_replay"
    live.assert_not_called()
    collect.assert_not_awaited()
