"""Outcome collector and repository — persistence and idempotency.

The collector runs on every watch poll, so the two things that must hold are:
- re-derivation upserts rather than duplicates;
- an unresolved label becomes resolved once the forward bars exist, and the
  sidecar records the final value.
"""
import json

import pandas as pd

from src.data.outcome_collector import build_outcome, collect_outcome
from src.db.repository import SignalOutcomeRepository


def forward_frame(n=40, start=100.0):
    closes = [start + i * 0.5 for i in range(n)]
    return pd.DataFrame({
        "high": [c + 0.2 for c in closes],
        "low": [c - 0.2 for c in closes],
        "close": closes,
    })


def test_build_outcome_shapes_row():
    frame = forward_frame()
    row = build_outcome(
        symbol="qqq", signal_type="CALL_BREAKOUT",
        bar_ts=pd.Timestamp("2026-10-29 10:00:00"),
        entry_price=100.0, bars=frame, entry_index=0, atr=0.5,
    )
    assert row.symbol == "QQQ"
    assert row.signal_type == "CALL_BREAKOUT"
    assert row.resolved is True
    assert row.horizon_bars == 30
    assert row.return_bps is not None
    assert row.bar_ts == pd.Timestamp("2026-10-29 10:00:00").to_pydatetime()


async def test_upsert_is_idempotent(test_session):
    repo = SignalOutcomeRepository()
    frame = forward_frame()
    row = build_outcome(
        symbol="QQQ", signal_type="CALL_BREAKOUT",
        bar_ts=pd.Timestamp("2026-10-29 10:00:00"),
        entry_price=100.0, bars=frame, entry_index=0, atr=0.5,
    )
    await repo.upsert(test_session, row)
    await repo.upsert(test_session, row)
    stored = await repo.list_resolved(test_session)
    assert len(stored) == 1


async def test_unresolved_row_becomes_resolved(test_session):
    repo = SignalOutcomeRepository()
    # Entry at the last bar -> nothing forward yet.
    one_bar = forward_frame(n=1)
    unresolved = build_outcome(
        symbol="QQQ", signal_type="PUT_BREAKOUT",
        bar_ts=pd.Timestamp("2026-10-29 10:01:00"),
        entry_price=100.0, bars=one_bar, entry_index=0, atr=0.5,
    )
    assert unresolved.resolved is False
    await repo.upsert(test_session, unresolved)

    resolved = build_outcome(
        symbol="QQQ", signal_type="PUT_BREAKOUT",
        bar_ts=pd.Timestamp("2026-10-29 10:01:00"),
        entry_price=100.0, bars=forward_frame(), entry_index=0, atr=0.5,
    )
    await repo.upsert(test_session, resolved)

    stored = await repo.list_resolved(test_session)
    assert len(stored) == 1
    assert stored[0].resolved is True
    assert stored[0].return_bps is not None


async def test_collect_writes_db_and_sidecar(test_session, tmp_path):
    sidecar = tmp_path / "outcomes.jsonl"
    row = await collect_outcome(
        test_session, symbol="QQQ", signal_type="CALL_FADE",
        bar_ts=pd.Timestamp("2026-10-29 10:02:00"),
        entry_price=100.0, bars=forward_frame(), entry_index=0, atr=0.5,
        sidecar=str(sidecar),
    )
    assert row.resolved
    stored = await SignalOutcomeRepository().list_resolved(test_session)
    assert len(stored) == 1
    line = json.loads(sidecar.read_text().strip())
    assert line["symbol"] == "QQQ"
    assert line["resolved"] is True


async def test_collect_never_raises_without_session(tmp_path):
    """A labelling failure must never stop a signal from firing."""
    sidecar = tmp_path / "outcomes.jsonl"
    row = await collect_outcome(
        None, symbol="QQQ", signal_type="CALL_FADE",
        bar_ts=pd.Timestamp("2026-10-29 10:02:00"),
        entry_price=100.0, bars=forward_frame(), entry_index=0, atr=0.5,
        sidecar=str(sidecar),
    )
    assert row is not None
    assert sidecar.exists()
