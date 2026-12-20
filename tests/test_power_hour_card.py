"""Power-hour card plumbing: record building, audit shape, display filter."""
import json

import pandas as pd
import pytest

import src.runner.watch as watch
from scripts.signal_dashboard import late_suppressed, power_hour_record

LADDER = [{"strike": s, "total": v * 1e9} for s, v in
          [(664, -3.4), (665, -3.7), (666, -0.1), (667, 5),
           (668, 30), (669, 40), (670, 28), (671, 4)]]


def _df(price=668.6, vwap=665.5):
    return pd.DataFrame({
        "close": [price, price], "vwap": [vwap, vwap],
        "atr5": [1.5, 1.5], "above_vwap": [True, True]})


def _gex():
    return {"gex_regime": "positive", "ladder": LADDER, "_stale": False}


@pytest.fixture(autouse=True)
def _fresh_tracker():
    watch._POWER_HOUR_TRACKER = None
    yield
    watch._POWER_HOUR_TRACKER = None


def test_card_builds_then_dedupes():
    now = "2026-12-02 15:30:00"
    card = watch._power_hour_card("QQQ", _df(), _gex(), now=now)
    assert card is not None
    assert card["type"] == "POWER_HOUR"
    assert card["ctx"]["decision_policy"] == "power_hour"
    assert card["ctx"]["power_hour"]["direction"] == "down"
    assert card["ctx"]["final_decision"]["stream"] == "power_hour"
    # Same state, same minute -> no repeat.
    assert watch._power_hour_card("QQQ", _df(), _gex(), now=now) is None


def test_card_quiet_outside_window():
    assert watch._power_hour_card("QQQ", _df(), _gex(),
                                  now="2026-12-02 10:30:00") is None
    assert watch._power_hour_card("QQQ", _df(), _gex(),
                                  now="2026-12-02 16:05:00") is None


def test_card_needs_fresh_gex():
    assert watch._power_hour_card("QQQ", _df(), {"ladder": LADDER, "_stale": True},
                                  now="2026-12-02 15:30:00") is None


def test_audit_writes_power_hour_line(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # The card's clock is a fixed test time, so bypass the "within 120s" gate.
    monkeypatch.setattr(watch, "_current_signal_bar", lambda *a, **k: True)
    card = watch._power_hour_card("QQQ", _df(), _gex(), now="2026-12-02 15:30:00")
    assert card is not None
    watch._audit_gexfocus(card)
    lines = (tmp_path / "data" / "gex_signal_audit.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["type"] == "POWER_HOUR"
    assert rec["decision_policy"] == "power_hour"
    assert rec["power_hour"]["geometry"]["pin"] == 669
    assert rec["reasons"]


def test_power_hour_record_and_late_filter():
    ph = {"type": "POWER_HOUR", "bar_ts": "2026-12-02T15:30:00",
          "power_hour": {"active": True}}
    assert power_hour_record(ph) and not late_suppressed(ph)
    normal_late = {"type": "PUT_PRICE_BREAKOUT", "bar_ts": "2026-12-02T15:30:00"}
    normal_early = {"type": "PUT_PRICE_BREAKOUT", "bar_ts": "2026-12-02T10:30:00"}
    assert late_suppressed(normal_late)          # hidden after 15:00
    assert not late_suppressed(normal_early)     # morning cards still show
