"""Live data providers for the scanner, using the same sources the dashboards use."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pandas as pd

# Symbols the vendor streams NDF for. Verified 2026-12-15 on ws/ndf-multi:
# single names DO stream NDF/FEP/premiums there (their GEX fields stay null);
# the old single-ticker endpoint was silent for them. MU/AMD are not in the
# vendor's list at all, so they keep NDF_UNAVAILABLE. The publisher for the
# single names is `gexpub` (one multi socket); SPX/QQQ come from `watch`.
from src.data.gexfocus import SUPPORTED as NDF_SYMBOLS
from src.scanner import userlevels
from src.scanner.bars import ET
from src.scanner.models import Level

# Named GEX and OI levels taken from the vendor structure. The flip is deliberately
# not here: the scanner watches walls and max gamma only.
STRUCTURE_LEVELS = (
    ("max_gamma_strike", "GEX MAX GAMMA", "GEX_MAX_GAMMA"),
    ("call_wall_gamma", "GEX CALL WALL", "GEX_CALL_WALL"),
    ("put_wall_gamma", "GEX PUT WALL", "GEX_PUT_WALL"),
    ("call_wall", "OI CALL WALL", "OI_CALL_WALL"),
    ("put_wall", "OI PUT WALL", "OI_PUT_WALL"),
)


def top_gamma_bars(bars: list[dict], n: int = 3, min_share: float = 0.25) -> list[Level]:
    """Strongest per-strike gamma on each side, so secondary magnets appear automatically.

    A strike qualifies when |total| >= min_share x the largest |total| on the ladder.
    Up to `n` per side: positive (call-dominated) and negative (put-dominated) bars.
    """
    rows = [
        (float(b["strike"]), float(b["total"]))
        for b in bars
        if isinstance(b.get("strike"), int | float) and isinstance(b.get("total"), int | float)
    ]
    if not rows or n <= 0:
        return []
    peak = max(abs(t) for _, t in rows)
    if peak <= 0:
        return []
    floor = min_share * peak
    pos = sorted((r for r in rows if r[1] >= floor), key=lambda r: -r[1])[:n]
    neg = sorted((r for r in rows if r[1] <= -floor), key=lambda r: r[1])[:n]
    out = [Level(f"GEX BAR +{i + 1}", s, "GEX_BAR_POS") for i, (s, _) in enumerate(pos)]
    out += [Level(f"GEX BAR -{i + 1}", s, "GEX_BAR_NEG") for i, (s, _) in enumerate(neg)]
    return out


def structure_levels(
    raw: dict, symbol: str, *, top_n: int = 3, min_share: float = 0.25
) -> list[Level]:
    """Named walls, max gamma and OI walls, plus the top gamma bars, from one MCP payload."""
    from src.data.gexfocus_macro import normalize_structure

    if not isinstance(raw, dict):
        return []
    st = normalize_structure(raw, symbol)
    if not st.get("available"):
        return []
    levels = [
        Level(name, float(st[field]), kind)
        for field, name, kind in STRUCTURE_LEVELS
        if st.get(field)
    ]
    bars = raw.get("gamma_barras") or raw.get("gamma_bars") or []
    return levels + top_gamma_bars(bars, top_n, min_share)


class WebullPriceProvider:
    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        from src.data.bars import fetch_live_bars

        return await fetch_live_bars(symbol)


class ItickPriceProvider:
    """Index candles (SPX) from iTick's REST kline. Free tier: 5 requests a minute."""

    def __init__(self, api_key: str, base: str):
        self.key = api_key
        self.base = base.removeprefix("https://").removeprefix("http://").rstrip("/")

    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(
                f"https://{self.base}/indices/kline",
                params={"region": "GB", "code": symbol.upper(), "kType": 1, "limit": 500},
                headers={"token": self.key},
            )
        payload = r.json()
        rows = payload.get("data") or []
        if payload.get("code") not in (0, None) or not rows:
            raise RuntimeError(f"iTick kline {symbol}: {str(payload.get('msg'))[:80]}")
        recs = [
            {
                "ts": pd.Timestamp(int(x["t"]), unit="ms", tz="UTC").tz_convert(ET),
                "open": float(x["o"]),
                "high": float(x["h"]),
                "low": float(x["l"]),
                "close": float(x["c"]),
                "volume": float(x.get("v") or 0.0),
            }
            for x in rows
            if x.get("t") is not None
        ]
        return pd.DataFrame(recs).set_index("ts").sort_index()


class ArchivePriceProvider:
    """1-minute index candles rebuilt from the GEX archive's price samples.

    iTick's free tier started answering `auth failed` (2026-12-17) and an index
    symbol then had NO bars at all: no levels, no setups, and the context
    window's LEVEL ALERTS / SYMBOL LEVELS panels went blank for SPX. The
    publisher already archives the vendor price every 5 s, so those samples are
    a local, auth-free source for the same 1-minute series the chart draws.
    """

    def __init__(self, interval: str = "1m"):
        self.interval = interval

    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        from src.data.gex_candles import candles_from_archive

        built = candles_from_archive(symbol.upper(), self.interval) or {}
        rows = (built.get("bars") or {}).get(symbol.upper()) or []
        if not rows:
            raise RuntimeError(f"no archived bars for {symbol}")
        recs = [
            {
                "ts": pd.Timestamp(str(b[0])).tz_localize(ET)
                if pd.Timestamp(str(b[0])).tzinfo is None
                else pd.Timestamp(str(b[0])).tz_convert(ET),
                "open": float(b[1]), "high": float(b[2]),
                "low": float(b[3]), "close": float(b[4]), "volume": 0.0,
            }
            for b in rows
        ]
        return pd.DataFrame(recs).set_index("ts").sort_index()


class FallbackPriceProvider:
    """Try each provider in order; the first non-empty series wins.

    Keeps the primary source authoritative when it works and degrades instead of
    failing the whole symbol when it does not.
    """

    def __init__(self, *providers):
        self.providers = [p for p in providers if p is not None]

    async def bars_1m(self, symbol: str) -> pd.DataFrame:
        errors: list[str] = []
        for provider in self.providers:
            try:
                df = await provider.bars_1m(symbol)
                if df is not None and len(df):
                    return df
            except Exception as exc:  # noqa: BLE001 - try the next source
                errors.append(f"{type(provider).__name__}: {str(exc)[:70]}")
        raise RuntimeError("; ".join(errors) or f"no bars for {symbol}")


def _mcp_structure(api_key: str, symbol: str, url: str | None) -> dict:
    from src.data.mcp_client import DEFAULT_URL, get_client

    return get_client(api_key, url=url or DEFAULT_URL, timeout=30).call_tool(
        "intraday_structure", {"ticker": symbol.lower()})


class StructureLevelsProvider:
    """GEX walls, max gamma, OI walls and top gamma bars from the vendor MCP structure.

    Same source the context panel uses, so the levels line up with what you see there.
    One MCP call per symbol, cached, so it stays well under the rate limit.
    """

    def __init__(
        self,
        api_key: str,
        url: str | None = None,
        *,
        ttl_s: int = 180,
        top_n: int = 3,
        min_share: float = 0.25,
    ):
        self.key = api_key
        self.url = url
        self.ttl = ttl_s
        self.top_n = top_n
        self.min_share = min_share
        self._cache: dict[str, tuple[float, list[Level]]] = {}
        self.errors: dict[str, str] = {}

    async def levels(self, symbol: str, bars: pd.DataFrame) -> list[Level]:
        sym = symbol.upper()
        hit = self._cache.get(sym)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        levels: list[Level] = []
        try:
            raw = await asyncio.to_thread(_mcp_structure, self.key, sym, self.url)
            levels = structure_levels(raw, sym, top_n=self.top_n, min_share=self.min_share)
            self.errors.pop(sym, None)
        except Exception as exc:  # noqa: BLE001
            self.errors[sym] = type(exc).__name__
        self._cache[sym] = (time.monotonic(), levels)
        return levels


class UserLevelsProvider:
    """Manual levels from data/scanner_levels.json (manage with `scanner levels`)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    async def levels(self, symbol: str, bars: pd.DataFrame) -> list[Level]:
        return [
            Level(r["name"], float(r["price"]), "USER")
            for r in userlevels.load(self.path).get(symbol.upper(), [])
        ]


def _utc(value) -> pd.Timestamp | None:
    try:
        t = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.tz_localize(ET)
    return t.tz_convert("UTC")


def _empty_ndf() -> pd.Series:
    return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))


class GexFileNdfProvider:
    """NDF samples for the streamed symbols: today's archive once, then the live file.

    Samples come from the publishers: `watch` for SPX/QQQ, `gexpub` (one multi
    socket) for SPY and the single names. Without a running publisher a symbol
    stays NDF_UNAVAILABLE. Stale samples are skipped.
    """

    def __init__(self, root: Path = Path("data"), keep_minutes: int = 60):
        self.root = Path(root)
        self.keep = pd.Timedelta(minutes=keep_minutes)
        self._buf: dict[str, pd.Series] = {}
        self._seeded: set[str] = set()

    def series(self, symbol: str) -> pd.Series:
        sym = symbol.upper()
        if sym not in NDF_SYMBOLS:
            return _empty_ndf()
        if sym not in self._seeded:
            self._seeded.add(sym)
            self._buf[sym] = self._seed(sym)
        buf = self._buf.get(sym, _empty_ndf())
        point = self._live(sym)
        if point is not None and point[0] not in buf.index:
            add = pd.Series([point[1]], index=pd.DatetimeIndex([point[0]]))
            buf = pd.concat([buf, add]).sort_index()
        if len(buf):
            buf = buf[buf.index >= buf.index[-1] - self.keep]
        self._buf[sym] = buf
        return buf

    def _seed(self, sym: str) -> pd.Series:
        day = pd.Timestamp.now(tz=ET).strftime("%Y-%m-%d")
        path = self.root / f"gex_archive_{sym}_{day}.jsonl"
        points: dict[pd.Timestamp, float] = {}
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("flow_stale") or row.get("ndf") is None:
                    continue
                t = _utc(row.get("flow_as_of"))
                if t is not None:
                    points[t] = float(row["ndf"])
        if not points:
            return _empty_ndf()
        return pd.Series(list(points.values()), index=pd.DatetimeIndex(list(points))).sort_index()

    def _live(self, sym: str) -> tuple[pd.Timestamp, float] | None:
        try:
            d = json.loads((self.root / f"gex_live_{sym}.json").read_text())
        except (OSError, ValueError):
            return None
        if d.get("flow_stale") or d.get("ndf") is None:
            return None
        t = _utc(d.get("flow_as_of"))
        return None if t is None else (t, float(d["ndf"]))
