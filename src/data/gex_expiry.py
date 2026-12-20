"""Expiry-specific GEX normalization and descriptive, scope-aware comparisons."""

from datetime import date, timedelta

from src.data.gexfocus import ET, number, timestamp


def normalize_expiry_map(payload, symbol):
    if not isinstance(payload, dict) or str(payload.get("ticker", "")).upper() != symbol.upper():
        raise ValueError("Expiry map ticker/envelope mismatch")
    source = timestamp(payload.get("ts_iso")) or timestamp(payload.get("ts"))
    if source is None:
        raise ValueError("Expiry map needs an explicit source timestamp")
    expirations = payload.get("expirations")
    strikes = payload.get("strikes")
    matrix = payload.get("matrix")
    if not isinstance(expirations, list) or not expirations or not isinstance(strikes, list):
        raise ValueError("Missing expiry/strike axes")
    if not strikes:
        raise ValueError("Empty strikes")
    for expiry in expirations:
        if not isinstance(expiry, str) or date.fromisoformat(expiry).isoformat() != expiry:
            raise ValueError("Invalid expiry date")
    if len(set(expirations)) != len(expirations):
        raise ValueError("Duplicate expirations")
    parsed_strikes = [number(s) for s in strikes]
    if (any(s is None or s <= 0 for s in parsed_strikes)
            or len(set(parsed_strikes)) != len(parsed_strikes)):
        raise ValueError("Invalid/duplicate strikes")
    if not isinstance(matrix, list) or len(matrix) != len(strikes):
        raise ValueError("Matrix strike dimension mismatch")
    parsed = []
    for row in matrix:
        if not isinstance(row, list) or len(row) != len(expirations):
            raise ValueError("Matrix expiry dimension mismatch")
        values = [None if value is None else number(value) for value in row]
        if any(value is not None and parsed_value is None
               for value, parsed_value in zip(row, values, strict=True)):
            raise ValueError("Nonfinite/invalid GEX cell")
        parsed.append(values)
    spot = number(payload.get("spot"))
    if spot is None or spot <= 0:
        raise ValueError("Invalid expiry-map spot")
    return {"symbol": symbol.upper(), "source_ts": source.isoformat(),
            "spot": spot, "unit": payload.get("gex_unit") or "unverified vendor units",
            "expirations": expirations, "strikes": parsed_strikes, "matrix": parsed}


def week_start(day):
    day = date.fromisoformat(day) if isinstance(day, str) else day
    return (day-timedelta(days=day.weekday())).isoformat()


def snapshot_day(frame):
    return timestamp(frame["source_ts"]).astimezone(ET).date().isoformat()


def scope_expiries(frame, scope):
    """0DTE and week are relative to the viewed source session, never today's clock."""
    day = snapshot_day(frame)
    monday = date.fromisoformat(week_start(day))
    friday = monday+timedelta(days=4)
    if scope == "0DTE":
        return [e for e in frame["expirations"] if e == day]
    if scope == "Week sum":
        return [e for e in frame["expirations"] if monday <= date.fromisoformat(e) <= friday]
    return [scope] if scope in frame["expirations"] else []


def front_week_expiry(frame):
    values = scope_expiries(frame, "Week sum")
    # Last supplied expiry of this week; no invented Friday/holiday expiry.
    return max(values) if values else None


def ladder(frame, scope):
    columns = [frame["expirations"].index(e) for e in scope_expiries(frame, scope)]
    if not columns:
        return []
    result = []
    for strike, row in zip(frame["strikes"], frame["matrix"], strict=True):
        values = [row[i] for i in columns]
        # A missing cell does not turn into zero or a partial total.
        total = sum(values) if all(v is not None for v in values) else None
        result.append({"strike": strike, "total": total})
    return result


def summary(frame, scope):
    rows = ladder(frame, scope)
    if not rows or any(b["total"] is None for b in rows):
        return {"net": None, "positive": None, "negative": None, "complete": False}
    values = [b["total"] for b in rows]
    return {"net": sum(values), "positive": sum(v for v in values if v > 0),
            "negative": sum(v for v in values if v < 0), "complete": True}


def reconcile(frame, aggregate):
    """Diagnostic only: clocks, expiry coverage and aggregate units may differ."""
    stamp = timestamp((aggregate or {}).get("timestamp"))
    age_gap = abs((timestamp(frame["source_ts"])-stamp).total_seconds()) if stamp else None
    rows = {number(b["strike"]): number(b["total"]) for b in (aggregate or {}).get("bars", [])
            if number(b.get("strike")) is not None and number(b.get("total")) is not None}
    pairs = zip(frame["strikes"], frame["matrix"], strict=True)
    shared = [(row, rows[strike]) for strike, row in pairs
              if strike in rows and all(v is not None for v in row)]
    matrix_total = sum(sum(row) for row, _ in shared) if shared else None
    aggregate_total = sum(value for _, value in shared) if shared else None
    difference = matrix_total-aggregate_total if shared else None
    return {"state": "diagnostic_only_scope_units_unverified", "shared_strikes": len(shared),
            "matrix_expiry_count": len(frame["expirations"]),
            "aggregate_source_ts": stamp.isoformat() if stamp else None,
            "clock_gap_seconds": age_gap, "matrix_shared_total": matrix_total,
            "aggregate_shared_total": aggregate_total, "difference": difference,
            "note": "No forced parity: returned expiries/strikes, timestamps and units can differ"}
