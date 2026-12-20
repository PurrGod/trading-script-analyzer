"""Swing positioning data: expiry catalog + gamma/delta exposure by strike.

Two sources, both vendor data:

* Local ``expiry_maps`` (``mapa_gamma`` snapshots in ``data/gex_weekly.sqlite``):
  the nearest ~5 expiries, spot, and the Gamma/Vanna/Charm matrices.  Used for
  the expiry list seed and as a fallback when the swing endpoint is down.
* Vendor ``GET /trading/swing/gex/{ticker}?dte=N``: per-expiry
  ``gamma_bars`` (calls / puts / total / gross per strike), ``delta_bars``
  (calls / puts / total per strike), walls / max pain / zero-gamma / expected
  move / ratios for ANY expiry.  Farther expiries (next week, the week after,
  monthlies) are discovered by stepping ``dte`` and following the returned
  ``expiration_used`` until the horizon is covered.

Exposure conventions from the vendor swing payload (verified 2026-12-18):
  gamma_bars: calls > 0, puts < 0, total = calls + puts  (dollar gamma)
  delta_bars: calls > 0, puts > 0 (magnitudes), total = calls - puts

Everything is cached briefly per (symbol, expiry) and discovery per
(symbol, ET date), so a dashboard refresh does not re-enumerate expiries.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ET = ZoneInfo("America/New_York")
DEFAULT_HORIZON_DAYS = 21
MAX_HORIZON_DAYS = 60

# Chart/payload data is re-pulled after this many seconds (swing updates ~1/min).
EXPIRY_DATA_TTL = 25.0
# Chip summaries (net GEX per expiry) tolerate slightly older data.
EXPIRY_META_TTL = 240.0
# Expiry discovery is stable for the day, but refresh occasionally for roll.
DISCOVERY_TTL = 1800.0

_LOCK = threading.RLock()
_DATA_CACHE: dict[tuple[str, str], dict] = {}     # (sym, expiry) -> {at, data}
_META_CACHE: dict[tuple[str, str], dict] = {}     # (sym, expiry) -> {at, summary}
_DISCOVERY: dict[tuple[str, str], dict] = {}      # (sym, today) -> {at, dates, started}


def _now_et(today: date | None = None) -> date:
    return today or datetime.now(ET).date()


def _vendor_ref_date() -> date:
    """Reference date the vendor uses to resolve ``dte``.

    Verified 2026-12-18: BEFORE 19:00 ET (23:38 UTC) dte=3 selected 2026-12-21
    from Friday 12-18; AFTER 19:00 ET (00:02 UTC Sat) the SAME dte=3 selected
    2026-12-22, and dte=2 selected 12-21.  The vendor computes calendar days to
    expiry from the current UTC date (18:00-19:00 ET depending on DST), not
    from the ET trading date — so using the ET date here made every expiry
    request after 19:00 ET resolve to the day AFTER the requested expiry.
    """
    return datetime.now(UTC).date()


def _cfg():
    from src.config import settings

    return (settings.gexfocus_base_url.rstrip("/"),
            settings.gexfocus_api_key,
            settings.gexfocus_weekly_cache)


def _num(v) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


# ── local mapa_gamma matrix (nearest expiries + spot) ─────────────────────

def latest_matrix(db_path, symbol: str) -> dict | None:
    """Latest stored mapa_gamma snapshot -> {source_ts, spot, expiries:[{date, net_gex}]}."""
    try:
        p = Path(db_path)
        if not p.exists():
            return None
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT source_ts, normalized FROM expiry_maps WHERE symbol=? "
            "ORDER BY observed_at DESC LIMIT 1", (symbol.upper(),)).fetchone()
        conn.close()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        n = json.loads(row["normalized"])
    except (TypeError, ValueError):
        return None
    exps = n.get("expirations") or []
    strikes = n.get("strikes") or []
    matrix = n.get("matrix") or []
    per = []
    for j, exp in enumerate(exps):
        total = 0.0
        for i in range(min(len(strikes), len(matrix))):
            row_i = matrix[i]
            if j < len(row_i) and isinstance(row_i[j], int | float):
                total += float(row_i[j])
        per.append({"date": exp, "net_gex": total})
    return {"source_ts": row["source_ts"], "spot": n.get("spot"), "expiries": per}


# ── vendor swing/gex shape ────────────────────────────────────────────────

def _shape_swing(payload: dict, expiry: str, dte: int) -> dict:
    """Normalize one /trading/swing/gex response for a selected expiry."""
    gamma_bars = []
    for b in payload.get("gamma_bars") or []:
        s, t = b.get("strike"), b.get("total")
        if not isinstance(s, int | float) or not isinstance(t, int | float):
            continue
        calls, puts = _num(b.get("calls")), _num(b.get("puts"))
        if calls == 0 and puts == 0 and t == 0:
            continue
        gamma_bars.append({"strike": float(s), "calls": calls, "puts": puts,
                           "total": float(t), "gross": _num(b.get("gross"))})
    delta_bars = []
    for b in payload.get("delta_bars") or []:
        s, t = b.get("strike"), b.get("total")
        if not isinstance(s, int | float) or not isinstance(t, int | float):
            continue
        calls, puts = _num(b.get("calls")), _num(b.get("puts"))
        if calls == 0 and puts == 0 and t == 0:
            continue
        delta_bars.append({"strike": float(s), "calls": calls, "puts": puts,
                           "total": float(t)})
    gamma_bars.sort(key=lambda x: x["strike"])
    delta_bars.sort(key=lambda x: x["strike"])

    call_gex = sum(b["calls"] for b in gamma_bars)
    put_gex = sum(b["puts"] for b in gamma_bars)
    net_gex = sum(b["total"] for b in gamma_bars)
    call_delta = sum(b["calls"] for b in delta_bars)
    put_delta = sum(b["puts"] for b in delta_bars)
    net_delta = sum(b["total"] for b in delta_bars)
    delta_obj = payload.get("delta") or {}
    if isinstance(delta_obj.get("net_total"), int | float):
        net_delta = float(delta_obj["net_total"])
    gamma_obj = payload.get("gamma") or {}
    levels = payload.get("levels") or {}
    return {
        "date": expiry,
        "dte": dte,
        "available": True,
        "expiration_target": payload.get("expiration_target"),
        "expiration_used": payload.get("expiration_used"),
        "warning_message": payload.get("warning_message"),
        "spot": payload.get("current_price"),
        "timestamp": payload.get("timestamp"),
        "unit": payload.get("gex_unit"),
        "net_gex": net_gex,
        "call_gex": call_gex,
        "put_gex": put_gex,
        "net_delta": net_delta,
        "call_delta": call_delta,
        "put_delta": put_delta,
        "max_gamma_strike": gamma_obj.get("max_gamma_used"),
        "gamma_levels": gamma_obj,
        "levels": levels,
        "expected_move": payload.get("expected_move") or {},
        "ratios": payload.get("ratios") or {},
        "metrics": {k: v for k, v in (payload.get("metrics") or {}).items()
                    if k in ("option_volume", "option_volume_eod",
                             "option_stock_ratio", "stock_volume_eod")},
        "gamma_bars": gamma_bars,
        "delta_bars": delta_bars,
    }


def _swing_get(symbol: str, dte: int, base: str, key: str) -> dict | None:
    """One vendor swing/gex call. Returns payload dict or None on failure."""
    if not key:
        return None
    try:
        r = httpx.get(f"{base}/trading/swing/gex/{symbol.lower()}",
                      params={"dte": int(dte)},
                      headers={"x-api-key": key}, timeout=20)
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except ValueError:
        return None


def _summary_of(data: dict) -> dict:
    """Compact per-expiry chip/table summary (no bars)."""
    return {k: data.get(k) for k in (
        "date", "dte", "available", "expiration_used", "warning_message",
        "net_gex", "call_gex", "put_gex", "net_delta", "call_delta", "put_delta",
        "max_gamma_strike", "gamma_levels", "levels", "expected_move",
        "ratios", "timestamp", "spot", "unit")}


def fetch_expiry_data(symbol: str, expiry: str, *, today: date | None = None,
                      base_url: str | None = None, api_key: str | None = None,
                      force: bool = False, ref_date: date | None = None) -> dict:
    """Gamma/delta exposure bars + levels for ONE expiry (cached briefly).

    The ``dte`` sent to the vendor is calendar days from ``ref_date`` (the
    vendor's UTC-clock reference date, see :func:`_vendor_ref_date`); the
    ``dte`` returned to the UI is days from the ET trading date.
    """
    sym = symbol.upper()
    today = _now_et(today)
    ref = ref_date or _vendor_ref_date()
    if base_url is None or api_key is None:
        base, key, _db = _cfg()
        base_url = base_url or base
        api_key = api_key if api_key is not None else key
    try:
        ed = date.fromisoformat(expiry)
    except ValueError:
        return {"date": expiry, "available": False, "reason": "invalid expiry date",
                "gamma_bars": [], "delta_bars": []}
    dte_display = (ed - today).days
    if dte_display < 0:
        return {"date": expiry, "dte": dte_display, "available": False,
                "reason": "expiry is in the past", "gamma_bars": [], "delta_bars": []}
    if not force:
        with _LOCK:
            hit = _DATA_CACHE.get((sym, expiry))
        if hit and time.monotonic() - hit["at"] < EXPIRY_DATA_TTL:
            return hit["data"]
    dte_req = (ed - ref).days
    if dte_req < 0:
        return {"date": expiry, "dte": dte_display, "available": False,
                "reason": "expiry before vendor dte reference date",
                "gamma_bars": [], "delta_bars": []}
    payload = _swing_get(sym, dte_req, base_url, api_key)
    if payload is None:
        return {"date": expiry, "dte": dte_display, "available": False,
                "reason": "vendor swing/gex unavailable",
                "gamma_bars": [], "delta_bars": []}
    data = _shape_swing(payload, expiry, dte_display)
    used = data.get("expiration_used")
    if used and used != expiry:
        # Safeguard: if the vendor's reference date rolled between our date
        # calculation and the request (23:59:59 UTC), try one step toward the
        # requested expiry.
        try:
            used_d = date.fromisoformat(used)
        except ValueError:
            used_d = None
        if used_d is not None:
            step = -1 if used_d > ed else 1
            for adj in (step, 2 * step):
                dte_try = dte_req + adj
                if dte_try < 0:
                    continue
                p2 = _swing_get(sym, dte_try, base_url, api_key)
                if p2 is None:
                    continue
                d2 = _shape_swing(p2, expiry, dte_display)
                if d2.get("expiration_used") == expiry:
                    data = d2
                    break
        if data.get("expiration_used") != expiry:
            data["available"] = False
            data["reason"] = f"vendor returned {data.get('expiration_used')}, not {expiry}"
    with _LOCK:
        _DATA_CACHE[(sym, expiry)] = {"at": time.monotonic(), "data": data}
        if data.get("available"):
            _META_CACHE[(sym, expiry)] = {"at": time.monotonic(),
                                          "summary": _summary_of(data)}
    return data


# ── expiry discovery (matrix seed + swing dte walk) ───────────────────────

def _live_expiry(expiry: str, today: date, now_et: datetime) -> bool:
    """Exclude already-expired expiries (today's expiry dies at 16:00 ET)."""
    try:
        ed = date.fromisoformat(expiry)
    except ValueError:
        return False
    if ed < today:
        return False
    if ed == today and now_et.hour * 60 + now_et.minute >= 16 * 60:
        return False
    return True


def _discover(symbol: str, today: date, matrix_dates: list[str], horizon_days: int,
              base: str, key: str, ref_date: date | None = None) -> list[str]:
    """All expiry dates from matrix_dates out to today+horizon via swing dte steps.

    Vendor ``dte`` is calendar days from the vendor's UTC reference date (see
    :func:`_vendor_ref_date`) and returns the FIRST expiry on/after ref+dte
    (``expiration_used``).  We start one day past the last known expiry and
    follow expiration_used until the horizon, so only real expiries cost a
    request.  Cached per (symbol, ET date).
    """
    ref = ref_date or _vendor_ref_date()
    horizon = today + timedelta(days=max(0, min(int(horizon_days), MAX_HORIZON_DAYS)))
    ck = (symbol.upper(), today.isoformat())
    with _LOCK:
        cached = _DISCOVERY.get(ck)
    known = set(matrix_dates)
    if cached and time.monotonic() - cached["at"] < DISCOVERY_TTL:
        known |= set(cached["dates"])
    # Only walk when we need dates beyond the last known expiry.
    dates = sorted(d for d in known)
    last = date.fromisoformat(dates[-1]) if dates else None
    if last is not None and last < ref:
        # Every known expiry is behind the vendor's UTC reference date.
        last = None
    if last is not None and last >= horizon:
        with _LOCK:
            _DISCOVERY[ck] = {"at": time.monotonic(), "dates": dates}
        return dates
    if last is None:
        # No usable matrix seed: ask dte=0 first to find the nearest expiry.
        payload = _swing_get(symbol, 0, base, key)
        if not payload:
            return dates
        used = payload.get("expiration_used") or payload.get("expiration_target")
        if not used:
            return dates
        last = date.fromisoformat(used)
        dates = sorted(set(dates) | {used})
        kick = _shape_swing(payload, used, (last - today).days)
        with _LOCK:
            _DATA_CACHE[(symbol.upper(), used)] = {"at": time.monotonic(), "data": kick}
            _META_CACHE[(symbol.upper(), used)] = {"at": time.monotonic(),
                                                   "summary": _summary_of(kick)}
    for _ in range(64):
        if last >= horizon:
            break
        dte = (last - ref).days + 1
        if dte < 0:
            dte = 0
        if dte > 365:
            break
        payload = _swing_get(symbol, dte, base, key)
        if payload is None:
            break
        used = payload.get("expiration_used") or payload.get("expiration_target")
        if not used:
            break
        try:
            used_date = date.fromisoformat(used)
        except ValueError:
            break
        if used_date <= last:
            break                    # vendor returned the same expiry: stop
        if used not in dates:
            dates.append(used)
            dates.sort()
        last = used_date
        shaped = _shape_swing(payload, used, (used_date - today).days)
        with _LOCK:
            _DATA_CACHE[(symbol.upper(), used)] = {"at": time.monotonic(),
                                                    "data": shaped}
            _META_CACHE[(symbol.upper(), used)] = {"at": time.monotonic(),
                                                   "summary": _summary_of(shaped)}
    with _LOCK:
        _DISCOVERY[ck] = {"at": time.monotonic(), "dates": dates}
    return dates


def expiry_catalog(symbol: str, *, horizon_days: int = DEFAULT_HORIZON_DAYS,
                   today: date | None = None, db_path=None, base_url: str | None = None,
                   api_key: str | None = None, ref_date: date | None = None) -> dict:
    """Expiries for a symbol with per-expiry net GEX / delta (chip summaries).

    Matrix-covered expiries are refreshed from swing/gex so the chip values are
    on the SAME measure (vendor swing scope) as the charts; if swing is
    unavailable the matrix net is kept as a fallback (source="matrix").
    """
    sym = symbol.upper()
    now_et = datetime.now(ET)
    today = today or now_et.date()
    ref = ref_date or _vendor_ref_date()
    base, key, db = _cfg()
    base_url = base_url if base_url is not None else base
    api_key = api_key if api_key is not None else key
    db_path = db_path if db_path is not None else db
    m = latest_matrix(db_path, sym) or {}
    matrix_dates = [e["date"] for e in m.get("expiries") or [] if e.get("date")]
    matrix_net = {e["date"]: e.get("net_gex") for e in m.get("expiries") or []}

    dates = _discover(sym, today, matrix_dates, horizon_days, base_url, api_key,
                      ref_date=ref)
    # include matrix dates that are still live even if discovery stopped early
    for d in matrix_dates:
        if d not in dates:
            dates.append(d)
    dates = sorted(d for d in dates if _live_expiry(d, today, now_et))

    entries: list[dict] = []
    need_fetch: list[str] = []
    with _LOCK:
        for d in dates:
            hit = _META_CACHE.get((sym, d))
            if hit and time.monotonic() - hit["at"] < EXPIRY_META_TTL:
                entries.append({**hit["summary"], "source": "swing"})
            else:
                need_fetch.append(d)
    # Fetch stale/missing summaries concurrently (capped).
    if need_fetch:
        with ThreadPoolExecutor(max_workers=min(6, len(need_fetch))) as ex:
            futs = {d: ex.submit(fetch_expiry_data, sym, d, today=today,
                                 base_url=base_url, api_key=api_key,
                                 ref_date=ref) for d in need_fetch}
            for d in need_fetch:
                data = futs[d].result()
                if data.get("available"):
                    entries.append({**_summary_of(data), "source": "swing"})
                elif d in matrix_net:
                    entries.append({
                        "date": d, "dte": (date.fromisoformat(d) - today).days,
                        "available": True, "net_gex": matrix_net[d],
                        "net_delta": None, "source": "matrix",
                        "reason": data.get("reason")})
                else:
                    entries.append({
                        "date": d, "dte": (date.fromisoformat(d) - today).days,
                        "available": False, "net_gex": None, "source": "swing",
                        "reason": data.get("reason") or "unavailable"})
    entries.sort(key=lambda e: e["date"])
    spot = m.get("spot")
    if spot is None:
        spot = next((e.get("spot") for e in entries if e.get("spot") is not None), None)
    return {
        "symbol": sym,
        "today": today.isoformat(),
        "horizon_days": horizon_days,
        "spot": spot,
        "as_of": m.get("source_ts"),
        "expiries": entries,
        "warnings": [] if api_key else ["GEXfocus API key not configured"],
    }


# ── selected-expiries positioning (combined + per-expiry) ─────────────────

def _merge_combined(datas: list[dict]) -> dict:
    gmap: dict[float, dict] = {}
    dmap: dict[float, dict] = {}
    for data in datas:
        for b in data.get("gamma_bars") or []:
            s = float(b["strike"])
            r = gmap.setdefault(s, {"strike": s, "calls": 0.0, "puts": 0.0,
                                    "total": 0.0, "gross": 0.0})
            r["calls"] += _num(b.get("calls"))
            r["puts"] += _num(b.get("puts"))
            r["total"] += _num(b.get("total"))
            r["gross"] += _num(b.get("gross"))
        for b in data.get("delta_bars") or []:
            s = float(b["strike"])
            r = dmap.setdefault(s, {"strike": s, "calls": 0.0, "puts": 0.0,
                                    "total": 0.0})
            r["calls"] += _num(b.get("calls"))
            r["puts"] += _num(b.get("puts"))
            r["total"] += _num(b.get("total"))
    gamma_bars = [gmap[k] for k in sorted(gmap)]
    delta_bars = [dmap[k] for k in sorted(dmap)]

    def _argmax(items, value, absolute=False, most_negative=False):
        best, best_v = None, None
        for b in items:
            v = value(b)
            score = abs(v) if absolute else v
            if most_negative:
                if v < 0 and (best_v is None or v < best_v):
                    best, best_v = b["strike"], v
            elif best_v is None or score > best_v:
                best, best_v = b["strike"], score
        return best

    return {
        "gamma_bars": gamma_bars,
        "delta_bars": delta_bars,
        "net_gex": sum(b["total"] for b in gamma_bars),
        "call_gex": sum(b["calls"] for b in gamma_bars),
        "put_gex": sum(b["puts"] for b in gamma_bars),
        "net_delta": sum(b["total"] for b in delta_bars),
        "call_delta": sum(b["calls"] for b in delta_bars),
        "put_delta": sum(b["puts"] for b in delta_bars),
        "max_gamma_strike": _argmax(gamma_bars, lambda b: b["total"], absolute=True),
        "max_call_gamma_strike": _argmax(gamma_bars, lambda b: b["calls"]),
        "max_put_gamma_strike": _argmax(gamma_bars, lambda b: b["puts"],
                                        most_negative=True),
        "max_delta_strike": _argmax(delta_bars, lambda b: b["total"], absolute=True),
    }


def positioning(symbol: str, expiries: list[str], *, today: date | None = None,
                db_path=None, base_url: str | None = None,
                api_key: str | None = None, ref_date: date | None = None) -> dict:
    """Gamma/delta positioning for a SELECTED set of expiries.

    Per-expiry summaries + a strike-merged combined profile.  Bars keep the
    vendor call/put split: gamma calls > 0 / puts < 0; delta calls/puts are
    magnitudes with net = calls - puts.
    """
    sym = symbol.upper()
    today = _now_et(today)
    ref = ref_date or _vendor_ref_date()
    base, key, db = _cfg()
    base_url = base_url if base_url is not None else base
    api_key = api_key if api_key is not None else key
    db_path = db_path if db_path is not None else db
    seen: list[str] = []
    for raw in expiries or []:
        d = str(raw).strip()
        if not d:
            continue
        try:
            date.fromisoformat(d)
        except ValueError:
            continue
        if d not in seen:
            seen.append(d)
    seen.sort()
    if not seen:
        return {
            "symbol": sym, "selected": [], "per_expiry": [],
            "combined": _merge_combined([]), "spot": None, "as_of": None,
            "error": "no expiries selected",
        }
    with ThreadPoolExecutor(max_workers=min(6, len(seen))) as ex:
        futs = [ex.submit(fetch_expiry_data, sym, d, today=today,
                          base_url=base_url, api_key=api_key, ref_date=ref) for d in seen]
        datas = [f.result() for f in futs]
    good = [d for d in datas if d.get("available")]
    per = [_summary_of(d) if d.get("available") else {
        "date": d.get("date"), "dte": d.get("dte"), "available": False,
        "reason": d.get("reason") or "unavailable"} for d in datas]
    combined = _merge_combined(good)
    spot = next((d.get("spot") for d in good if d.get("spot") is not None), None)
    if spot is None:
        m = latest_matrix(db_path, sym) or {}
        spot = m.get("spot")
    stamps = [d.get("timestamp") for d in good if d.get("timestamp")]
    return {
        "symbol": sym,
        "selected": seen,
        "per_expiry": per,
        "combined": combined,
        "spot": spot,
        "as_of": max(stamps) if stamps else None,
        "nearest_spot": next((d.get("spot") for d in good
                              if d.get("spot") is not None), None),
    }
