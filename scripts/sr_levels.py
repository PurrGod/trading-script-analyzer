"""Daily support/resistance levels for QQQ/SPY — print, save, and backtest.

Levels come from prior sessions only (plus observed premarket), so the same
builder is used live and in the pre-open test. Gamma levels are optional and
labelled with the vendor snapshot clock; the backtest excludes them because
no reliable pre-open gamma history exists locally.

Usage:
    poetry run python scripts/sr_levels.py --symbol QQQ
    poetry run python scripts/sr_levels.py --symbol SPY --gamma
    poetry run python scripts/sr_levels.py --symbol QQQ --test --days 30
    poetry run python scripts/sr_levels.py --symbol QQQ --date 2026-11-13 --days 30 --chart
    poetry run python scripts/sr_levels.py --symbol SPY --date 2026-11-16 --time 13:00 --chart

Output: data/sr_levels_{SYMBOL}_{DATE}.json (live) or
        data/sr_levels_test_{SYMBOL}.json (backtest report).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.sr_levels import build_levels, score_session  # noqa: E402

ET = "America/New_York"


def fetch_bars(symbol: str, days: int) -> pd.DataFrame:
    """5m candles from Webull only (PRE,RTH,ATH), ET-naive, unadjusted.

    Webull is the candle source of record; yfinance is NOT used for bars.
    Options chains (expected move) still come from yfinance — Webull's SDK
    does not provide chains.
    """
    from src.data.webull import WebullError, get_webull

    end = pd.Timestamp.now(tz=ET).tz_localize(None).normalize()
    start = end - pd.Timedelta(days=days)
    try:
        df = get_webull().get_range(symbol, start.date().isoformat(),
                                    end.date().isoformat(), "5m")
    except WebullError as exc:
        raise SystemExit(f"Webull bars unavailable: {exc}") from None
    if df.empty:
        raise SystemExit(f"no Webull 5m bars returned for {symbol}")
    return df


def load_gamma(symbol: str) -> dict | None:
    path = Path("data") / f"gex_live_{symbol.upper()}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except ValueError:
        return None


def fetch_expected_move(symbol: str, spot: float) -> dict | None:
    """1-sigma daily expected move from the nearest-expiry ATM straddle.

    EM ≈ straddle mid / 0.8 (the straddle prices ~0.8 sigma). The expiry is
    returned and must be displayed: after the close the nearest expiry is the
    NEXT session, and a 0DTE read during RTH is today's. None on any failure;
    levels still build without it.
    """
    try:
        ticker = yf.Ticker(symbol)
        expiries = ticker.options
        if not expiries:
            return None
        expiry = expiries[0]
        chain = ticker.option_chain(expiry)
        calls, puts = chain.calls, chain.puts
        strikes = sorted(set(calls.strike) & set(puts.strike))
        if not strikes:
            return None
        strike = min(strikes, key=lambda k: abs(k - spot))

        def mid(row):
            bid, ask = float(row.bid), float(row.ask)
            if bid > 0 and ask > 0 and ask >= bid:
                return (bid + ask) / 2.0
            last = float(row.lastPrice)
            return last if last > 0 else None

        cm = mid(calls.loc[calls.strike == strike].iloc[0])
        pm = mid(puts.loc[puts.strike == strike].iloc[0])
        if cm is None or pm is None:
            return None
        em = (cm + pm) / 0.8
        return {"points": round(em, 2), "pct": em / spot, "expiry": expiry,
                "strike": float(strike), "method": "ATM straddle mid / 0.8",
                "anchor": "prior_close"}
    except Exception:
        return None


def print_levels(result: dict, symbol: str) -> None:
    spot, atr = result["spot"], result["atr_5m"]
    print(f"{symbol} · as_of {result['as_of']} ET · spot {spot} · "
          f"5m ATR {atr:.3f}" if atr else f"{symbol} · spot {spot} · ATR unavailable")
    print(f"prior session {result['prior_session']} · inputs last bar {result['inputs_last_bar']}")
    em = result.get("expected_move")
    if em:
        print(f"expected move ±{em['points']:.2f} ({em['pct']:.2%}) · {em['expiry']} "
              f"expiry · {em['method']} · anchor prior close")
    print(f"{'price':>9} {'kind':<11} {'dist':>7} {'distATR':>8}  source / note")
    for lv in result["levels"]:
        dist = lv["price"] - spot
        d_atr = f"{dist / atr:+.2f}" if atr else "—"
        extra = lv.get("note") or ""
        if lv.get("gamma_stale"):
            extra += f" [STALE snapshot {lv.get('source_as_of')}]"
        strength = f" str {lv['strength_atr']:.1f}ATR" if lv.get("strength_atr") else ""
        print(f"{lv['price']:>9.2f} {lv['kind']:<11} {dist:>+7.2f} {d_atr:>8}  "
              f"{lv['source']}{strength} · {extra}")
    print("Advisory zones, not predictions. Gamma rows are snapshot context, not live levels.")


def run_test(symbol: str, days: int) -> dict:
    bars = fetch_bars(symbol, days)
    rth_minutes = bars.index.hour * 100 + bars.index.minute
    rth = bars.loc[(rth_minutes >= 930) & (rth_minutes < 1600)]
    sessions = sorted(set(rth.index.normalize()))
    per_source: dict[str, Counter] = {}
    per_day = []
    for day in sessions[1:]:
        as_of = day + pd.Timedelta(hours=9, minutes=30)
        result = build_levels(bars, as_of=as_of)
        atr = result["atr_5m"]
        session = rth.loc[rth.index.normalize() == day]
        if not atr or session.empty or not result["levels"]:
            continue
        scored = score_session(result["levels"], session, atr=atr)
        counts = Counter()
        for row in scored:
            for source in row["level"]["source"].split("+"):
                per_source.setdefault(source, Counter())[row["outcome"]] += 1
                counts[row["outcome"]] += 1
        per_day.append({"date": day.date().isoformat(), "levels": len(scored),
                        "outcomes": dict(counts)})
    report = {"symbol": symbol, "method": "pre_open_0930_prior_data_only",
              "definitions": "symmetric closes 0.5ATR beyond the 0.15ATR zone edge "
                             "within 6 bars of touch: approach-side close first=held, "
                             "far-side close first=broke, neither=chop",
              "gamma_excluded": "no reliable pre-open gamma history locally",
              "sessions": len(per_day), "per_source": {k: dict(v) for k, v in per_source.items()},
              "per_day": per_day}
    print(f"\n{symbol} pre-open level test · {len(per_day)} sessions · "
          f"{sessions[1].date()} .. {sessions[-1].date()}")
    print(f"{'source':<15} {'touched':>8} {'held':>6} {'broke':>6} {'chop':>6} "
          f"{'untouched':>10} {'held/touched':>13}")
    for source, c in sorted(per_source.items()):
        touched = c["held"] + c["broke"] + c["chop"]
        rate = f"{c['held'] / touched:.0%}" if touched else "—"
        print(f"{source:<15} {touched:>8} {c['held']:>6} {c['broke']:>6} {c['chop']:>6} "
              f"{c['untouched']:>10} {rate:>13}")
    print("Small sample; per-source rates are descriptive, not a validated edge.")
    return report


def write_svg(symbol: str, bars: pd.DataFrame, result: dict, day: pd.Timestamp,
              path: Path) -> int:
    """Dependency-free candle chart of `day`'s RTH session with level lines.

    Returns the number of levels drawn (those inside the session's range).
    """
    minutes = bars.index.hour * 100 + bars.index.minute
    session = bars.loc[(bars.index.normalize() == day) & (minutes >= 930)
                       & (minutes < 1600)]
    if session.empty:
        raise SystemExit(f"no RTH bars for {symbol} on {day.date()}")
    width, height, pad_l, pad_r, pad_t, pad_b = 1400, 760, 60, 230, 40, 40
    lo, hi = float(session.low.min()), float(session.high.max())
    pad = (hi - lo) * 0.06 or 0.5
    lo -= pad
    hi += pad
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    n = len(session)
    step = pw / n

    def y(p):
        return pad_t + (hi - p) / (hi - lo) * ph

    atr = result.get("atr_5m")
    title = (f"{symbol} {day.date()} 5m · levels as of {result['as_of']} ET"
             + (f" · 5m ATR {atr:.2f}" if atr else ""))
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'style="background:#1a1a1a">',
           f'<text x="{pad_l}" y="22" fill="#d8d8d8" font-family="monospace" '
           f'font-size="15">{title}</text>']
    for i, (o, bh, bl, c) in enumerate(zip(session.open, session.high,
                                           session.low, session.close)):
        x = pad_l + (i + 0.5) * step
        col = "#7fc97f" if c >= o else "#e06c75"
        bw = max(1.5, step * 0.6)
        out.append(f'<line x1="{x:.1f}" y1="{y(bh):.1f}" x2="{x:.1f}" y2="{y(bl):.1f}" '
                   f'stroke="{col}" stroke-width="1"/>')
        top, bot = y(max(o, c)), y(min(o, c))
        out.append(f'<rect x="{x - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" '
                   f'height="{max(bot - top, 1):.1f}" fill="{col}"/>')
    drawn = 0
    for lv in result["levels"]:
        p = lv["price"]
        if not lo <= p <= hi:
            continue
        drawn += 1
        col = {"resistance": "#e06c75", "support": "#7fc97f"}.get(lv["kind"], "#e5c07b")
        yy = y(p)
        out.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{pad_l + pw}" y2="{yy:.1f}" '
                   f'stroke="{col}" stroke-dasharray="5,4" stroke-width="1"/>')
        out.append(f'<text x="{pad_l + pw + 6}" y="{yy + 3:.1f}" fill="{col}" '
                   f'font-family="monospace" font-size="11">{p:.2f} '
                   f'{lv["kind"][:4]} {lv["source"]}</text>')
    for i in range(0, n, 12):
        x = pad_l + (i + 0.5) * step
        out.append(f'<text x="{x:.1f}" y="{height - 14}" fill="#8a8a8a" '
                   f'font-family="monospace" font-size="11" text-anchor="middle">'
                   f'{session.index[i].strftime("%H:%M")}</text>')
    out.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out))
    return drawn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--days", type=int, default=10,
                        help="5m history days (yfinance caps at 60)")
    parser.add_argument("--gamma", action="store_true",
                        help="include gamma strikes from watch's live file (labelled)")
    parser.add_argument("--test", action="store_true",
                        help="score pre-open levels against each session")
    parser.add_argument("--date", help="review a past session: levels as of that "
                                       "day (default 09:30, prior data only)")
    parser.add_argument("--time", default="09:30",
                        help="with --date: as-of time HH:MM (>=16:00 targets next day)")
    parser.add_argument("--chart", action="store_true",
                        help="also write an SVG candle chart with the levels")
    args = parser.parse_args()
    symbol = args.symbol.upper()
    if args.test:
        report = run_test(symbol, min(60, args.days))
        out = Path("data") / f"sr_levels_test_{symbol}.json"
        out.write_text(json.dumps(report, indent=2))
        print(f"report saved: {out}")
        return
    bars = fetch_bars(symbol, min(60, args.days))
    if args.date:
        if args.gamma:
            raise SystemExit("--gamma cannot be used with --date: the live file is "
                             "today's snapshot, not that day's gamma")
        try:
            day = pd.Timestamp(args.date)
            hh, mm = (int(x) for x in args.time.split(":"))
            as_of = day + pd.Timedelta(hours=hh, minutes=mm)
        except ValueError:
            raise SystemExit("--date must be YYYY-MM-DD and --time HH:MM")
        if as_of < bars.index[0] or day > bars.index[-1].normalize():
            raise SystemExit(f"{args.date} outside the fetched history "
                             f"({bars.index[0].date()} .. {bars.index[-1].date()}); "
                             "yfinance 5m reaches back ~60 days")
    else:
        as_of = pd.Timestamp.now(tz=ET).tz_localize(None)
        day = as_of.normalize()
    result = build_levels(bars, as_of=as_of,
                          gex=load_gamma(symbol) if args.gamma else None,
                          expected_move=(fetch_expected_move(symbol, float(bars.close.iloc[-1]))
                                         if not args.date else None))
    result["symbol"] = symbol
    print_levels(result, symbol)
    stamp = as_of.date().isoformat() + (f"_{as_of:%H%M}" if args.date else "")
    out = Path("data") / f"sr_levels_{symbol}_{stamp}.json"
    out.write_text(json.dumps(result, indent=2))
    print(f"saved: {out}")
    if args.chart:
        chart_day = day
        if as_of.hour * 100 + as_of.minute >= 1600:
            chart_day = pd.Timestamp(result["target_session"])
        svg = Path("images") / (f"sr_levels_{symbol}_{chart_day.date().isoformat()}"
                                + (f"_{as_of:%H%M}" if args.date and args.time != "09:30"
                                   else "") + ".svg")
        drawn = write_svg(symbol, bars, result, chart_day, svg)
        print(f"chart saved: {svg} ({drawn} levels in range)")


if __name__ == "__main__":
    main()
