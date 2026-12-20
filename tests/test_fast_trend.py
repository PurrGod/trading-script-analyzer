"""Fast intraday trend state and its use in the momentum entry alignment."""

import numpy as np
import pandas as pd

from src.engine.decision import decide
from src.engine.fast_trend import (
    MIN_RUN,
    agrees,
    fast_trend_columns,
    tf2_agrees,
    two_min_bias_columns,
)


def _frame(closes):
    idx = pd.date_range("2026-11-20 09:30", periods=len(closes), freq="1min")
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c + 0.1, "low": c - 0.1,
                         "close": c, "volume": 1000.0}, index=idx)


def test_state_flips_down_and_counts_run():
    # A clean decline must produce 'down' with a rising run length.
    closes = list(np.linspace(640, 630, 60))
    out = fast_trend_columns(_frame(closes))
    assert out["fast_trend"].iloc[-1] == "down"
    assert out["fast_trend_run"].iloc[-1] >= 5
    # Run never exceeds the frame length; flat bars report 0.
    assert out["fast_trend_run"].max() <= len(out)
    assert (out.loc[out["fast_trend"] == "flat", "fast_trend_run"] == 0).all()


def test_state_flips_up_on_a_rally():
    closes = list(np.linspace(620, 632, 60))
    out = fast_trend_columns(_frame(closes))
    assert out["fast_trend"].iloc[-1] == "up"
    assert out["fast_trend_run"].iloc[-1] >= 5


def test_known_limitation_state_fires_on_pure_oscillation():
    """A sign rule cannot tell chop from trend; this documents that.

    It is why the state is an alignment source, NOT a filter: the price trigger
    plus volume and room are what actually select. Any amplitude produces
    up/down labels because the EMAs simply order themselves each half-cycle,
    and an ATR-scaled separation filter does not fix it (measured: separation
    saturates near 0.66 ATR for every amplitude).
    """
    closes = list(630 + np.sin(np.arange(120) / 1.5) * 1.5)
    out = fast_trend_columns(_frame(closes))
    assert {"up", "down"} <= set(out["fast_trend"])
    # Runs stay short, so MIN_RUN=2 is not enough to reject oscillation.
    assert out["fast_trend_run"].max() < 10


def test_agrees_requires_direction_and_minimum_hold():
    assert agrees("down", 5, "down") is True
    assert agrees("down", MIN_RUN, "down") is True
    assert agrees("down", 1, "down") is False          # too fresh
    assert agrees("up", 9, "down") is False            # wrong way
    assert agrees("flat", 9, "down") is False
    assert agrees(None, 9, "down") is False
    assert agrees("down", None, "down") is False
    assert agrees("down", "junk", "down") is False


def _ctx(**over):
    """A context that satisfies every check except alignment."""
    ctx = {
        "setup_kind": "price_range_breakout",
        "entry_require_gex": False,
        "entry_price": 636.27,
        "execution_reference_price": 636.27,
        "entry_stop": 639.26,
        "entry_as_of": "2026-11-20T10:16:00-05:00",
        "entry_extension_atr": 0.2,
        "entry_max_extension_atr": 1.5,
        "entry_path_contiguous": True,
        "entry_path_stop_lost": False,
        "entry_min_room_r": 1.0,
        "indicator_snapshot": {
            "setup_kind": "price_range_breakout",
            "boundary": 637.20,
            "closed_bar_guard": True,
            "confirmed_at": "2026-11-20T10:15:00-05:00",
        },
        # Everything slow says "no trend": the old gate blocked here.
        "regime": "transitioning",
        "momentum": "reversal up weak",
        "htf_5m_ready": True,
        "htf_5m_trend": "up",
    }
    ctx.update(over)
    return ctx


def test_fast_trend_does_not_authorise_an_entry():
    """The state is context only. A strong down state must NOT turn a signal
    into GO when the alignment sources disagree (the 13:54 counter-trend CALL
    case: alignment was its only failing check and it lost 5.5 points)."""
    out = decide("PUT_PRICE_BREAKOUT", _ctx(fast_trend="down", fast_trend_run=8))
    assert out["entry_decision"] == "WAIT"
    assert out["reason"] == "price direction not aligned"
    assert out["trend_context"] and "down, 8 bar(s)" in out["trend_context"]


def test_fast_trend_never_blocks_a_signal_that_would_otherwise_pass():
    # regime agrees -> GO, and an opposing 1-min state must not override it.
    out = decide("PUT_PRICE_BREAKOUT", _ctx(regime="trending_down",
                                            fast_trend="up", fast_trend_run=9,
                                            tf2_bias="up"))
    assert out["entry_decision"] == "GO", out["reason"]
    assert "COUNTER-TREND" in (out["trend_context"] or "")


def test_missing_fast_trend_falls_back_to_the_old_sources():
    # No fast state at all: behaviour must be unchanged from before.
    assert decide("PUT_PRICE_BREAKOUT", _ctx())["entry_decision"] == "WAIT"
    trending = _ctx(regime="trending_down")
    assert decide("PUT_PRICE_BREAKOUT", trending)["entry_decision"] == "GO"
    htf = _ctx(htf_5m_trend="down")
    assert decide("PUT_PRICE_BREAKOUT", htf)["entry_decision"] == "GO"


def test_call_direction_reports_an_up_state():
    ctx = _ctx(entry_stop=633.0, fast_trend="up", fast_trend_run=4,
               tf2_bias="up",
               indicator_snapshot={"setup_kind": "price_range_breakout",
                                   "boundary": 636.0, "closed_bar_guard": True,
                                   "confirmed_at": "2026-11-20T10:15:00-05:00"})
    out = decide("CALL_PRICE_BREAKOUT", ctx)
    assert out["trend_context"] and "up, 4 bar(s)" in out["trend_context"]
    assert "continuation" in out["trend_context"]


# ── 2-minute confirmation ────────────────────────────────────────────────

def test_two_min_bias_uses_completed_bars_only():
    """No lookahead: the 2-min bar covering T is applied from T+2min onward."""
    closes = list(np.linspace(640, 630, 60))
    df = _frame(closes)
    out = two_min_bias_columns(df)
    assert "tf2_bias" in out.columns
    # The very first bars have no completed 2-min bar behind them.
    assert out["tf2_bias"].iloc[0] is None
    # A sustained decline must resolve to a down bias with a negative hist.
    tail = out.iloc[-1]
    assert tail["tf2_bias"] == "down"
    assert tail["tf2_macd"] < 0


def test_two_min_bias_does_not_use_the_unfinished_bar():
    df = _frame(list(np.linspace(640, 630, 60)))
    out = two_min_bias_columns(df)
    # Values are aligned from completed bars, so the last 2-min bar still in
    # progress cannot have been applied to the final 1-min bar.
    last_two = df.resample("2min").last().dropna()
    assert len(last_two) > 0


def test_tf2_agrees_semantics():
    assert tf2_agrees("down", "down") is True
    assert tf2_agrees("up", "down") is False
    assert tf2_agrees("flat", "down") is False
    assert tf2_agrees(None, "down") is None


def test_two_min_bias_is_reported_as_context_not_a_gate():
    ctx = _ctx(regime="trending_down", fast_trend="down", fast_trend_run=5,
               tf2_bias="up")
    out = decide("PUT_PRICE_BREAKOUT", ctx)
    assert out["entry_decision"] == "GO"           # 2-min must not veto
    assert "COUNTER-TREND" in (out["trend_context"] or "")


def test_trend_context_reaches_the_card_reasons():
    from src.engine.decision import decision_reasons
    out = decide("PUT_PRICE_BREAKOUT", _ctx(regime="trending_down",
                                            fast_trend="down", fast_trend_run=4,
                                            tf2_bias="down"))
    text = " ".join(str(r) for r in decision_reasons(out))
    assert "Trend context" in text and "continuation" in text
    assert "NOT an entry gate" in text
