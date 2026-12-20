"""Backfill outcome labels for signals already in the audit log.

The live collector labels signals forward in time, so it produces nothing until
`watch` has run for weeks. But the label for a signal is just its forward return
over the next N bars, and the bars for past sessions are already cached. So the
496 signals we already recorded can be labelled NOW, giving the factor analysis
real data tonight instead of in three weeks.

Reads `data/gex_signal_audit.jsonl`, recomputes each label against the cached
bars, and writes to the `signal_outcomes` table and `data/signal_outcomes.jsonl`
(the same sinks the live collector uses). Idempotent: upserts by
(symbol, type, bar_ts), so re-running never duplicates.

    make backfill-outcomes
    make backfill-outcomes ARGS="--start 2026-10-23 --end 2026-10-29"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from src.data.history import fetch_cached  # noqa: E402
from src.data.outcome_collector import build_outcome  # noqa: E402
from src.engine.indicators import calc_atr  # noqa: E402

AUDIT = Path("data/gex_signal_audit.jsonl")
SIDECAR = "data/signal_outcomes.jsonl"


def load_audit(path: Path) -> list[dict]:
    latest: dict[tuple, dict] = {}
    with path.open() as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            latest[(r.get("symbol"), r.get("type"), str(r.get("bar_ts")))] = r
    return list(latest.values())


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="QQQ")
    parser.add_argument("--start", default="2026-10-23")
    parser.add_argument("--end", default="2026-10-29")
    parser.add_argument("--horizon", type=int, default=30)
    parser.add_argument("--no-db", action="store_true",
                        help="Write the JSONL sidecar only (no DB)")
    args = parser.parse_args()

    records = [r for r in load_audit(AUDIT)
               if str(r.get("symbol", "")).upper() == args.symbol.upper()
               and args.start <= str(r.get("bar_ts", ""))[:10] <= args.end]
    if not records:
        print("No audit signals in range.")
        return 0

    bars = await fetch_cached(args.symbol, args.start, args.end, "1m")
    bars = bars[["open", "high", "low", "close", "volume"]].copy()
    if bars.empty:
        print("No cached bars for range.")
        return 0

    high = bars["high"].values
    low = bars["low"].values
    close = bars["close"].values
    atr = calc_atr(high, low, close, 14)

    from src.data.outcome_collector import append_sidecar

    def label(r):
        at = pd.Timestamp(r["bar_ts"])
        if at not in bars.index:
            return None
        i = bars.index.get_loc(at)
        a = float(atr[i]) if i < len(atr) and atr[i] == atr[i] else None
        return build_outcome(
            symbol=args.symbol, signal_type=r["type"], bar_ts=at,
            entry_price=float(r["price"]), bars=bars, entry_index=i,
            atr=a, horizon=args.horizon,
        )

    written = resolved = unresolved = 0

    async def run():
        nonlocal written, resolved, unresolved

        async def persist(session, repo):
            nonlocal written, resolved, unresolved
            for r in records:
                row = label(r)
                if row is None:
                    continue
                append_sidecar(row, SIDECAR)
                if session is not None:
                    await repo.upsert(session, row)
                written += 1
                resolved += 1 if row.resolved else 0
                unresolved += 0 if row.resolved else 1

        if args.no_db:
            await persist(None, None)
            return
        try:
            from src.db.database import get_async_session_factory, init_db
            from src.db.repository import SignalOutcomeRepository

            await init_db()
            async with get_async_session_factory()() as session:
                await persist(session, SignalOutcomeRepository())
                await session.commit()
        except Exception as exc:
            print(f"DB unavailable ({type(exc).__name__}); sidecar only.")

    await run()
    print(f"Backfilled {written} labels ({resolved} resolved, "
          f"{unresolved} unresolved) → {SIDECAR}"
          + (" (sidecar only)" if args.no_db else " + signal_outcomes table"))
    print("Now run: make outcomes   ·   make regime-test   ·   make volume-test")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
