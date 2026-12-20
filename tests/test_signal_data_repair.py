import json

import pandas as pd

from scripts.repair_signal_data import (
    archive_frames, identity, prior_frame, read_audit, recover_context, repaired_outcome, utc,
)


def record(generated="2026-11-02T14:31:00Z", **kwargs):
    return dict(symbol="QQQ", type="CALL_BREAKOUT", bar_ts="2026-11-02 09:30:00",
                generated_at=generated, price=100., verdict="TAKE", score=70,
                adjustment=5, vendor={"ndf": 123., "_stale": False}, **kwargs)


def test_timezone_conversion_handles_dst():
    assert identity("QQQ", "CALL_BREAKOUT", "2026-10-30 09:30", "America/New_York")[2].startswith("2026-10-30 13:30")
    assert identity("QQQ", "CALL_BREAKOUT", "2026-11-02 09:30", "America/New_York")[2].startswith("2026-11-02 14:30")


def test_report_identity_matches_audit_et_with_canonical_outcome_utc():
    from scripts.outcomes_report import key

    a = {"symbol": "QQQ", "type": "CALL_BREAKOUT", "bar_ts": "2026-11-02 09:30:00"}
    b = {"symbol": "QQQ", "signal_type": "CALL_BREAKOUT", "bar_ts": "2026-11-02 14:30:00.000000"}
    assert key(a) == key(b)
    assert key(b) == key({**b, "bar_ts": "2026-11-02 14:30:00"})


def test_choose_original_timely_not_later_restart(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        record(), record("2026-11-02T23:00:00Z"), record("2026-11-02T14:31:30Z")]))
    chosen = next(iter(read_audit(path).values()))
    assert chosen[1] == 1
    assert chosen[2] == 60


def test_no_future_or_distant_archive_matching(tmp_path):
    path = tmp_path / "archive.jsonl"
    path.write_text('\n'.join(json.dumps({"ts": t}) for t in [
        "2026-11-02T14:30:55Z", "2026-11-02T14:31:05Z"]))
    frames = archive_frames(path)
    assert prior_frame(frames, utc("2026-11-02T14:31:00Z"))["ts"].endswith("30:55Z")
    assert prior_frame(frames, utc("2026-11-02T14:30:54Z")) is None
    assert prior_frame(frames, utc("2026-11-02T15:00:00Z")) is None


def test_original_nulls_and_scores_preserved_reconstruction_marked():
    audit = record(gex_context={"flip": None})
    chosen = (utc(audit["generated_at"]), 1, 60, audit)
    frame = {"ts": "2026-11-02T14:30:55Z", "ndf": -999., "flip": 105.,
             "ladder": [{"strike": 100., "total": 1000.}]}
    ctx = recover_context(chosen, frame)
    assert ctx["gex"]["ndf"] == 123.
    assert ctx["gex"]["gex_flip"] is None
    assert ctx["score"] == 70
    assert ctx["gex"]["_ladder_stale"] is True
    assert "ladder" in ctx["repair"]["gex_reconstructed_fields"]
    assert ctx["repair"]["archive_source_freshness"] == "unknown"


def test_zero_adjustment_is_not_proof_of_ineligibility():
    audit = record()
    audit["adjustment"] = 0
    ctx = recover_context((utc(audit["generated_at"]), 1, 60, audit))
    assert ctx["gex_score_eligible"] is None


def test_late_decision_excluded():
    audit = record("2026-11-02T23:00:00Z")
    ctx = recover_context((utc(audit["generated_at"]), 1, 30600, audit))
    assert not ctx["repair"]["decision_usable"]
    assert repaired_outcome(identity("QQQ", audit["type"], audit["bar_ts"], "America/New_York"), ctx, None) is None


def test_outcome_contiguous_30_minutes_and_price_mismatch():
    audit = record()
    selected = (utc(audit["generated_at"]), 1, 60, audit)
    key = identity("QQQ", audit["type"], audit["bar_ts"], "America/New_York")
    bars = pd.DataFrame({"high": 101., "low": 99., "close": 100.},
                        index=pd.date_range("2026-11-02 09:30", periods=32, freq="min"))
    ctx = recover_context(selected)
    assert repaired_outcome(key, ctx, bars).resolved
    assert ctx["repair"]["atr_source"] == "unavailable"
    ctx = recover_context(selected)
    assert not repaired_outcome(key, ctx, bars.drop(bars.index[3])).resolved
    audit["price"] = 200.
    ctx = recover_context(selected)
    assert repaired_outcome(key, ctx, bars) is None
    assert ctx["repair"]["outcome_status"] == "entry_price_mismatch"


def test_apply_backs_up_and_quarantines_without_touching_sources(tmp_path):
    import hashlib
    import sqlite3
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from src.db.models import Base
    from scripts.repair_signal_data import run

    data = tmp_path / "data"
    data.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    audit = record()
    audit_path = data / "gex_signal_audit.jsonl"
    audit_text = json.dumps(audit) + "\n"
    audit_path.write_text(audit_text)
    sidecar = data / "signal_outcomes.jsonl"
    sidecar.write_text('{"original": true}\n')
    bars = pd.DataFrame({"high": 101., "low": 99., "close": 100.},
                        index=pd.date_range("2026-11-02 09:30", periods=390, freq="min"))
    name = hashlib.md5(b"QQQ_1m_2026-11-02_2026-11-02").hexdigest() + ".parquet"
    bars.to_parquet(cache / name)
    db = data / "trades.db"
    engine = create_engine(f"sqlite:///{db}")
    Base.metadata.create_all(engine)
    engine.dispose()
    key = identity("QQQ", audit["type"], audit["bar_ts"], "America/New_York")
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO signal_features(symbol,signal_type,bar_ts,score,features) VALUES (?,?,?,?,?)",
                  (*key, 5, '{"score":5,"gex":{"ndf":-999}}'))
        c.execute("INSERT INTO signal_outcomes(symbol,signal_type,bar_ts,entry_price,horizon_bars,resolved,bars_available) VALUES (?,?,?,?,?,?,?)",
                  ("QQQ", "PUT_FADE", "2026-11-02 01:00:00.000000", 100., 30, True, 1))
    args = SimpleNamespace(data=data, db=db, cache=cache, output=tmp_path / "bundle",
                           fetch_missing=False, apply=True)
    result = run(args)
    assert result["applied"]
    with sqlite3.connect(db) as c:
        restored = c.execute("SELECT score,features FROM signal_features WHERE signal_type='CALL_BREAKOUT'").fetchone()
        assert restored[0] == 70
        assert json.loads(restored[1])["gex"]["ndf"] == 123.
        assert c.execute("SELECT resolved FROM signal_outcomes WHERE signal_type='PUT_FADE'").fetchone()[0] == 0
        assert c.execute("SELECT resolved FROM signal_outcomes WHERE signal_type='CALL_BREAKOUT'").fetchone()[0] == 1
    with sqlite3.connect(args.output / "trades.before.sqlite") as c:
        assert c.execute("SELECT score FROM signal_features").fetchone()[0] == 5
    assert audit_path.read_text() == audit_text
    assert (args.output / "signal_outcomes.before.jsonl").read_text() == '{"original": true}\n'
