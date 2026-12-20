"""Break -> Retest -> Reject/Hold state machine, NDF tags, and the scanner surface.

Scenarios are scripted 5m candles (open, high, low, close), expanded to 1m bars
that re-aggregate to the same candles. They are synthetic, not market data.
"""

import asyncio

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.scanner.app import create_app
from src.scanner.bars import ET, closed_5m
from src.scanner.engine import Scanner, format_event
from src.scanner.fsm import LevelTracker
from src.scanner.mocks import MockLevelsProvider, MockNdfProvider, MockPriceProvider
from src.scanner.models import CALL, PUT, Level, ScannerConfig
from src.scanner.ndf import conviction, ndf_slope

START = pd.Timestamp("2026-12-14 09:30", tz=ET)
PUT_LEVELS = [
    Level("GEX MAX GAMMA", 7100.0, "GEX_MAX_GAMMA"),
    Level("GEX PUT WALL", 7050.0, "GEX_PUT_WALL"),
]


def candles_to_1m(candles):
    idx, rows = [], []
    for k, (o, h, lo, c) in enumerate(candles):
        base = START + pd.Timedelta(minutes=5 * k)
        mid = (h + lo) / 2
        for j, bar in enumerate(
            [
                (o, h, lo, mid),
                (mid, mid, mid, mid),
                (mid, mid, mid, mid),
                (mid, mid, mid, mid),
                (c, c, c, c),
            ]
        ):
            idx.append(base + pd.Timedelta(minutes=j))
            rows.append((*bar, 1.0))
    return pd.DataFrame(
        rows, index=pd.DatetimeIndex(idx), columns=["open", "high", "low", "close", "volume"]
    )


def ramp(start, end, n):
    out, prev = [], start
    for k in range(n):
        c = start + (end - start) * (k + 1) / n
        out.append((prev, max(prev, c) + 0.2, min(prev, c) - 0.2, c))
        prev = c
    return out


def ndf_line(index, per_min):
    secs = np.asarray((index - index[0]).total_seconds()) / 60.0
    return pd.Series(1e9 + per_min * secs, index=index.tz_convert("UTC"))


def drive(candles, levels, *, ndf_per_min=None, cfg=None, sym="SPX"):
    """Tick the scanner once per completed 5m candle, as the live loop would."""
    full = candles_to_1m(candles)
    ndf = pd.Series(dtype=float) if ndf_per_min is None else ndf_line(full.index, ndf_per_min)
    clock = {}
    price = MockPriceProvider({sym: full})
    sc = Scanner(
        price=price,
        levels=MockLevelsProvider({sym: levels}),
        ndf=MockNdfProvider({sym: ndf}),
        symbols=[sym],
        cfg=cfg,
        always_on=True,
        now_fn=lambda: clock["now"],
    )
    events = []
    for k in range(1, len(candles) + 1):
        sub = full.iloc[: 5 * k]
        price.bars[sym] = sub
        clock["now"] = (sub.index[-1] + pd.Timedelta(minutes=1)).to_pydatetime()
        events += asyncio.run(sc.tick())
    return sc, events


def core(events, price):
    """Kinds for one level, ignoring the approach heads-up."""
    return [e.kind for e in events if e.kind != "APPROACHING_LEVEL" and e.level.price == price]


def put_scenario():
    return ramp(7112.0, 7104.2, 30) + [
        (7104.0, 7104.5, 7095.0, 7096.0),  # closes through 7100 -> BREAK
        (7096.0, 7099.5, 7095.5, 7097.5),  # bullish touch of the underside -> RETEST
        (7091.5, 7092.0, 7058.0, 7060.0),  # bearish flush below level and EMAs -> REJECT
    ]


# --- state machine -----------------------------------------------------------


def test_put_break_retest_reject_with_target_invalidation_and_ndf_confirmation():
    _, events = drive(put_scenario(), PUT_LEVELS, ndf_per_min=-5e7)
    assert core(events, 7100.0) == ["BREAK", "RETEST", "BREAK_RETEST_REJECT"]
    s = next(e for e in events if e.kind == "BREAK_RETEST_REJECT").setup
    assert s.direction == PUT and s.setup_state == "BREAK_RETEST_REJECT"
    assert s.next_target_level == 7050.0
    assert s.invalidation_level == pytest.approx(7107.1)
    assert s.ema_aligned is True
    assert s.ndf_5m < 0 and s.ndf_5m_aligned is True and s.ndf_15m_aligned is True
    assert s.conviction_tag == "CONFIRMED" and s.trade_style_hint == "runner"


def test_two_retests_before_rejection_still_fire_and_count_retests():
    # The MU pattern: 770 is retested twice before the flush.
    candles = ramp(772.0, 771.8, 30) + [
        (771.6, 771.8, 769.5, 769.8),  # close below 770 -> BREAK
        (769.5, 769.9, 769.3, 769.7),  # first retest, bullish -> RETEST
        (769.6, 769.85, 769.4, 769.75),  # second retest, bullish, no rejection yet
        (769.8, 769.9, 768.2, 768.4),  # bearish rejection on the third touch -> REJECT
    ]
    _, events = drive(candles, [Level("USER LEVEL", 770.0, "USER")], ndf_per_min=-5e7)
    assert core(events, 770.0) == ["BREAK", "RETEST", "BREAK_RETEST_REJECT"]
    s = next(e for e in events if e.kind == "BREAK_RETEST_REJECT").setup
    assert s.retests >= 2


def test_call_break_retest_hold_mirror():
    levels = [
        Level("GEX CALL WALL", 770.0, "GEX_CALL_WALL"),
        Level("GEX MAX GAMMA", 775.0, "GEX_MAX_GAMMA"),
    ]
    candles = ramp(768.0, 769.7, 30) + [
        (770.2, 771.5, 770.1, 771.3),  # close above 770 -> BREAK
        (771.0, 771.1, 770.5, 770.6),  # touches the top of the level, bearish -> RETEST
        (770.7, 772.5, 770.6, 772.2),  # bullish hold above level and EMAs -> HOLD
    ]
    _, events = drive(candles, levels, ndf_per_min=5e7)
    assert core(events, 770.0) == ["BREAK", "RETEST", "BREAK_RETEST_HOLD"]
    s = next(e for e in events if e.kind == "BREAK_RETEST_HOLD").setup
    assert s.direction == CALL and s.next_target_level == 775.0
    assert s.conviction_tag == "CONFIRMED"


def test_retest_without_rejection_never_fires_and_reclaim_invalidates():
    candles = ramp(7112.0, 7104.2, 30) + [
        (7104.0, 7104.5, 7095.0, 7096.0),  # BREAK
        (7096.0, 7099.5, 7095.5, 7097.5),  # RETEST (bullish)
        (7097.5, 7104.0, 7097.0, 7103.5),  # grinds up, no rejection
        (7103.5, 7108.5, 7103.0, 7108.0),  # closes above 7107.1 -> reclaim
    ]
    _, events = drive(candles, PUT_LEVELS, ndf_per_min=-5e7)
    assert core(events, 7100.0) == ["BREAK", "RETEST", "INVALIDATED"]


def test_approach_fires_once_and_rearms_after_moving_away():
    tr = LevelTracker("SPX", Level("GEX MAX GAMMA", 7100.0, "GEX_MAX_GAMMA"), ScannerConfig())
    ts = pd.Timestamp("2026-12-14 10:00", tz=ET)
    assert [e.kind for e in tr.process_spot(7112.0, ts, [], None, None)] == ["APPROACHING_LEVEL"]
    assert tr.process_spot(7111.0, ts, [], None, None) == []
    assert tr.process_spot(7140.0, ts, [], None, None) == []  # 0.56% away -> re-arm
    assert [e.kind for e in tr.process_spot(7105.0, ts, [], None, None)] == ["APPROACHING_LEVEL"]


def test_startup_replays_history_silently_but_reports_the_active_setup():
    full = candles_to_1m(put_scenario())
    end = full.index[-1] + pd.Timedelta(minutes=1)
    sc = Scanner(
        price=MockPriceProvider({"SPX": full}),
        levels=MockLevelsProvider({"SPX": PUT_LEVELS}),
        ndf=MockNdfProvider({"SPX": ndf_line(full.index, -5e7)}),
        symbols=["SPX"],
        always_on=True,
        now_fn=lambda: end.to_pydatetime(),
    )
    assert asyncio.run(sc.tick()) == []
    assert sc.active[("SPX", "7100.00")].setup_state == "BREAK_RETEST_REJECT"


def test_stale_bars_are_not_evaluated():
    full = candles_to_1m(put_scenario())
    later = (full.index[-1] + pd.Timedelta(minutes=10)).to_pydatetime()
    sc = Scanner(
        price=MockPriceProvider({"SPX": full}),
        levels=MockLevelsProvider({"SPX": PUT_LEVELS}),
        ndf=MockNdfProvider({}),
        symbols=["SPX"],
        always_on=True,
        now_fn=lambda: later,
    )
    assert asyncio.run(sc.tick()) == []
    assert sc.status["SPX"]["stale"] is True and sc.active == {}


def test_forming_candle_is_excluded():
    one = candles_to_1m([(1.0, 2.0, 0.5, 1.5)] * 2)
    assert closed_5m(one.iloc[:4], pd.Timestamp("2026-12-14 09:34", tz=ET)).empty
    assert len(closed_5m(one.iloc[:5], pd.Timestamp("2026-12-14 09:35", tz=ET))) == 1


# --- NDF slopes and tags -----------------------------------------------------


def test_ndf_slope_uses_now_and_the_sample_n_minutes_back():
    idx = pd.DatetimeIndex([START + pd.Timedelta(minutes=m) for m in range(0, 21)]).tz_convert(
        "UTC"
    )
    s = pd.Series(np.linspace(1e9, -1e9, 21), index=idx)
    now = idx[-1]
    assert ndf_slope(s, now, 5) == pytest.approx(s.iloc[-1] - s.iloc[-6])
    assert ndf_slope(pd.Series(dtype=float), now, 5) is None
    assert ndf_slope(s.iloc[:3], now, 5) is None  # no sample near now-5m


def test_ndf_provider_reads_single_name_live_file(tmp_path):
    """Single names get NDF from gexpub's multi socket; MU/AMD stay unavailable."""
    import json

    from src.scanner.live import NDF_SYMBOLS, GexFileNdfProvider

    assert "MSFT" in NDF_SYMBOLS and "AAPL" in NDF_SYMBOLS
    assert "MU" not in NDF_SYMBOLS and "AMD" not in NDF_SYMBOLS
    now = pd.Timestamp.now(tz="UTC")
    (tmp_path / "gex_live_MSFT.json").write_text(json.dumps(
        {"ndf": 1.2e8, "flow_stale": False, "flow_as_of": now.isoformat()}))
    provider = GexFileNdfProvider(root=tmp_path)
    series = provider.series("MSFT")
    assert len(series) == 1 and series.iloc[0] == pytest.approx(1.2e8)
    assert provider.series("MU").empty


def test_conviction_tags():
    assert conviction(PUT, -5e8, -1e9)["conviction_tag"] == "CONFIRMED"
    assert conviction(PUT, -5e8, -1e9)["trade_style_hint"] == "runner"
    assert conviction(PUT, -5e8, 1e9)["trade_style_hint"] == "quick_scalp"
    div = conviction(PUT, 5e8, -1e9)
    assert div["conviction_tag"] == "LOW_CONVICTION_DIVERGENCE" and div["ndf_5m_aligned"] is False
    assert conviction(CALL, None, 1e9)["conviction_tag"] == "NDF_UNAVAILABLE"
    assert conviction(None, -5e8, -1e9)["conviction_tag"] == "PENDING"


# --- surface -----------------------------------------------------------------


def test_terminal_format_shows_target_and_tags():
    _, events = drive(put_scenario(), PUT_LEVELS, ndf_per_min=-5e7)
    text = format_event(next(e for e in events if e.kind == "BREAK_RETEST_REJECT"))
    assert "BREAK_RETEST_REJECT" in text and "target 7050" in text and "CONFIRMED" in text


def test_alerts_endpoint_lists_setups_with_required_fields():
    sc, _ = drive(put_scenario(), PUT_LEVELS, ndf_per_min=-5e7)
    client = TestClient(create_app(sc, run_loop=False))
    body = client.get("/alerts").json()
    row = next(
        r
        for r in body["setups"]
        if r["trigger_level"] == 7100.0 and r["setup_state"] == "BREAK_RETEST_REJECT"
    )
    for key in (
        "ticker",
        "trigger_level",
        "setup_state",
        "ema_aligned",
        "ndf_5m_aligned",
        "ndf_15m_aligned",
        "conviction_tag",
        "next_target_level",
        "invalidation_level",
        "timestamp",
    ):
        assert key in row
    assert row["next_target_level"] == 7050.0
    assert client.get("/events").status_code == 200


def test_stale_data_clears_active_setups_and_prior_session_is_not_evaluated():
    candles = put_scenario()
    sc, _ = drive(candles, PUT_LEVELS, ndf_per_min=-5e7)
    assert sc.active
    full = candles_to_1m(candles)
    sc.now_fn = lambda: (full.index[-1] + pd.Timedelta(minutes=30)).to_pydatetime()
    sc.price.bars["SPX"] = full
    assert asyncio.run(sc.tick()) == []
    assert sc.active == {}

    yesterday = candles_to_1m(put_scenario()).copy()
    yesterday.index = yesterday.index - pd.Timedelta(days=1)
    today_only = candles_to_1m([(7100.0, 7101.0, 7099.0, 7100.5)] * 12)
    both = pd.concat([yesterday, today_only]).sort_index()
    sc2 = Scanner(
        price=MockPriceProvider({"SPX": both}),
        levels=MockLevelsProvider({"SPX": PUT_LEVELS}),
        ndf=MockNdfProvider({}),
        symbols=["SPX"],
        always_on=True,
        now_fn=lambda: (both.index[-1] + pd.Timedelta(minutes=1)).to_pydatetime(),
    )
    asyncio.run(sc2.tick())
    assert not any(s.setup_state == "BREAK_RETEST_REJECT" for s in sc2.active.values())


# --- level sources, manual levels, notifications --------------------------------

from src.scanner import userlevels  # noqa: E402
from src.scanner.__main__ import main as scanner_main  # noqa: E402
from src.scanner.engine import NOTIFY_KINDS  # noqa: E402
from src.scanner.live import structure_levels, top_gamma_bars  # noqa: E402


def test_top_gamma_bars_keeps_strongest_per_side_above_the_share_floor():
    bars = [
        {"strike": 7000.0, "total": -90.0},
        {"strike": 7010.0, "total": -40.0},
        {"strike": 7020.0, "total": -5.0},
        {"strike": 7030.0, "total": 100.0},
        {"strike": 7040.0, "total": 60.0},
        {"strike": 7050.0, "total": 30.0},
    ]
    got = [(lv.kind, lv.price) for lv in top_gamma_bars(bars, n=2, min_share=0.25)]
    assert got == [
        ("GEX_BAR_POS", 7030.0),
        ("GEX_BAR_POS", 7040.0),
        ("GEX_BAR_NEG", 7000.0),
        ("GEX_BAR_NEG", 7010.0),
    ]
    assert [lv.price for lv in top_gamma_bars(bars, n=1, min_share=0.5)] == [7030.0, 7000.0]
    assert top_gamma_bars(bars, n=0) == [] and top_gamma_bars([], n=3) == []


def test_structure_levels_are_walls_max_gamma_oi_and_bars_but_no_flip():
    raw = {
        "ticker": "SPX",
        "gex_unit": "x",
        "niveles": {
            "call_wall_gamma": 7100.0,
            "put_wall_gamma": 7050.0,
            "call_wall": 7300.0,
            "put_wall": 6900.0,
        },
        "gamma": {"gamma_flip": 7080.0, "max_gamma_used": 7070.0, "max_gamma_levels": {}},
        "gamma_barras": [{"strike": 7090.0, "total": 80.0}, {"strike": 7060.0, "total": -70.0}],
    }
    levels = structure_levels(raw, "SPX", top_n=3, min_share=0.25)
    names = {lv.name for lv in levels}
    assert {
        "GEX MAX GAMMA",
        "GEX CALL WALL",
        "GEX PUT WALL",
        "OI CALL WALL",
        "OI PUT WALL",
    } <= names
    assert {"GEX BAR +1", "GEX BAR -1"} <= names
    assert not any("FLIP" in n for n in names)
    assert not any("PRIOR" in n for n in names)


def test_manual_levels_add_list_remove(tmp_path):
    path = tmp_path / "levels.json"
    assert userlevels.add(path, "mu", 770, "Mon 12/14") is True
    assert userlevels.add(path, "MU", 770.0) is False  # same price, no duplicate
    userlevels.add(path, "MU", 760)
    assert [r["price"] for r in userlevels.listing(path, "MU")["MU"]] == [760.0, 770.0]
    assert userlevels.remove(path, "MU", 770) is True
    assert userlevels.remove(path, "MU", 770) is False
    assert "MU" in userlevels.listing(path) and "SPX" not in userlevels.listing(path)


def test_old_manual_level_shapes_still_load(tmp_path):
    path = tmp_path / "levels.json"
    path.write_text('{"SPX": [7050, {"price": 7025}]}')
    rows = userlevels.load(path)["SPX"]
    assert [(r["price"], r["name"]) for r in rows] == [
        (7050.0, "USER LEVEL"),
        (7025.0, "USER LEVEL"),
    ]


def test_only_confirmed_reject_and_hold_notify():
    assert NOTIFY_KINDS == {"BREAK_RETEST_REJECT", "BREAK_RETEST_HOLD"}


def test_levels_cli_round_trip(tmp_path, monkeypatch, capsys):
    import src.scanner.__main__ as cli

    monkeypatch.setattr(cli, "LEVELS_FILE", tmp_path / "levels.json")
    assert scanner_main(["levels", "add", "MU", "770", "--name", "test"]) == 0
    assert scanner_main(["levels", "list", "MU"]) == 0
    assert "770 (test)" in capsys.readouterr().out
    assert scanner_main(["levels", "rm", "MU", "770"]) == 0
    assert scanner_main(["levels", "rm", "MU", "770"]) == 1


def test_help_text_is_available(capsys):
    import pytest as _pt

    with _pt.raises(SystemExit) as exc:
        scanner_main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--gex-top-n" in out and "--approach-alerts" in out and "examples:" in out


def test_scanner_persists_events_and_serves_by_date(tmp_path):
    from src.scanner.models import Event

    ts = pd.Timestamp("2026-12-16 14:30", tz=ET).to_pydatetime()
    s = Scanner(
        price=MockPriceProvider({}),
        levels=MockLevelsProvider({}),
        ndf=MockNdfProvider({}),
        symbols=["SPX"],
        always_on=True,
        events_dir=tmp_path,
    )
    ev = Event(
        kind="BREAK_RETEST_REJECT", ticker="SPX",
        level=Level("prior_day", 7000.0, "PRIOR_DAY"),
        spot=6998.0, ts=ts,
    )
    s.events.append(ev)
    s._persist_events([ev])
    saved = tmp_path / "scanner_events_2026-12-16.jsonl"
    assert saved.exists()
    client = TestClient(create_app(s, run_loop=False))
    assert client.get("/events/dates").json() == ["2026-12-16"]
    by_date = client.get("/events?date=2026-12-16").json()
    assert len(by_date) == 1 and by_date[0]["kind"] == "BREAK_RETEST_REJECT"
    assert client.get("/events?date=1999-01-01").json() == []
