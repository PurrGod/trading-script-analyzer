"""Tests for the premarket gapper scan.

The scan is deliberately read-only and never raises: a failed data fetch must
degrade to "scan unavailable" rather than breaking the daily brief.
"""

from src.runner.premarket import (
    PREMARKET_ETFS,
    PREMARKET_STOCKS,
    _classify,
    render,
    scan,
)

COLOUR = {
    "cyan": "", "reset": "", "dim": "", "bold": "",
    "green": "", "red": "", "yellow": "",
}


def _row(gap, rng):
    return {"gap_pct": gap, "range_pct": rng}


def test_classify_flat_below_threshold():
    label, _ = _classify(_row(0.10, 0.30), index_gap=0.20)
    assert label == "flat"


def test_classify_idiosyncratic_when_moving_against_market():
    # Market up 0.3%, stock up 2.5% — a single-name move, not beta.
    label, note = _classify(_row(2.5, 1.0), index_gap=0.3)
    assert label == "idiosyncratic"
    assert "single-name" in note


def test_classify_extended_when_range_exceeds_gap():
    # Whipsawed 3% to hold a 1% gap — the move is already spent.
    label, _ = _classify(_row(1.0, 3.0), index_gap=1.0)
    assert label == "extended"


def test_classify_coiling_when_range_tight_vs_gap():
    # Gapped 2% and held a 1% range — still loaded.
    label, _ = _classify(_row(2.0, 1.0), index_gap=1.9)
    assert label == "coiling"


def test_universe_covers_extended_hours_names():
    """The scan must cover the tickers whose options trade premarket."""
    for must in ("SPY", "QQQ", "TSLA", "NVDA", "AAPL", "IWM", "GLD", "XLF"):
        assert must in PREMARKET_ETFS or must in PREMARKET_STOCKS


def test_universe_keeps_both_google_listings():
    """GOOG and GOOGL are separate lines and can gap differently."""
    assert "GOOG" in PREMARKET_STOCKS
    assert "GOOGL" in PREMARKET_STOCKS


def test_watchlist_name_not_truncated_by_busy_session():
    """A watchlist gapper must survive a full top-of-list.

    Regression: ranking purely by absolute gap meant a packed session pushed
    a smaller but still real watchlist move (e.g. TSLA) off the end of the
    list, so it never appeared in the brief.
    """
    # Enough off-watchlist names with bigger gaps to fill max_names twice.
    filler = [f"ZZ{i}" for i in range(20)]
    symbols = filler + ["TSLA"]
    rows = {
        s: {"prev_close": 100.0, "last": 100.0 + (5 - i * 0.2),
            "high": 106.0, "low": 99.0, "gap_pct": 5 - i * 0.2,
            "range_pct": 1.0}
        for i, s in enumerate(filler)
    }
    rows["TSLA"] = {"prev_close": 100.0, "last": 101.0, "high": 101.2,
                    "low": 100.0, "gap_pct": 1.0, "range_pct": 1.2}

    import src.runner.premarket as pm_mod
    orig = pm_mod._gap_table
    pm_mod._gap_table = lambda syms: {s: rows[s] for s in syms if s in rows}
    try:
        data = pm_mod.scan(symbols=symbols, max_names=8)
    finally:
        pm_mod._gap_table = orig

    shown = [r["symbol"] for r in data["gappers"]]
    assert "TSLA" in shown, "watchlist gapper was truncated away"
    # The cap still applies to the filler so output stays bounded.
    assert len([s for s in shown if s.startswith("ZZ")]) <= 8


def test_scan_exposes_gap_up_and_gap_down_splits():
    """The section is asked 'what gapped up', so the split must exist."""
    import src.runner.premarket as pm_mod

    rows = {
        "UP1": {"prev_close": 100.0, "last": 103.0, "high": 103.2, "low": 100.0,
                "gap_pct": 3.0, "range_pct": 1.0},
        "DN1": {"prev_close": 100.0, "last": 97.0, "high": 100.0, "low": 96.8,
                "gap_pct": -3.0, "range_pct": 1.0},
    }
    orig = pm_mod._gap_table
    pm_mod._gap_table = lambda syms: {s: rows[s] for s in syms if s in rows}
    try:
        data = pm_mod.scan(symbols=["UP1", "DN1"])
    finally:
        pm_mod._gap_table = orig

    assert [r["symbol"] for r in data["gap_ups"]] == ["UP1"]
    assert [r["symbol"] for r in data["gap_downs"]] == ["DN1"]


def test_render_groups_gapped_up_before_gapped_down():
    scan_data = {
        "market": {"ES": 0.1, "NQ": 0.2},
        "gappers": [
            {"symbol": "TSLA", "gap_pct": 3.0, "rel_pct": 2.8,
             "range_pct": 1.0, "label": "idiosyncratic", "note": "up"},
            {"symbol": "PFE", "gap_pct": -2.0, "rel_pct": -2.2,
             "range_pct": 1.0, "label": "idiosyncratic", "note": "down"},
        ],
        "gap_ups": [{"symbol": "TSLA", "gap_pct": 3.0, "rel_pct": 2.8,
                     "range_pct": 1.0, "label": "idiosyncratic", "note": "up"}],
        "gap_downs": [{"symbol": "PFE", "gap_pct": -2.0, "rel_pct": -2.2,
                       "range_pct": 1.0, "label": "idiosyncratic", "note": "down"}],
        "note": "",
    }
    lines = render(scan_data, {}, COLOUR)
    text = "\n".join(lines)
    assert "GAPPED UP" in text and "GAPPED DOWN" in text
    assert text.index("GAPPED UP") < text.index("GAPPED DOWN")



def test_scan_never_raises_and_shapes_output():
    """Absent data the scan still returns the documented shape."""
    data = scan(symbols=[])
    assert set(data) >= {"as_of", "market", "gappers", "note"}
    assert isinstance(data["gappers"], list)


def test_render_handles_empty_scan():
    lines = render({}, {}, COLOUR)
    assert any("PREMARKET" in line for line in lines)
    assert any("unavailable" in line for line in lines)


def test_render_includes_stale_gex_warning():
    scan_data = {
        "market": {"ES": 0.7, "NQ": 1.1},
        "gappers": [{"symbol": "TSLA", "gap_pct": 2.08, "rel_pct": 1.91,
                     "range_pct": 2.46, "label": "idiosyncratic",
                     "note": "moving up vs market"}],
        "gap_ups": [{"symbol": "TSLA", "gap_pct": 2.08, "rel_pct": 1.91,
                     "range_pct": 2.46, "label": "idiosyncratic",
                     "note": "moving up vs market"}],
        "gap_downs": [],
        "note": "",
    }
    gex_ref = {"QQQ": {"spot": 712.2, "magnet": 715.0, "magnet_gamma": 3450.0,
                       "pit": 712.0, "pit_gamma": -30608.0, "as_of": "2026-10-26T15:59:00"}}
    lines = render(scan_data, gex_ref, COLOUR)
    text = "\n".join(lines)
    assert "TSLA" in text
    assert "STALE" in text
    assert "prior-session reference" in text
    assert "not directional" in text
    assert "max +GEX" in text  # exposure concentration, not a magnetic target


def test_gap_uses_prior_rth_close_et_bars_and_observed_time(monkeypatch):
    """Don't use UTC clock hours, after-hours close, or a future minute bar."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import pandas as pd
    import yfinance as yf

    import src.runner.premarket as pm_mod

    et = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 16, 9, 25, tzinfo=et)
    monkeypatch.setattr(pm_mod, "_now_et", lambda: now)
    stamps = pd.DatetimeIndex([
        "2026-11-13 15:59:00-05:00",  # final prior RTH close
        "2026-11-13 18:00:00-05:00",  # extended-hours print must not be prior close
        "2026-11-16 04:00:00-05:00",
        "2026-11-16 09:24:00-05:00",  # last completed bar at 09:25 capture
        "2026-11-16 09:25:00-05:00",  # in-progress/future bar must be excluded
    ]).tz_convert("UTC")
    frame = pd.DataFrame({
        "Open": [100, 110, 99, 101, 190],
        "High": [100, 111, 100, 103, 200],
        "Low": [99, 109, 98, 100, 180],
        "Close": [100, 110, 99, 102, 195],
        "Volume": [1000] * 5,
    }, index=stamps)
    monkeypatch.setattr(yf, "download", lambda **kwargs: frame)

    result = pm_mod._gap_table(["SPY"])["SPY"]
    assert result["prev_close"] == 100
    assert result["last"] == 102
    assert result["high"] == 103
    assert result["low"] == 98
    assert result["last_bar"] == "09:24"


def test_same_day_gex_is_stale_after_close_and_scan_is_not_called_live(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import src.runner.premarket as pm_mod

    now = datetime(2026, 11, 16, 23, 18, tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.setattr(pm_mod, "_now_et", lambda: now)
    scan_data = {"market": {"ES": 0.7, "NQ": 0.8}, "gappers": [], "note": ""}
    gex = {"QQQ": {"spot": 661.04, "magnet": 665.0, "magnet_gamma": 3558.0,
                    "pit": 660.0, "pit_gamma": -32749.0,
                    "as_of": "2026-11-16T15:59:00"}}

    text = "\n".join(render(scan_data, gex, COLOUR))
    assert "STALE — same-day reference, age 7h 19m" in text
    assert "not directional" in text
    assert "frozen pre-open scan" in text
