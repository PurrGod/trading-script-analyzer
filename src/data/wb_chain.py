"""Cache the Webull OPRA 0DTE chain into the replay's on-disk layout.

The replay viewer reads a per-session set of parquet tables via
``src/data/opra.py`` (normally a Databento OPRA download). This module pulls the
same 0DTE chain from Webull (the OPRA non-display subscription) and writes
identical files, so a session captured here opens in replay with **no reader
changes** — and, unlike Databento, it works for the *current* session (Databento
refuses it without a live licence) and needs no per-session download.

Layout written under ``data/opra-<sym>/<date>/`` (matches ``src/data/opra.py``):

  definition_0dte.parquet   symbol, raw_symbol, strike_price,
                            instrument_class, expiration, contract_multiplier
  ohlcv-1m.parquet          ts_event (UTC index), symbol, open/high/low/close, volume
  open_interest.parquet     symbol, open_interest
  _source.json              {"source": "webull", ...} (informational)

Webull's option bars endpoint is a "last N" query that also takes a
``start_time``/``end_time`` range (epoch ms), so a past session is recoverable
while the contract was alive.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo("America/New_York")
OPRA_ROOT = Path("data")
_BATCH = 20            # Webull caps one option-symbol query at 20 contracts


def _now() -> datetime:
    return datetime.now(UTC)


def session_bounds(date: str) -> tuple[int, int]:
    """(start_ms, end_ms) for a session: 07:30-16:00 ET, DST-aware."""
    d = datetime.fromisoformat(date).replace(tzinfo=ET)
    return (int(d.replace(hour=7, minute=30).timestamp() * 1000),
            int(d.replace(hour=16, minute=0).timestamp() * 1000))


def candidate_roots(symbol: str) -> list[str]:
    """Webull option roots to try, e.g. SPX -> [SPX, SPXW] (SPX 0DTE is SPXW)."""
    s = symbol.upper()
    return [s] if s.endswith("W") else [s, s + "W"]


def chain_dir(symbol: str, date: str, root: Path = OPRA_ROOT) -> Path:
    return root / f"opra-{symbol.lower()}" / date


def _contract_rows(contracts) -> pd.DataFrame:
    rows = []
    for c in contracts:
        try:
            strike = float(c.get("strike_price"))
        except (TypeError, ValueError):
            strike = None
        rows.append({
            "symbol": c.get("symbol"),
            "raw_symbol": c.get("symbol"),
            "strike_price": strike,
            "instrument_class": (str(c.get("option_type") or "").upper()[:1] or None),
            "expiration": c.get("expiration_date") or c.get("init_expiration_date"),
            "contract_multiplier": c.get("multiplier"),
        })
    return pd.DataFrame(rows)


def _bars_frame(payload) -> pd.DataFrame:
    """Webull [{symbol, result:[{time,o,h,l,c,v}]}] -> per-contract 1m frame."""
    rec = []
    for block in payload or []:
        sym = (block or {}).get("symbol")
        for b in (block or {}).get("result") or []:
            try:
                rec.append({
                    "ts_event": pd.Timestamp(str(b["time"])).tz_convert("UTC"),
                    "symbol": sym,
                    "open": float(b["open"]), "high": float(b["high"]),
                    "low": float(b["low"]), "close": float(b["close"]),
                    "volume": int(b.get("volume") or 0),
                })
            except (KeyError, TypeError, ValueError):
                continue
    if not rec:
        return pd.DataFrame(columns=["symbol", "open", "high", "low", "close", "volume"])
    return pd.DataFrame(rec).set_index("ts_event").sort_index()


def _oi_frame(snaps) -> pd.DataFrame:
    rows = []
    for s in snaps or []:
        try:
            oi = int(float(s.get("open_interest")))
        except (TypeError, ValueError):
            oi = None
        rows.append({"symbol": s.get("symbol"), "open_interest": oi})
    return pd.DataFrame(rows)


def _chunks(items, n=_BATCH):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def collect(symbol: str, date: str | None = None, *, force: bool = False,
            window: float | None = None, with_oi: bool = True,
            root: Path = OPRA_ROOT) -> dict:
    """Download the 0DTE chain for one session and write the replay parquet set.

    ``window`` keeps only strikes within +/- that many points of the chain's
    middle strike (None = every 0DTE strike Webull returns). ``with_oi`` also
    fetches the (as-of-capture) open interest snapshot.
    """
    from src.data.webull import get_webull

    s = symbol.upper()
    date = date or datetime.now(ET).strftime("%Y-%m-%d")
    outdir = chain_dir(s, date, root)
    if (outdir / "ohlcv-1m.parquet").exists() and not force:
        return {"symbol": s, "date": date, "skipped": True,
                "reason": "already cached (pass --force to overwrite)"}

    w = get_webull()
    contracts, used_root = [], None
    for r in candidate_roots(s):
        contracts = w.option_contracts(r, start=date, end=date)
        if contracts:
            used_root = r
            break
    if not contracts:
        return {"symbol": s, "date": date, "error": f"no 0DTE contracts for {date}"}

    if window:
        strikes = sorted(float(c["strike_price"]) for c in contracts
                         if c.get("strike_price") is not None)
        if strikes:
            mid = strikes[len(strikes) // 2]
            contracts = [c for c in contracts if c.get("strike_price") is not None
                         and abs(float(c["strike_price"]) - mid) <= float(window)]

    syms = [c["symbol"] for c in contracts if c.get("symbol")]
    if not syms:
        return {"symbol": s, "date": date, "error": "no usable contracts"}

    start_ms, end_ms = session_bounds(date)
    bar_blocks, snaps = [], []
    for batch in _chunks(syms):
        bar_blocks += w.option_bars(batch, timespan="M1", count=500,
                                    start=start_ms, end=end_ms) or []
        if with_oi:
            snaps += w.option_snapshot(batch) or []

    outdir.mkdir(parents=True, exist_ok=True)
    _contract_rows(contracts).to_parquet(outdir / "definition_0dte.parquet", index=False)
    _bars_frame(bar_blocks).to_parquet(outdir / "ohlcv-1m.parquet")
    if snaps:
        _oi_frame(snaps).to_parquet(outdir / "open_interest.parquet", index=False)
    (outdir / "_source.json").write_text(json.dumps({
        "source": "webull", "symbol": s, "date": date, "root": used_root,
        "captured_at": _now().isoformat(), "contracts": len(syms),
    }, indent=1))

    return {"symbol": s, "date": date, "root": used_root,
            "contracts": len(syms), "written": str(outdir)}


def _grid_step(root: str) -> float:
    """0DTE strike grid: SPX/SPXW lists 5pt near the money, equities 1pt."""
    return 5.0 if root.upper().startswith("SPX") else 1.0


def repair_candidates(cached, spot: float, root: str, date: str,
                      band: float | None = None) -> list[tuple[str, float, str]]:
    """(symbol, strike, C/P) grid contracts near spot that the cache lacks.

    The listing API stops returning expired expiries, but per-symbol bar
    history stays retrievable — so missing strikes are probed by constructed
    symbol (verified 2026-12-15: SPXW 12-14 6930P returned 366 bars).
    """
    import math

    step = _grid_step(root)
    if band is None:
        band = 100.0 if step == 5.0 else 10.0
    lo = math.floor((spot - band) / step) * step
    hi = math.ceil((spot + band) / step) * step
    yy, mm, dd = date[2:4], date[5:7], date[8:10]
    out = []
    k = lo
    while k <= hi + 1e-9:
        for cp in ("C", "P"):
            sym = f"{root.upper()}{yy}{mm}{dd}{cp}{int(round(k * 1000)):08d}"
            if sym not in cached:
                out.append((sym, round(k, 2), cp))
        k += step
    return out


def _session_spot(symbol: str, date: str) -> float | None:
    """Median RTH price from the local GEX archive (fresh frames only)."""
    path = Path("data") / f"gex_archive_{symbol.upper()}_{date}.jsonl"
    if not path.exists():
        return None
    prices = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("stale") or not row.get("regular_hours"):
            continue
        p = row.get("price")
        if isinstance(p, int | float) and p > 0:
            prices.append(float(p))
    if not prices:
        return None
    prices.sort()
    return prices[len(prices) // 2]


def repair(symbol: str, date: str, *, root: Path = OPRA_ROOT,
           band: float | None = None) -> dict:
    """Add missing near-money strikes to an already-cached session.

    collect() can only list what Webull still serves; once an expiry delists,
    the listing is empty. Bars for constructed symbols still work, so probe the
    5pt/1pt grid around the session spot and merge whatever traded.
    """
    import re

    s = symbol.upper()
    base = chain_dir(s, date, root)
    defp = base / "definition_0dte.parquet"
    if not defp.exists():
        return {"symbol": s, "date": date, "error": "no cached session to repair"}
    defs = pd.read_parquet(defp)
    cached = set(defs.symbol)
    m = re.match(r"([A-Z]+)", next(iter(cached), s))
    used_root = m.group(1) if m else s
    spot = _session_spot(s, date)
    if spot is None:
        strikes = sorted(defs.strike_price.dropna().unique())
        spot = strikes[len(strikes) // 2] if strikes else None
    if spot is None:
        return {"symbol": s, "date": date, "error": "no session spot available"}

    cands = repair_candidates(cached, spot, used_root, date, band)
    if not cands:
        return {"symbol": s, "date": date, "added": 0, "probed": 0}
    from src.data.webull import get_webull

    w = get_webull()
    start_ms, end_ms = session_bounds(date)
    blocks = []
    for batch in _chunks([c[0] for c in cands]):
        blocks += w.option_bars(batch, timespan="M1", count=500,
                                start=start_ms, end=end_ms) or []
    bars = _bars_frame(blocks)
    traded = set(bars.symbol.unique()) if len(bars) else set()
    added = [c for c in cands if c[0] in traded]
    if not added:
        return {"symbol": s, "date": date, "added": 0, "probed": len(cands),
                "spot": spot}
    mult = defs.contract_multiplier.iloc[0] if len(defs) else "100"
    rows = pd.DataFrame([{"symbol": sym, "raw_symbol": sym, "strike_price": k,
                          "instrument_class": cp, "expiration": date,
                          "contract_multiplier": mult} for sym, k, cp in added])
    pd.concat([defs, rows], ignore_index=True).to_parquet(defp, index=False)
    old = base / "ohlcv-1m.parquet"
    if old.exists():
        bars = pd.concat([pd.read_parquet(old), bars]).sort_index()
    bars.to_parquet(old)
    srcp = base / "_source.json"
    meta = json.loads(srcp.read_text()) if srcp.exists() else {}
    meta.update({"repaired_at": _now().isoformat(), "added_contracts": len(added),
                 "repair_spot": spot})
    srcp.write_text(json.dumps(meta, indent=1))
    return {"symbol": s, "date": date, "added": len(added), "probed": len(cands),
            "spot": spot, "written": str(base)}


def sessions(symbol: str, root: Path = OPRA_ROOT) -> list[str]:
    """Dates this module has captured (has an ohlcv-1m.parquet), newest first."""
    base = root / f"opra-{symbol.lower()}"
    if not base.is_dir():
        return []
    return sorted((d.name for d in base.iterdir()
                   if d.is_dir() and (d / "ohlcv-1m.parquet").exists()), reverse=True)
