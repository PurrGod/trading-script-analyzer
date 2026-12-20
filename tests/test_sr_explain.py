"""Zone attribution: episode grouping, symmetric outcomes, fresh-frame gamma."""

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.sr_explain import (  # noqa: E402
    classify_episode,
    gamma_at_strike,
    touch_episodes,
    zone_evidence,
)


def session(closes, lows=None, highs=None, opens=None, volumes=None):
    n = len(closes)
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-16 09:30")
                            + pd.Timedelta(minutes=5 * i) for i in range(n)])
    return pd.DataFrame({
        "open": opens if opens is not None else [101.0] * n,
        "high": highs if highs is not None else [101.5] * n,
        "low": lows if lows is not None else [99.0] * n,
        "close": closes, "volume": volumes if volumes is not None else [100.0] * n},
        index=idx)


def test_episodes_group_consecutive_touches():
    # Touch at bars 2-3, leave, touch again at bar 6.
    lows = [101.0, 101.0, 99.9, 99.9, 100.8, 100.8, 99.9, 100.8]
    s = session([101.0] * 8, lows=lows)
    eps = touch_episodes(s, 100.0, 0.15)
    assert [(e["start"], e["end"]) for e in eps] == [(2, 3), (6, 6)]
    assert all(e["from_above"] for e in eps)


def test_outcomes_held_broke_chop():
    s = session([101.0, 101.0, 100.0, 100.8, 100.0, 100.0, 100.0, 100.0],
                lows=[101.0, 101.0, 99.9, 99.9, 100.5, 100.5, 100.5, 100.5])
    ep = touch_episodes(s, 100.0, 0.15)[0]
    assert classify_episode(s, ep, 100.0, atr=1.0, tol=0.15) == "held"
    s2 = session([101.0, 101.0, 99.2, 100.0, 100.0],
                 lows=[101.0, 101.0, 99.0, 99.9, 99.9])
    ep2 = touch_episodes(s2, 100.0, 0.15)[0]
    assert classify_episode(s2, ep2, 100.0, atr=1.0, tol=0.15) == "broke"
    s3 = session([101.0, 101.0] + [100.0] * 8,
                 lows=[101.0, 101.0] + [99.9] * 8)
    ep3 = touch_episodes(s3, 100.0, 0.15)[0]
    assert classify_episode(s3, ep3, 100.0, atr=1.0, tol=0.15) == "chop"


def test_gamma_uses_only_fresh_rth_frames():
    def rec(ts, total, stale=False):
        return {"ts": ts, "ladder_stale": stale,
                "ladder": [{"strike": 660.0, "total": total}]}
    rows = [rec("2026-11-16T08:00:00-05:00", 7e10),          # premarket: excluded
            rec("2026-11-16T09:35:00-05:00", -1e9),
            rec("2026-11-16T10:00:00-05:00", -5e9),
            rec("2026-11-16T15:55:00-05:00", -2e10),
            rec("2026-11-16T16:05:00-05:00", -9e10),         # post-close: excluded
            rec("2026-11-16T12:00:00-05:00", 5e10, stale=True)]  # stale: excluded
    g = gamma_at_strike(rows, 660.0, "2026-11-16")
    assert g["frames"] == 3
    assert g["first_bn"] == -1.0 and g["last_bn"] == -20.0
    assert g["min_bn"] == -20.0 and g["max_bn"] == -1.0
    assert gamma_at_strike(rows, 661.0, "2026-11-16") is None


def test_zone_evidence_composes():
    s = session([101.0, 101.0, 100.0, 100.8] + [100.0] * 4,
                lows=[101.0, 101.0, 99.9, 99.9] + [100.5] * 4,
                volumes=[100, 100, 500, 500, 100, 100, 100, 100])
    levels = [{"price": 100.0, "source": "round_number", "kind": "pivot"},
              {"price": 105.0, "source": "prior_day", "kind": "resistance"}]
    ev = zone_evidence(s, 100.0, atr=1.0, preopen_levels=levels)
    assert ev["episodes"] == 1 and ev["outcomes"]["held"] == 1
    assert ev["touch_volume_vs_session"] == 2.5
    assert len(ev["preopen_confluence"]) == 1
    assert ev["gamma"] is None  # no archive supplied


def test_empty_session_is_safe():
    empty = session([])
    assert touch_episodes(empty, 100.0, 0.15) == []
    ev = zone_evidence(empty, 100.0, atr=1.0)
    assert ev["episodes"] == 0 and ev["first_touch"] is None
