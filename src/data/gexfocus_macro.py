"""GEXfocus MCP macro/calendar: fetch on demand, store locally, read for the UI.

The remote MCP exposes a us_macro tool returning a JSON blob that includes the
US economic calendar (release, forecast/consensus, previous, actual). We call
it at chosen times only (never a tight poll), normalise the calendar rows into
the same dict shape the rest of the app uses, and persist them in SQLite so
past releases and their actuals survive the feed rotating.

The vendor's exact JSON keys are not documented, so extraction is tolerant:
we search for the first list of event-like rows and map English/Spanish
aliases. `dump_keys`/the CLI make it easy to confirm the shape once a key is set.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.data.mcp_client import DEFAULT_URL, get_client

ET = ZoneInfo("America/New_York")
DEFAULT_DB = Path("data") / "gexfocus_calendar.sqlite"

# Row dicts use these app-standard keys.
_FIELDS = ("name", "date", "time", "impact", "actual", "forecast", "previous")

_ALIASES = {
    "name": ("title", "evento", "event", "name", "nombre", "indicador", "release",
             "descripcion", "description"),
    "date": ("date", "fecha", "dia", "day", "fecha_evento"),
    "time": ("time", "hora", "hora_evento"),
    "impact": ("impact", "impacto", "importancia", "prioridad"),
    "actual": ("actual", "real", "valor_actual", "valor real"),
    "forecast": ("forecast", "prevision", "previsión", "estimacion", "estimación",
                 "estimate", "consenso", "consensus", "expected", "esperado"),
    "previous": ("previous", "anterior", "previo", "valor_anterior", "prev"),
}


def _pick(row: dict, field: str):
    for key in _ALIASES[field]:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def _looks_like_event(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    return _pick(row, "name") is not None and _pick(row, "date") is not None


def extract_calendar(raw) -> list[dict]:
    """Find the calendar list inside the us_macro blob (tolerant of nesting)."""
    found: list[dict] = []

    def walk(node, depth=0):
        nonlocal found
        if found or depth > 6:
            return
        if isinstance(node, list):
            rows = [r for r in node if _looks_like_event(r)]
            if rows:
                found = rows
                return
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)

    walk(raw)
    out = []
    for row in found:
        ev = _normalize_event(row)
        if ev:
            out.append(ev)
    return out


def _to_et(date_val, time_val) -> tuple[str, str]:
    """Return (YYYY-MM-DD, HH:MM ET) from the vendor's date/time.

    The vendor's bare date + time (and any naive datetime) are **UTC** — verified
    (10-yr note auction listed 18:00 = 13:00 ET; MBA 12:00 = 07:00 ET). They are
    combined as UTC and converted, so times are labelled ET correctly instead of
    reading +5h early. An explicit offset is honoured.
    """
    raw = str(date_val)
    dt = None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        dt = None
    tz = UTC
    if dt is not None:
        day = dt.date().isoformat()
        if dt.tzinfo is not None:
            tz = dt.tzinfo
        tval = str(time_val).strip()[:5] if time_val not in (None, "") else ""
        if ":" not in tval:
            tval = dt.strftime("%H:%M") if (dt.hour or dt.minute) else ""
    else:
        day = raw[:10]
        tval = str(time_val or "").strip()[:5]
    if ":" not in tval:
        return day, ""
    try:
        combo = datetime.fromisoformat(f"{day}T{tval}:00").replace(tzinfo=tz)
    except ValueError:
        return day, tval
    et = combo.astimezone(ET)
    return et.date().isoformat(), et.strftime("%H:%M")


def _normalize_event(row: dict) -> dict | None:
    name = _pick(row, "name")
    date_val = _pick(row, "date")
    if not name or not date_val:
        return None
    day, hhmm = _to_et(date_val, _pick(row, "time"))
    impact = str(_pick(row, "impact") or "").strip().lower()
    impact = {"alto": "high", "medio": "medium", "bajo": "low",
              "alta": "high", "media": "medium", "baja": "low"}.get(impact, impact)
    if impact not in ("high", "medium", "low"):
        impact = impact or "medium"
    def num(key):
        v = _pick(row, key)
        return "" if v is None else str(v).strip()
    return {
        "name": str(name).strip(),
        "date": day,
        "time": f"{hhmm} ET" if hhmm else "",
        "impact": impact,
        "actual": num("actual"),
        "forecast": num("forecast"),
        "previous": num("previous"),
        "source": "gexfocus-mcp",
    }


def fetch_us_macro(api_key: str, url: str | None = None,
                   timeout: float = 30.0) -> dict:
    return get_client(api_key, url=url or DEFAULT_URL, timeout=timeout).call_tool(
        "us_macro", {})


def fetch_calendar(api_key: str, url: str | None = None) -> list[dict]:
    raw = fetch_us_macro(api_key, url=url)
    return extract_calendar(raw)


def _num_or_none(v):
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _top_bars(raw: dict, *, limit: int = 3) -> tuple[list[dict], list[dict]]:
    bars = raw.get("gamma_barras") or raw.get("gamma_bars") or []
    pos: list[tuple[float, float]] = []
    neg: list[tuple[float, float]] = []
    for b in bars:
        if not isinstance(b, dict):
            continue
        k = _num_or_none(b.get("strike"))
        tot = _num_or_none(b.get("total"))
        if k is None or tot is None or tot == 0:
            continue
        (pos if tot > 0 else neg).append((k, tot))
    pos.sort(key=lambda x: -x[1])
    neg.sort(key=lambda x: x[1])
    return ([{"strike": s, "total": v} for s, v in pos[:limit]],
            [{"strike": s, "total": v} for s, v in neg[:limit]])


def normalize_structure(raw, symbol: str) -> dict:
    """MCP ``intraday_structure`` payload -> normalized GEX + plan context.

    Preserves the walls / flip / NDF / FEP plus the previously discarded fields
    (`rango`, `ratio`, `indicadores`, `resumen_estructura`, top gamma bars) so
    the window gets full value out of every MCP call without extra polls.
    """
    if not isinstance(raw, dict):
        return {"available": False, "symbol": symbol.upper()}
    niv = raw.get("niveles") or {}
    gam = raw.get("gamma") or {}
    mgl = gam.get("max_gamma_levels") or {}
    est = raw.get("estructura") or {}
    rango = raw.get("rango") or {}
    ratio = raw.get("ratio") or {}
    ind = raw.get("indicadores") or {}
    resumen = raw.get("resumen_estructura") or {}
    c0 = _num_or_none(est.get("net_call_premium_0dte"))
    p0 = _num_or_none(est.get("net_put_premium_0dte"))
    # `ndf` comes in MILLIONS here but the stream (and the UI formatter) use raw
    # dollars — verified: MCP 825.33 vs stream 826,886,386. fep is a price and
    # the premium splits are already raw dollars, so only ndf is scaled.
    ndf_m = _num_or_none(est.get("ndf"))
    top_pos, top_neg = _top_bars(raw)
    return {
        "available": True,
        "symbol": (raw.get("ticker") or symbol).upper(),
        "spot": _num_or_none(raw.get("precio_actual")),
        "call_wall_gamma": _num_or_none(niv.get("call_wall_gamma")),
        "put_wall_gamma": _num_or_none(niv.get("put_wall_gamma")),
        "call_wall": _num_or_none(niv.get("call_wall") or niv.get("call_wall_oi")),
        "put_wall": _num_or_none(niv.get("put_wall") or niv.get("put_wall_oi")),
        "max_pain": _num_or_none(niv.get("max_pain")),
        "flip": _num_or_none(gam.get("gamma_flip")),
        "zero_gamma": _num_or_none(gam.get("zero_gamma")),
        "max_gamma_strike": _num_or_none(gam.get("max_gamma_used") or mgl.get("gross")),
        "ndf": (ndf_m * 1e6) if ndf_m is not None else None,
        "fep": _num_or_none(est.get("fep")),
        "net_call_premium": _num_or_none(est.get("net_call_premium")),
        "net_put_premium": _num_or_none(est.get("net_put_premium")),
        "net_premium_0dte": (c0 + p0) if c0 is not None and p0 is not None else None,
        "pcr_vol": _num_or_none(
            ratio.get("pcr_vol") if ratio.get("pcr_vol") is not None else est.get("pcr_vol")),
        "pcr_oi": _num_or_none(
            ratio.get("pcr_oi") if ratio.get("pcr_oi") is not None else est.get("pcr_oi")),
        "iv_atm_pct": _num_or_none(
            rango.get("iv_atm_pct") if rango.get("iv_atm_pct") is not None
            else est.get("iv_atm_pct")),
        "expected_move": _num_or_none(rango.get("expected_move_abs")),
        "expected_move_pct": _num_or_none(rango.get("expected_move_pct")),
        "range_min": _num_or_none(rango.get("range_min")),
        "range_max": _num_or_none(rango.get("range_max")),
        "acelerador": _num_or_none(
            est.get("acelerador") if est.get("acelerador") is not None
            else raw.get("acelerador")),
        "gamma_dominance_pct": _num_or_none(est.get("gamma_dominance_pct")),
        "sma20": _num_or_none(ind.get("sma20")),
        "atr14": _num_or_none(ind.get("atr14")),
        "rsi14": _num_or_none(ind.get("rsi14")),
        "summary_state": resumen.get("state"),
        "summary_headline": resumen.get("headline_en") or resumen.get("headline"),
        "summary_text": resumen.get("summary_en") or resumen.get("summary"),
        "top_pos_bars": top_pos,
        "top_neg_bars": top_neg,
        "gex_unit": raw.get("gex_unit"),
        "scope": "0DTE",
        "expiration": raw.get("expiration_used") or raw.get("expiration_target"),
        "as_of": raw.get("data_updated_at") or raw.get("server_time"),
    }


def build_intraday_plan(st: dict, spot: float | None = None) -> dict | None:
    """Deterministic intraday plan from one normalized MCP ``intraday_structure``.

    Mirrors the dealer-polarity mechanics of the vendor's Discord posts (axis =
    gamma flip; upside targets = positive gamma / call walls; downside targets =
    negative gamma / put walls; range/EM/PCR/Max Pain/SMA20 as context). Pure,
    zero AI calls, and explicitly labelled advisory/mechanical.
    """
    if not isinstance(st, dict) or not st.get("available"):
        return None
    px = spot if spot is not None else st.get("spot")
    flip = st.get("flip")
    cw_g = st.get("call_wall_gamma")
    pw_g = st.get("put_wall_gamma")
    cw_oi = st.get("call_wall")
    pw_oi = st.get("put_wall")

    # Collect unique candidate levels above / below spot for clear targets.
    res_pool = {k for k in (cw_g, cw_oi, *(b["strike"] for b in st.get("top_pos_bars") or []))
                if k is not None and k != flip}
    sup_pool = {k for k in (pw_g, pw_oi, *(b["strike"] for b in st.get("top_neg_bars") or []))
                if k is not None and k != flip}
    above_all = sorted(k for k in res_pool if px is None or k > px)
    below_all = sorted((k for k in sup_pool if px is None or k < px), reverse=True)
    above = above_all[:3]
    below = below_all[:3]
    # The BEAR trigger is "break/reject < FLIP", so its targets must sit below
    # the flip. Using the spot-relative pool printed levels ABOVE the trigger
    # (SPX 2026-12-17 14:38: flip 7100, spot 7173.9, "bear -> 7170, 7085, 7080"
    # — 7170 is above 7100, so it is not a downside target at all). Filter the
    # FULL pool first: filtering the already-sliced list left only two levels.
    below_flip = ([k for k in below_all if k < flip][:3]
                  if flip is not None else below)

    if px is not None and flip is not None:
        regime = "long gamma (dampening)" if px >= flip else "short gamma (accelerative)"
    else:
        # Say WHY it is missing: the vendor's intraday_structure does not always
        # include gamma_flip (it was absent for all of 2026-12-17), and "unknown"
        # read as a broken panel.
        regime = "no flip sent" if flip is None else "n/a"

    if flip is not None:
        up_s = ", ".join(f"{x:.0f}" for x in above)
        dn_s = ", ".join(f"{x:.0f}" for x in below_flip)
        bull = f"hold > {flip:.2f} flip" + (f" -> {up_s}" if up_s else "")
        bear = f"break/reject < {flip:.2f} flip" + (f" -> {dn_s}" if dn_s else "")
    else:
        bull = f"above {above[0]:.0f}" if above else "—"
        bear = f"below {below[0]:.0f}" if below else "—"

    lo = below[0] if below else pw_g
    hi = above[0] if above else cw_g
    lateral = (f"chop {lo:.0f}–{hi:.0f}" if lo is not None and hi is not None else "—")
    if st.get("sma20") is not None:
        lateral += f" (SMA20 {st['sma20']:.1f})"

    return {
        "regime": regime,
        "axis": flip,
        "spot": px,
        "max_pain": st.get("max_pain"),
        "expected_move": st.get("expected_move"),
        "expected_move_pct": st.get("expected_move_pct"),
        "range_min": st.get("range_min"),
        "range_max": st.get("range_max"),
        "pcr_vol": st.get("pcr_vol"),
        "pcr_oi": st.get("pcr_oi"),
        "iv_atm_pct": st.get("iv_atm_pct"),
        "call_wall_oi": cw_oi,
        "put_wall_oi": pw_oi,
        "above": above,
        "below": below,
        "bull": bull,
        "bear": bear,
        "lateral": lateral,
        "headline": st.get("summary_headline"),
        "summary": st.get("summary_text"),
        "expiration": st.get("expiration"),
        "as_of": st.get("as_of"),
    }


def fetch_structure(api_key: str, symbol: str, url: str | None = None,
                    timeout: float = 30.0) -> dict:
    """Real-time structure for one ticker via the vendor MCP tool."""
    raw = get_client(api_key, url=url or DEFAULT_URL, timeout=timeout).call_tool(
        "intraday_structure", {"ticker": symbol.lower()})
    return normalize_structure(raw, symbol)


def _connect(db) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS calendar_events("
        "name TEXT, date TEXT, time TEXT, impact TEXT, actual TEXT, "
        "forecast TEXT, previous TEXT, source TEXT, updated_at TEXT, "
        "PRIMARY KEY(name, date))")
    return conn


def save_events(events: list[dict], db=DEFAULT_DB) -> int:
    """Upsert by (name, date) so actuals fill in and past weeks are retained."""
    if not events:
        return 0
    os.makedirs(os.path.dirname(str(db)) or ".", exist_ok=True)
    conn = _connect(db)
    now = datetime.now(ET).isoformat(timespec="seconds")
    n = 0
    with conn:
        for e in events:
            conn.execute(
                "INSERT INTO calendar_events(name,date,time,impact,actual,forecast,"
                "previous,source,updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(name,date) DO UPDATE SET "
                "time=excluded.time, impact=excluded.impact, actual=excluded.actual, "
                "forecast=excluded.forecast, previous=excluded.previous, "
                "updated_at=excluded.updated_at",
                (e["name"], e["date"], e.get("time", ""), e.get("impact", ""),
                 e.get("actual", ""), e.get("forecast", ""), e.get("previous", ""),
                 e.get("source", "gexfocus-mcp"), now))
            n += 1
    conn.close()
    return n


def load_events(db=DEFAULT_DB, *, start: str | None = None,
                end: str | None = None) -> list[dict]:
    if not Path(db).exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        q = "SELECT * FROM calendar_events"
        args: list = []
        if start and end:
            q += " WHERE date >= ? AND date <= ?"
            args = [start, end]
        q += " ORDER BY date, time"
        rows = conn.execute(q, args).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    return [{"name": r["name"], "date": r["date"], "time": r["time"],
             "impact": r["impact"], "actual": r["actual"],
             "forecast": r["forecast"], "previous": r["previous"],
             "source": r["source"]} for r in rows]


if __name__ == "__main__":  # pragma: no cover - manual key check / dump
    import argparse

    from src.config import settings

    ap = argparse.ArgumentParser(description="GEXfocus MCP macro calendar")
    ap.add_argument("--dump", action="store_true", help="print the raw us_macro JSON keys")
    ap.add_argument("--fetch", action="store_true", help="fetch and store the calendar")
    a = ap.parse_args()
    key = os.environ.get("GEXFOCUS_MCP_API_KEY") or getattr(settings, "gexfocus_mcp_api_key", "")
    if not key:
        raise SystemExit("set GEXFOCUS_MCP_API_KEY (or settings.gexfocus_mcp_api_key)")
    if a.dump:
        raw = fetch_us_macro(key)
        print(json.dumps(raw, indent=2)[:4000])
    if a.fetch:
        evs = fetch_calendar(key)
        print(f"fetched {len(evs)} events; stored {save_events(evs)}")
        for e in evs[:10]:
            print(" ", e["date"], e["time"], e["impact"], e["name"],
                  "| f", e["forecast"], "p", e["previous"], "a", e["actual"])
