"""Tests for the pre-market brief state + gap/breadth classification.

Covers the advisory hand-off that `brief` writes and `watch` reads, plus the
pure classification helpers (no network).
"""

from datetime import date

from src.data.brief_state import (
    BriefState,
    load_brief_state,
    save_brief_state,
    signal_alignment,
)
from src.runner.brief import (
    breadth_read,
    classify_gap,
    flow_ranking,
    rotation_read,
    rotation_vehicles,
)


def _market(**over):
    base = {
        "prior": {"h": 777.0, "l": 770.0, "c": 774.0},
        "premarket": {"last": 778.5, "high": 779.0, "low": 775.0},
        "prior_vp": {"poc": 770.0, "vah": 772.0, "val": 768.0},
    }
    base.update(over)
    return base


class TestBriefState:
    def test_round_trip(self, tmp_path):
        s = BriefState(day=date.today().isoformat(), risk="risk-ON", bias="lean CALLS",
                       gap_pct=0.6, gap_kind="breakout_up", read="risk-ON → lean CALLS")
        save_brief_state(s, directory=str(tmp_path))
        loaded = load_brief_state(directory=str(tmp_path))
        assert loaded is not None
        assert loaded.risk == "risk-ON"
        assert loaded.gap_kind == "breakout_up"
        assert loaded.gap_pct == 0.6

    def test_missing_file_returns_none(self, tmp_path):
        assert load_brief_state(directory=str(tmp_path)) is None

    def test_stale_state_rejected_when_fresh_required(self, tmp_path):
        s = BriefState(day="2000-01-01", risk="risk-OFF")
        save_brief_state(s, directory=str(tmp_path))
        fresh = load_brief_state(day="2000-01-01", directory=str(tmp_path), require_fresh=True)
        stale_ok = load_brief_state(day="2000-01-01", directory=str(tmp_path), require_fresh=False)
        assert fresh is None
        assert stale_ok is not None

    def test_corrupt_file_returns_none(self, tmp_path):
        (tmp_path / f"{date.today().isoformat()}.json").write_text("{ not json")
        assert load_brief_state(directory=str(tmp_path)) is None


class TestSignalAlignment:
    def test_call_with_risk_on_agrees(self):
        s = BriefState(day="2026-10-05", risk="risk-ON", bias="lean CALLS")
        agrees, note = signal_alignment("CALL_BREAKOUT", s)
        assert agrees is True and "With the brief" in note

    def test_put_with_risk_on_disagrees(self):
        s = BriefState(day="2026-10-05", risk="risk-ON", bias="lean CALLS")
        agrees, note = signal_alignment("PUT_BREAKOUT", s)
        assert agrees is False and "Against the brief" in note

    def test_put_with_risk_off_agrees(self):
        s = BriefState(day="2026-10-05", risk="risk-OFF", bias="lean PUTS")
        agrees, _ = signal_alignment("PUT_BREAKOUT", s)
        assert agrees is True

    def test_mixed_gives_no_note(self):
        s = BriefState(day="2026-10-05", risk="mixed")
        agrees, note = signal_alignment("CALL_BREAKOUT", s)
        assert agrees is False and note == ""

    def test_new_context_only_bias_does_not_assign_option_side(self):
        s = BriefState(day="2026-10-05", risk="risk-OFF",
                       bias="risk-off backdrop; no option side implied")
        assert signal_alignment("PUT_BREAKOUT", s) == (False, "")


class TestClassifyGap:
    def test_gap_above_prior_high_is_breakout_up(self):
        kind, note = classify_gap(_market())
        assert kind == "breakout_up" and "prior high" in note

    def test_gap_below_prior_low_is_breakout_down(self):
        m = _market(premarket={"last": 768.0, "high": 769.0, "low": 767.0})
        kind, _ = classify_gap(m)
        assert kind == "breakout_down"

    def test_gap_into_value_area_is_wall(self):
        # Inside range but sitting on the prior VAH.
        m = _market(premarket={"last": 772.0, "high": 772.2, "low": 771.5})
        kind, note = classify_gap(m)
        assert kind == "into_wall" and "VAH" in note

    def test_gap_inside_range(self):
        # Inside the prior range, far from POC/VAH/VAL (all near 780).
        m = _market(
            prior={"h": 785.0, "l": 760.0, "c": 774.0},
            prior_vp={"poc": 780.0, "vah": 782.0, "val": 778.0},
            premarket={"last": 770.0, "high": 770.2, "low": 769.9},
        )
        kind, _ = classify_gap(m)
        assert kind == "inside"

    def test_missing_data_returns_blank(self):
        assert classify_gap({}) == ("", "")


class TestBreadthRead:
    def test_counts_risk_on_alignment(self):
        # tech up, financials up, bonds down, dollar down => all risk-on
        m = {"breadth": {
            "XLK": {"chg_pct": 1.0}, "XLF": {"chg_pct": 1.0},
            "BONDS": {"chg_pct": -1.0}, "DXY": {"chg_pct": -0.5},
            "XLE": {"chg_pct": 0.2}, "IWM": {"chg_pct": 0.3},
            "HYG": {"chg_pct": 0.1}, "OIL": {"chg_pct": 0.4},
        }}
        label, score = breadth_read(m)
        assert label == "8/8 risk-on"
        assert score > 0

    def test_risk_off_mix(self):
        m = {"breadth": {
            "XLK": {"chg_pct": -1.0}, "XLF": {"chg_pct": -1.0},
            "BONDS": {"chg_pct": 1.0}, "DXY": {"chg_pct": 0.5},
        }}
        label, score = breadth_read(m)
        assert label == "0/4 risk-on"
        assert score < 0

    def test_empty_returns_blank(self):
        assert breadth_read({}) == ("", 0)


# ---------------------------------------------------------------------------
# Sector rotation detection
# ---------------------------------------------------------------------------

def _breadth(**kwargs):
    """Build a market dict with the given breadth percentages."""
    return {
        "breadth": {k: {"chg_pct": v} for k, v in kwargs.items()},
        "VIX": {"chg_pct": 10.0},
    }


def test_rotation_detects_defensive():
    m = _breadth(XLK=-3.0, XLP=3.0, XLU=2.0, BONDS=1.8, HYG=0.1, IWM=0.0)
    r = rotation_read(m)
    assert r["state"] == "defensive"
    assert "defensive rotation" in r["note"]
    vehicles = rotation_vehicles(r["state"])
    assert any("XLP" in v for v in vehicles)
    assert any("WMT" in v for v in vehicles)


def test_rotation_detects_risk_on():
    m = _breadth(XLK=2.5, XLP=-1.0, XLU=-0.8, BONDS=-0.9, HYG=0.4, IWM=1.5)
    r = rotation_read(m)
    assert r["state"] == "risk_on"
    assert any("QQQ" in v or "XLK" in v for v in rotation_vehicles(r["state"]))


def test_rotation_partial_is_early_not_confirmed():
    m = _breadth(XLK=-0.7, XLP=0.8, XLU=0.0, BONDS=0.0)
    r = rotation_read(m)
    assert r["state"] == "early_defensive"


def test_rotation_absent_on_mixed_tape():
    m = _breadth(XLK=0.1, XLP=0.05, XLU=0.02, BONDS=0.0)
    assert rotation_read(m) == {}


def test_rotation_handles_missing_breadth():
    assert rotation_read({}) == {}
    assert rotation_read({"breadth": {}}) == {}
    assert rotation_vehicles("none") == []


def test_even_breadth_is_labeled_balanced_not_risk_on():
    m = {"breadth": {
        "XLK": {"chg_pct": 1.0}, "XLF": {"chg_pct": 1.0},
        "XLE": {"chg_pct": 1.0}, "IWM": {"chg_pct": -1.0},
    }}
    label, score = breadth_read(m)
    assert label == "3/4 risk-on"  # three favor risk-on; not the one-half edge case
    assert score > 0

    m["breadth"]["IWM"]["chg_pct"] = 1.0
    m["breadth"]["HYG"] = {"chg_pct": -1.0}
    label, score = breadth_read(m)
    assert label == "4/5 risk-on"
    assert score > 0


def test_half_of_breadth_is_called_balanced():
    m = {"breadth": {
        "XLK": {"chg_pct": 1.0}, "XLF": {"chg_pct": -1.0},
    }}
    assert breadth_read(m) == ("1/2 balanced", 0)


def test_rotation_ignores_none_values():
    m = {"breadth": {"XLK": {"chg_pct": None}, "XLP": {"chg_pct": None}}, "VIX": {}}
    assert rotation_read(m) == {}


# ---------------------------------------------------------------------------
# Energy rotation + flow ranking
# ---------------------------------------------------------------------------

def test_rotation_detects_energy():
    m = _breadth(XLK=-0.3, XLE=2.8, OIL=2.2, XLP=-0.1, XLU=-0.4, BONDS=0.0)
    r = rotation_read(m)
    assert r["state"] == "energy"
    assert "Energy/inflation" in r["note"]
    vehicles = rotation_vehicles("energy")
    assert any("XLE" in v for v in vehicles)
    assert any("XOM" in v for v in vehicles)


def test_rotation_detects_energy_from_oil_alone():
    # Oil spiking, XLE not yet moving much — still an energy signal.
    m = _breadth(XLK=0.1, XLE=0.3, OIL=2.5)
    r = rotation_read(m)
    assert r["state"] == "energy"


def test_energy_does_not_override_strong_tech():
    # Tech clearly leading: no energy rotation call.
    m = _breadth(XLK=1.5, XLE=0.8, OIL=1.2, XLP=-0.8, XLU=-0.6)
    r = rotation_read(m)
    assert r["state"] in ("risk_on", "early_risk_on")


def test_flow_ranking_orders_correctly():
    m = _breadth(XLK=-0.3, XLE=2.8, OIL=2.2, IWM=-0.8, XLF=-0.6)
    f = flow_ranking(m)
    assert f["in"][0][0] == "XLE"
    assert f["out"][0][0] == "IWM"


def test_flow_ranking_empty_without_breadth():
    assert flow_ranking({}) == {}


def test_strip_preamble_removes_leaked_reasoning():
    """Models sometimes echo their own instructions instead of answering.

    Seen in the wild: a summary containing "Let us ensure strict compliance
    with 'no markdown'". That line must not reach the reader.
    """
    from src.ai.briefing import _strip_preamble

    leaked = ("REGIME: ...\".  Let us ensure strict compliance with no markdown.\n"
              "RISK: FOMC tomorrow.\n"
              "BIAS: lean long.")
    out = _strip_preamble(leaked)
    assert "strict compliance" not in out.lower()
    assert "FOMC" in out


def test_strip_preamble_keeps_a_clean_summary():
    from src.ai.briefing import _strip_preamble

    clean = ("REGIME: Futures are risk-on (ES +0.69%). ROTATION: Tech bid. "
             "RISK: None. BIAS: lean long.")
    assert _strip_preamble(clean) == clean


def test_strip_preamble_drops_planning_before_the_answer():
    from src.ai.briefing import _strip_preamble

    text = "Okay, let me draft this.\n\nREGIME: risk-on. BIAS: lean long."
    out = _strip_preamble(text)
    assert out.startswith("REGIME:")
    assert "let me draft" not in out


def test_market_risk_follows_qqq_gap_not_futures():
    from src.runner.brief import market_risk

    # Futures say up, Nasdaq gap says down: the Nasdaq gap decides.
    m = {"NQ": {"chg_pct": 0.9}, "index_gap": {"QQQ": {"gap_pct": -0.6}}}
    risk, basis = market_risk(m)
    assert risk == "risk-OFF"
    assert "QQQ" in basis


def test_market_risk_mixed_inside_threshold_and_fallback():
    from src.runner.brief import market_risk

    assert market_risk({"index_gap": {"QQQ": {"gap_pct": 0.10}}})[0] == "mixed"
    assert market_risk({"NQ": {"chg_pct": 0.5}})[0] == "risk-ON"
    assert market_risk({})[0] == "mixed"


def test_market_risk_is_mixed_when_both_futures_conflict_with_qqq_gap():
    from src.runner.brief import market_risk

    risk, basis = market_risk({
        "index_gap": {"QQQ": {"gap_pct": -0.60}},
        "ES": {"chg_pct": 0.47}, "NQ": {"chg_pct": 0.28},
    })
    assert risk == "mixed"
    assert "conflict" in basis


def test_after_open_report_does_not_compare_frozen_gap_with_later_futures():
    from src.runner.brief import market_risk

    risk, basis = market_risk({
        "brief_phase": "after-close",
        "index_gap": {"QQQ": {"gap_pct": -1.31}},
        "ES": {"chg_pct": 0.71}, "NQ": {"chg_pct": 0.81},
    })
    assert risk == "mixed"
    assert "not a synchronized current-market risk read" in basis


def test_daily_read_labels_backdrop_without_prescribing_option_side():
    from src.runner.brief import day_read

    market = {"index_gap": {"QQQ": {"gap_pct": -0.6}},
              "ES": {"chg_pct": -0.3}, "NQ": {"chg_pct": -0.5}}
    text = day_read(market, [])
    assert "risk-OFF" in text
    assert "no option side implied" in text
    assert "lean PUTS" not in text


def test_released_event_without_result_is_not_presented_as_upcoming():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.runner.brief import _calendar_line, _event_status

    now = datetime(2026, 11, 13, 9, 25, tzinfo=ZoneInfo("America/New_York"))
    event = {"name": "Producer Price Index", "date": "2026-11-13",
             "time": "08:30 ET", "impact": "high", "forecast": "0.4%", "actual": ""}
    assert _event_status(event, now) == "RELEASED"
    text = _calendar_line(event, now)
    assert "ACTUAL NOT PROVIDED" in text
    assert "forecast 0.4%" in text


def test_upcoming_calendar_event_keeps_forecast_and_previous_value():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.runner.brief import _calendar_line, _event_status

    now = datetime(2026, 11, 16, 23, 18, tzinfo=ZoneInfo("America/New_York"))
    event = {"name": "Core Retail Sales m/m", "date": "2026-11-17",
             "time": "08:30 ET", "impact": "high", "forecast": "0.4%",
             "previous": "0.9%", "actual": ""}
    assert _event_status(event, now) == "UPCOMING"
    text = _calendar_line(event, now)
    assert "2026-11-17" in text
    assert "forecast 0.4%" in text
    assert "previous 0.9%" in text


def test_calendar_uses_official_bls_ppi_value_when_calendar_actual_is_blank():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.runner.brief import _calendar_line

    now = datetime(2026, 11, 13, 9, 25, tzinfo=ZoneInfo("America/New_York"))
    event = {"name": "Producer Price Index", "date": "2026-11-13",
             "time": "08:30 ET", "impact": "high", "forecast": "0.4%", "actual": ""}
    headlines = [{
        "source": "BLS PPI (official)", "source_quality": "PRIMARY",
        "summary": "FINAL DEMAND: SA +0.3%(p) in Oct 2026; NSA +6.5%(p) since Oct 2025",
    }]
    text = _calendar_line(event, now, headlines)
    assert "actual +0.3% preliminary seasonally adjusted (Oct 2026) " \
           "(official BLS RSS)" in text
    assert "vs forecast 0.4%" in text

    headlines.append({
        "source": "Bloomberg.com", "source_quality": "ESTABLISHED",
        "topic": "RATES / CENTRAL BANK", "importance": "HIGH",
        "claim_type": "Bank forecast/commentary — not a Fed decision",
        "title": "Bank of America expects further Fed rate hikes",
        "published": "2026-11-13T12:00:00+00:00",
        "summary": "A bank forecast, not an announced FOMC decision.",
    })
    from src.runner.brief import _catalyst_read
    lines = _catalyst_read([event], headlines, {"successful_sources": ["BLS"],
                                               "failed_sources": {}}, now)
    read = "\n".join(lines)
    assert "actual +0.3%" in read
    assert "Bank forecast/commentary" in read
    assert "Bloomberg.com" in read


def test_in_range_gap_does_not_recommend_fading():
    market = _market(
        prior={"h": 785.0, "l": 760.0, "c": 774.0},
        prior_vp={"poc": 780.0, "vah": 782.0, "val": 778.0},
        premarket={"last": 770.0, "high": 770.2, "low": 769.9},
    )
    _, note = classify_gap(market)
    assert "direction unresolved" in note
    assert "fade" not in note


def test_session_phase_distinguishes_after_close_from_after_open():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.runner.brief import _session_phase

    et = ZoneInfo("America/New_York")
    assert _session_phase(datetime(2026, 11, 16, 10, 0, tzinfo=et)) == "regular-hours"
    assert _session_phase(datetime(2026, 11, 16, 23, 18, tzinfo=et)) == "after-close"


def test_prior_profile_refuses_stale_file_day(monkeypatch):
    import types

    import pandas as pd

    import src.runner.brief as brief_mod

    prior_day = pd.Timestamp("2026-11-11").date()
    monkeypatch.setattr(brief_mod, "_prior_completed_day", lambda s, yf: prior_day)

    # The only available bars are from an older session; they must not be used.
    idx = pd.date_range("2026-10-02 09:30", periods=5, freq="min", tz="America/New_York")
    old = pd.DataFrame({"Open": 770.0, "High": 770.5, "Low": 769.5, "Close": 770.0,
                        "Volume": 1000}, index=idx)
    fake_yf = types.SimpleNamespace(Ticker=lambda s: types.SimpleNamespace(
        history=lambda **kw: old.rename(columns=str.lower)))
    assert brief_mod._prior_session_profile("SPY", fake_yf) is None


def test_databento_date_bounds_and_profile_cache(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    import src.runner.brief as brief_mod
    from src.data import databento

    csv = tmp_path / "equs-mini-20260101-20260103.ohlcv-1m.csv"
    csv.write_text(
        "ts_event,rtype,publisher_id,instrument_id,open,high,low,close,volume,symbol\n"
        "2026-01-02T14:30:00.000000000Z,33,95,1,100,101,99,100.5,1000,SPY\n"
        "2026-01-02T20:59:00.000000000Z,33,95,1,100,101,99,100.5,1000,SPY\n"
    )
    assert databento.date_bounds(str(csv)) == (
        pd.Timestamp("2026-01-02").date(), pd.Timestamp("2026-01-02").date())
    assert databento.date_bounds(str(tmp_path)) == (
        pd.Timestamp("2026-01-02").date(), pd.Timestamp("2026-01-02").date())
    # Skip the repository's deep-history CSV for this isolated fixture.
    monkeypatch.setattr(databento, "available", lambda *a, **k: False)

    prior_day = pd.Timestamp("2026-01-02").date()
    monkeypatch.setattr(brief_mod, "_prior_completed_day", lambda s, yf: prior_day)
    calls = {"n": 0}
    idx = pd.date_range("2026-01-02 09:30", periods=20, freq="min", tz="America/New_York")
    bars = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0,
                         "Close": 100.5, "Volume": 1000}, index=idx)

    def history(**kw):
        calls["n"] += 1
        return bars.rename(columns=str.lower)

    fake_yf = SimpleNamespace(Ticker=lambda s: SimpleNamespace(history=history))
    monkeypatch.setattr(brief_mod, "_yf_ticker", lambda s: fake_yf.Ticker(s))
    brief_mod._PRIOR_PROFILE_CACHE.pop(("SPY", prior_day.isoformat()), None)
    first = brief_mod._prior_session_profile("SPY", fake_yf)
    second = brief_mod._prior_session_profile("SPY", fake_yf)
    assert first and first == second
    assert calls["n"] == 1  # cached for the session, not refetched each minute
