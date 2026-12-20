"""Local Databento OPRA 0DTE options data for the replay/options browser.

Reads the dataset written by ``scripts/databento_opra_fetch.py``: one directory
per session under ``data/opra-<sym>/<YYYY-MM-DD>/`` holding the filtered 0DTE
definitions, morning open interest, and 1-minute OHLCV / NBBO per contract.

Nothing here derives a new metric: it exposes exactly what the vendor supplied
(definition, OI, OHLCV, quotes) so the replay page can chart a real contract
next to the underlying, the GEX ladder and the strike history. Frames are
cached by file mtime because a session's OHLCV table is ~240k rows.
"""

from __future__ import annotations

import glob
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo("America/New_York")
OPRA_ROOT = Path("data")

# Bound the parsed-parquet cache so a long session can't grow it unbounded.
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_MAX = 24

_STEP = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}


def _cached(path: Path, loader):
    """Parse a parquet once per (path, mtime); None if it does not exist."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = str(path)
    hit = _CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    value = loader(path)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)), None)
    _CACHE[key] = (mtime, value)
    return value


def opra_symbols(root: Path = OPRA_ROOT) -> list[str]:
    """Symbols with a local ``data/opra-<sym>/`` directory, sorted."""
    out = []
    for p in glob.glob(str(root / "opra-*")):
        name = Path(p).name[len("opra-"):]
        if name:
            out.append(name.upper())
    return sorted(set(out))


def opra_dir(symbol: str, root: Path = OPRA_ROOT) -> Path:
    return root / f"opra-{symbol.lower()}"


def opra_dates(symbol: str, root: Path = OPRA_ROOT) -> list[str]:
    """Sessions with a downloaded OHLCV table, newest first."""
    base = opra_dir(symbol, root)
    if not base.is_dir():
        return []
    return sorted(
        (d.name for d in base.iterdir()
         if d.is_dir() and (d / "ohlcv-1m.parquet").exists()),
        reverse=True,
    )


def _session_dir(symbol: str, date: str, root: Path) -> Path:
    return opra_dir(symbol, root) / date


def _source_label(base: Path) -> str:
    """Which writer produced this session: databento (default) or webull."""
    src = _cached(base / "_source.json", lambda p: json.loads(p.read_text()))
    name = (src or {}).get("source") if isinstance(src, dict) else None
    return f"{name}-opra" if name else "databento-opra"


def _et_hm(ts) -> str | None:
    try:
        et = pd.Timestamp(ts)
        if et.tzinfo is None:
            et = et.tz_localize("UTC")
        return et.tz_convert("America/New_York").strftime("%H:%M")
    except (TypeError, ValueError):
        return None


def _mult(v) -> int | None:
    """Sanitise contract_multiplier (OPRA leaves it at the INT32 sentinel)."""
    n = _int(v)
    return n if n is not None and 0 < n <= 1_000_000 else None


def _consolidate(sub: pd.DataFrame) -> pd.DataFrame:
    """Collapse per-venue OPRA rows into one consolidated minute bar.

    Databento's OPRA ``ohlcv-1m`` is published per exchange (``publisher_id``),
    so a single contract-minute has ~20 rows. High/low are the exact envelope of
    every venue's trades and volume is their sum (trades print once, at their own
    venue). Open/close come from the highest-volume venue bar of that minute —
    the intra-minute trade order is not recoverable from several per-venue bars,
    and the residual error is bounded by the minute's own range.
    """
    flat = sub.rename_axis("ts_event").reset_index()
    pos = flat.groupby("ts_event")["volume"].idxmax()
    dom = flat.loc[pos].set_index("ts_event")
    agg = flat.groupby("ts_event").agg(high=("high", "max"), low=("low", "min"),
                                       volume=("volume", "sum"))
    agg["open"] = dom["open"]
    agg["close"] = dom["close"]
    return agg[["open", "high", "low", "close", "volume"]]


def opra_overview(symbol: str, root: Path = OPRA_ROOT) -> dict:
    """Per-session summary so the browser can show what data is available.

    Cheap: reads only the small definition/OI tables plus the OHLCV row count
    and volume sum (one pass over the minute table).
    """
    rows = []
    for date in opra_dates(symbol, root):
        base = _session_dir(symbol, date, root)
        defs = _cached(base / "definition_0dte.parquet", pd.read_parquet)
        ohlcv = _cached(base / "ohlcv-1m.parquet", pd.read_parquet)
        contracts = int(defs["raw_symbol"].nunique()) if defs is not None else 0
        if ohlcv is not None and len(ohlcv):
            volume = int(ohlcv["volume"].sum())
            minutes = int(ohlcv.index.nunique())
            first = _et_hm(ohlcv.index.min())
            last = _et_hm(ohlcv.index.max())
        else:
            volume, minutes, first, last = 0, 0, None, None
        rows.append({
            "date": date,
            "contracts": contracts,
            "rows": int(len(ohlcv)) if ohlcv is not None else 0,
            "minutes": minutes,
            "volume": volume,
            "first": first,
            "last": last,
        })
    return {"symbol": symbol.upper(), "sessions": rows}


def opra_chain(symbol: str, date: str, root: Path = OPRA_ROOT) -> dict:
    """Every downloaded 0DTE contract for a session, with OI and day volume.

    One contract row = the strike ladder for that session. Sorted by strike then
    put-before-call, matching how the strike ladder is drawn.
    """
    sym = symbol.upper()
    base = _session_dir(sym, date, root)
    defs = _cached(base / "definition_0dte.parquet", pd.read_parquet)
    ohlcv = _cached(base / "ohlcv-1m.parquet", pd.read_parquet)
    if defs is None and ohlcv is None:
        return {"symbol": sym, "date": date, "contracts": [],
                "error": "no OPRA data for this session"}
    oi = _cached(base / "open_interest.parquet", pd.read_parquet)

    vol = pd.DataFrame(columns=["symbol", "volume", "last", "minutes", "first", "last_t"])
    if ohlcv is not None and len(ohlcv):
        flat = ohlcv.rename_axis("ts_event").reset_index()
        g = flat.groupby("symbol")
        agg = g.agg(volume=("volume", "sum"), minutes=("ts_event", "nunique"),
                    t0=("ts_event", "min"), t1=("ts_event", "max"))
        last = (flat.sort_values(["ts_event", "volume"]).groupby("symbol").tail(1)
                .set_index("symbol")["close"])
        vol = pd.DataFrame({
            "symbol": agg.index,
            "volume": agg["volume"].astype("int64").to_numpy(),
            "minutes": agg["minutes"].astype("int64").to_numpy(),
            "first": [_et_hm(t) for t in agg["t0"]],
            "last_t": [_et_hm(t) for t in agg["t1"]],
            "last": [last.get(s) for s in agg.index],
        })

    merged = defs.merge(vol, on="symbol", how="left") if defs is not None else vol
    if oi is not None and len(oi):
        merged = merged.merge(oi, on="symbol", how="left")

    contracts = []
    for r in merged.itertuples(index=False):
        volume = _int(getattr(r, "volume", None)) or 0
        minutes = _int(getattr(r, "minutes", None)) or 0
        # Only strikes that actually traded this session are relevant; listed
        # but never-traded wings stay out of the chain (cache keeps them).
        if not volume or not minutes:
            continue
        strike = _num(getattr(r, "strike_price", None))
        right = str(getattr(r, "instrument_class", "") or "").upper()[:1]
        expiry = getattr(r, "expiration", None)
        expiry_s = (pd.Timestamp(expiry).strftime("%Y-%m-%d")
                    if expiry is not None and not pd.isna(expiry) else None)
        contracts.append({
            "raw": getattr(r, "symbol", None) or getattr(r, "raw_symbol", None),
            "strike": strike,
            "right": right or None,
            "expiry": expiry_s,
            "multiplier": _mult(getattr(r, "contract_multiplier", None)),
            "oi": _int(getattr(r, "open_interest", None)),
            "volume": volume,
            "last": _num(getattr(r, "last", None)),
            "minutes": minutes,
            "first": _str_or_none(getattr(r, "first", None)),
            "last_t": _str_or_none(getattr(r, "last_t", None)),
        })
    contracts.sort(key=lambda c: (c["strike"] if c["strike"] is not None else 0,
                                  c["right"] or ""))
    return {"symbol": sym, "date": date, "contracts": contracts,
            "count": len(contracts), "source": _source_label(base)}


def opra_strikes(symbol: str, date: str, root: Path = OPRA_ROOT) -> dict:
    """Per-strike call/put day volume and OI for a session (ladder overlay)."""
    chain = opra_chain(symbol, date, root)
    by: dict[float, dict] = {}
    for c in chain["contracts"]:
        s = c["strike"]
        if s is None:
            continue
        row = by.setdefault(s, {"strike": s, "call_volume": 0, "put_volume": 0,
                                "call_oi": 0, "put_oi": 0})
        side = "call" if c["right"] == "C" else "put" if c["right"] == "P" else None
        if side:
            row[f"{side}_volume"] += c["volume"] or 0
            row[f"{side}_oi"] += c["oi"] or 0
    return {"symbol": symbol.upper(), "date": date,
            "strikes": [by[s] for s in sorted(by)]}


def opra_contract(symbol: str, date: str, raw: str, interval: str = "1m",
                  rth: bool = False, root: Path = OPRA_ROOT) -> dict:
    """OHLCV candles (with volume) for one contract, resampled to `interval`.

    `rth=True` keeps only 09:30–16:00 ET; the default keeps the full downloaded
    window (07:30–16:00), so the premarket bars are visible when wanted.
    """
    sym = symbol.upper()
    base = _session_dir(sym, date, root)
    ohlcv = _cached(base / "ohlcv-1m.parquet", pd.read_parquet)
    meta = {"symbol": sym, "date": date, "raw": raw, "interval": interval,
            "rth_only": rth, "bars": [], "source": _source_label(base)}
    if ohlcv is None or not len(ohlcv):
        return {**meta, "error": "no OHLCV table for this session"}
    sub = ohlcv[ohlcv["symbol"] == raw]
    if sub.empty:
        return {**meta, "error": "contract not in this session's download"}

    defs = _cached(base / "definition_0dte.parquet", pd.read_parquet)
    if defs is not None:
        d = defs[defs["raw_symbol"] == raw]
        if len(d):
            row = d.iloc[0]
            meta.update({
                "strike": _num(row.get("strike_price")),
                "right": str(row.get("instrument_class", "") or "").upper()[:1] or None,
                "multiplier": _mult(row.get("contract_multiplier")),
            })
    oi = _cached(base / "open_interest.parquet", pd.read_parquet)
    if oi is not None:
        o = oi[oi["symbol"] == raw]
        if len(o):
            meta["oi"] = _int(o.iloc[0].get("open_interest"))

    df = _consolidate(sub)
    idx = df.index.tz_convert("America/New_York")
    df.index = idx
    if rth:
        minutes = idx.hour * 60 + idx.minute
        df = df[(minutes >= 9 * 60 + 30) & (minutes < 16 * 60)]
    if df.empty:
        return {**meta, "error": "no bars in the selected window"}

    step = _STEP.get(interval, 1)
    if step > 1:
        res = df.resample(f"{step}min", label="left", closed="left").agg(
            open=("open", "first"), high=("high", "max"), low=("low", "min"),
            close=("close", "last"), volume=("volume", "sum")).dropna(subset=["close"])
    else:
        res = df
    bars = [{
        "time": int(ts.timestamp()),
        "open": float(r.open), "high": float(r.high),
        "low": float(r.low), "close": float(r.close),
        "volume": int(getattr(r, "volume", 0) or 0),
    } for ts, r in res.iterrows()]
    meta["bars"] = bars
    meta["bar_count"] = len(bars)
    return meta


def _num(v):
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        f = float(v)
        return None if f != f else int(f)
    except (TypeError, ValueError):
        return None


def _str_or_none(v):
    """A 'HH:MM' label, or None — NaN/NaT leak here from an unmatched join."""
    if v is None:
        return None
    if isinstance(v, float) and v != v:
        return None
    s = str(v)
    return None if s in ("nan", "NaT", "", "None") else s
