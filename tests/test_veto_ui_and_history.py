import json
from types import SimpleNamespace
from unittest.mock import Mock

from src.runner import watch


def test_new_explanation_returns_final_not_competing_setup(monkeypatch):
    monkeypatch.setattr(watch, "gex_alignment", lambda *a: None)
    monkeypatch.setattr(watch, "gex_asymmetry", lambda *a: None)
    monkeypatch.setattr(watch, "gex_velocity_read", lambda *a: None)
    ctx = {"decision_policy": "risk_v2", "regime": "trending_up",
           "momentum": "building up", "score": 51, "tier": "B",
           "entry_price": 100., "entry_stop": 99., "entry_extension_atr": .3,
           "gex": {"_stale": False, "_ladder_stale": False, "gex_spot": 100.,
                   "ladder": [{"strike": 99., "total": -2e9},
                              {"strike": 100.25, "total": 2e9}]}}
    assert watch.explain_setup("CALL_BREAKOUT", ctx)[0] == "TAKE"
    assert watch.explain("CALL_BREAKOUT", ctx)[0] == "SKIP"


def test_ndf_uses_documented_larger_limit_and_new_cache_namespace(tmp_path, monkeypatch):
    from scripts import gex_replay_window as replay

    monkeypatch.setattr(replay, "CACHE", tmp_path)
    monkeypatch.setattr(replay, "_key", lambda: "test")
    old = tmp_path / "gex_ndf_qqq_2026-11-09.json"
    old.write_text(json.dumps({"data": [{"ndf": -99}]}))
    payload = {"data": [{"ndf": 1}]}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    get = Mock(return_value=response)
    monkeypatch.setattr(replay.httpx, "get", get)
    assert replay.fetch_ndf("QQQ", "2026-11-09") == payload["data"]
    assert get.call_args.kwargs["params"]["limit"] == 20000
    assert get.call_args.kwargs["params"]["every"] == 1
    assert json.loads(old.read_text())["data"][0]["ndf"] == -99
    assert replay.fetch_ndf("QQQ", "2026-11-09") == payload["data"]
    get.assert_called_once()


def test_greek_history_row_cap_remains_separate(tmp_path, monkeypatch):
    from scripts import gex_replay_window as replay

    monkeypatch.setattr(replay, "CACHE", tmp_path)
    monkeypatch.setattr(replay, "_key", lambda: "test")
    payload = {"data": [{"spot": 100.}]}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    get = Mock(return_value=response)
    monkeypatch.setattr(replay.httpx, "get", get)
    replay.fetch_gex("QQQ", "2026-11-09")
    assert get.call_args.kwargs["params"]["limit"] == 3000
