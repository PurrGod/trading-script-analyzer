"""Explain WHY a price zone mattered: measured evidence, labelled interpretation.

For a symbol/date/price it combines: touch episodes and outcomes (5m bars),
touch-bar volume, pre-open level confluence, the strike's gamma ladder from
watch's local 5s archive (fresh RTH frames only), and — for today only —
option volume/OI at the strike. Facts and hypotheses are printed separately.

Usage:
    poetry run python scripts/sr_explain.py --symbol QQQ --date 2026-11-16 --price 660
    poetry run python scripts/sr_explain.py --symbol QQQ --date 2026-11-11 --price 690 695
    make explain SYMBOL=QQQ ARGS="--date 2026-11-16 --price 660"

No prediction is made. A zone that held yesterday carries no guarantee.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.sr_levels import fetch_bars  # noqa: E402
from src.engine.sr_explain import zone_evidence  # noqa: E402
from src.engine.sr_levels import atr_5m, build_levels  # noqa: E402

ET = ZoneInfo("America/New_York")


def load_archive(symbol: str, day: str) -> list[dict]:
    path = Path("data") / f"gex_archive_{symbol.upper()}_{day}.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def chain_at_strike(symbol: str, price: float) -> list[dict]:
    """Today's traded volume/OI near the strike, nearest expiry. Post-close the
    0DTE expiry is gone from yfinance, so this is the NEXT expiry's activity
    traded today — labelled, never presented as 0DTE."""
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        if not ticker.options:
            return []
        expiry = ticker.options[0]
        chain = ticker.option_chain(expiry)
        rows = []
        for kind, frame in (("call", chain.calls), ("put", chain.puts)):
            near = frame.loc[(frame.strike - price).abs() <= 1.0]
            for _, r in near.iterrows():
                rows.append({"expiry": expiry, "strike": float(r.strike),
                             "type": kind,
                             "volume": int(r.volume) if pd.notna(r.volume) else 0,
                             "open_interest": int(r.openInterest)
                             if pd.notna(r.openInterest) else 0})
        return rows
    except Exception:
        return []


def interpret(ev: dict) -> list[str]:
    """Hypotheses consistent with the facts — never verdicts."""
    out = []
    g = ev.get("gamma")
    if g:
        if g["median_bn"] > 0 and g["max_bn"] >= 1.0:
            out.append(f"HYPOTHESIS: positive gamma at {g['strike']:.0f} "
                       f"(median {g['median_bn']:+.2f}bn, peak {g['max_bn']:+.2f}bn) "
                       "is consistent with dealer hedging damping approaches.")
        if g["last_bn"] < 0 and g["min_bn"] <= -1.0:
            out.append(f"HYPOTHESIS: negative gamma grew at {g['strike']:.0f} "
                       f"(to {g['last_bn']:+.2f}bn). That is amplification risk on a "
                       "break, NOT damping — the hold is not explained by positive gamma.")
        if g["sign_flips"]:
            out.append(f"NOTE: exposure sign flipped {g['sign_flips']}x during the "
                       "session; the zone's character changed intraday.")
    else:
        out.append("No fresh archive ladder for this strike/day; gamma evidence unavailable.")
    sources = {s for c in ev["preopen_confluence"] for s in c["source"].split("+")}
    if "round_number" in sources:
        out.append("HYPOTHESIS: round-number order clustering (take-profit/limit orders "
                   "concentrate at round prices; Osler 2003, Bhattacharya 2012).")
    if len(sources - {"round_number"}) >= 1 and ev["preopen_confluence"]:
        out.append(f"Confluence: {len(ev['preopen_confluence'])} pre-open source(s) "
                   f"listed this zone: {', '.join(sorted(sources))}.")
    puts = [r for r in ev["options"] if r["type"] == "put"]
    calls = [r for r in ev["options"] if r["type"] == "call"]
    pv = sum(r["volume"] for r in puts)
    cv = sum(r["volume"] for r in calls)
    if pv or cv:
        out.append(f"HYPOTHESIS: option flow at the strike — put volume {pv:,} vs "
                   f"call volume {cv:,} (nearest expiry, traded today). Dealer hedging "
                   "of that flow is a candidate mechanism, not a proven cause.")
    n = ev["episodes"]
    if n:
        h = ev["outcomes"]["held"]
        out.append(f"DESCRIPTIVE: {h}/{n} touch episodes held under the symmetric "
                   "0.5ATR close rule. This describes the session; it is not a "
                   "probability for the next touch.")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--date", required=True, help="session date YYYY-MM-DD")
    parser.add_argument("--price", type=float, nargs="+", required=True)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--tol", type=float, default=None, help="zone half-width in points")
    args = parser.parse_args()
    symbol = args.symbol.upper()
    day = pd.Timestamp(args.date)
    bars = fetch_bars(symbol, min(60, args.days))
    if day < bars.index[0].normalize() or day > bars.index[-1].normalize():
        raise SystemExit(f"{args.date} outside fetched history "
                         f"({bars.index[0].date()} .. {bars.index[-1].date()})")
    minutes = bars.index.hour * 100 + bars.index.minute
    session = bars.loc[(bars.index.normalize() == day) & (minutes >= 930) & (minutes < 1600)]
    if session.empty:
        raise SystemExit(f"no RTH bars for {symbol} on {args.date}")
    prior = bars.loc[bars.index < day + pd.Timedelta(hours=9, minutes=30)]
    atr = atr_5m(prior)
    if not atr:
        raise SystemExit("not enough prior bars for ATR")
    preopen = build_levels(bars, as_of=day + pd.Timedelta(hours=9, minutes=30))
    archive = load_archive(symbol, args.date)
    today = datetime.now(ET).date().isoformat()
    report = {"symbol": symbol, "date": args.date, "zones": []}
    for price in args.price:
        chain = chain_at_strike(symbol, price) if args.date == today else []
        # Attribution uses a wider zone than the strict scorer: a level can be
        # front-run (today's 660 low was 660.48, never inside ±0.15ATR).
        tol = args.tol if args.tol else 0.5 * atr
        ev = zone_evidence(session, price, atr=atr, tol=tol,
                           archive_rows=archive, day=args.date,
                           preopen_levels=preopen["levels"], chain_rows=chain)
        report["zones"].append(ev)
        print(f"\n=== {symbol} {args.date} · zone {price:.2f} ±{ev['zone']:.2f} "
              f"(5m ATR {atr:.2f}) ===")
        print(f"FACTS · {ev['episodes']} touch episodes / {ev['touch_bars']} bars · "
              f"held {ev['outcomes']['held']} / broke {ev['outcomes']['broke']} / "
              f"chop {ev['outcomes']['chop']}")
        if ev["first_touch"]:
            print(f"  first touch {ev['first_touch'][11:16]} · last {ev['last_touch'][11:16]} ET")
        na = ev.get("nearest_approach")
        if na and ev["episodes"] == 0:
            print(f"  NEVER TOUCHED the zone: nearest approach {na['gap_points']:.2f} pts "
                  f"({na['gap_atr']:.2f} ATR) at {na['ts'][11:16]} ET, "
                  f"bar low {na['bar_low']:.2f} — the level was front-run")
        if ev["touch_volume_vs_session"]:
            print(f"  touch-bar volume {ev['touch_volume_vs_session']}x session average")
        for ep in ev["episode_detail"]:
            print(f"  {ep['first_ts'][11:16]}–{ep['last_ts'][11:16]} "
                  f"{'from above' if ep['from_above'] else 'from below'} → {ep['outcome']}")
        if ev["preopen_confluence"]:
            print("  pre-open sources: " + ", ".join(
                f"{c['price']:.2f} {c['source']}" for c in ev["preopen_confluence"]))
        g = ev["gamma"]
        if g:
            print(f"  gamma {g['strike']:.0f} strike ({g['frames']} fresh 5s frames): "
                  f"{g['first_bn']:+.2f} → {g['last_bn']:+.2f}bn · "
                  f"range {g['min_bn']:+.2f}..{g['max_bn']:+.2f} · median {g['median_bn']:+.2f}")
        for r in ev["options"]:
            print(f"  options {r['expiry']} {r['strike']:.0f} {r['type']}: "
                  f"vol {r['volume']:,} · OI {r['open_interest']:,}")
        if args.date != today:
            print("  options: historical chain unavailable (yfinance is live-only)")
        for line in interpret(ev):
            print("  " + line)
    out = Path("data") / f"sr_explain_{symbol}_{args.date}.json"
    out.write_text(json.dumps(report, indent=2))
    print(f"\nsaved: {out}")


if __name__ == "__main__":
    main()
