"""Long single-leg option journal projections from cumulative order snapshots.

US history supplies order-average prices and last/completion fill timestamps,
not individual execution lots. FIFO is explicit; unsupported records are retained.
"""

from collections import defaultdict, deque
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def number(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError("nonfinite")
        return result
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("invalid numeric broker field") from None


def timestamp(order):
    if order.get("filled_time_at"):
        result = datetime.fromisoformat(order["filled_time_at"].replace("Z", "+00:00"))
    elif order.get("filled_time"):
        result = datetime.fromtimestamp(float(number(order["filled_time"])/1000), UTC)
    else:
        raise ValueError("fill timestamp unavailable (placement time is not a fill)")
    if result.tzinfo is None:
        raise ValueError("fill timestamp has no timezone")
    return result.astimezone(UTC)


def normalize(record):
    o = record["order"]
    qty = number(o.get("filled_quantity") or 0)
    if qty == 0:
        return None
    if qty < 0 or qty != int(qty):
        raise ValueError("unsupported filled quantity")
    legs = o.get("legs") or []
    if (o.get("instrument_type") != "OPTION" or len(legs) != 1
            or o.get("option_strategy", "SINGLE") != "SINGLE"):
        raise ValueError("only long single-leg options are supported")
    leg = legs[0]
    direction = str(leg.get("option_type", "")).upper()
    if direction not in ("CALL", "PUT"):
        raise ValueError("option direction unavailable")
    expiry = datetime.strptime(leg["option_expire_date"], "%Y-%m-%d").date().isoformat()
    strike = number(leg["strike_price"])
    price = number(o["filled_price"])
    multiplier = number(leg.get("option_contract_multiplier"))
    if strike <= 0 or price < 0 or multiplier != 100:
        raise ValueError("invalid price/strike or nonstandard option multiplier")
    side = o.get("side", "").upper()
    intent = o.get("position_intent", "").upper()
    if side not in ("BUY", "SELL") or "SHORT" in intent:
        raise ValueError("short/unknown order direction requires manual review")
    if (side == "SELL" and "OPEN" in intent) or (side == "BUY" and "CLOSE" in intent):
        raise ValueError("short option activity requires manual review")
    symbol = o.get("symbol", "").upper()
    if not symbol:
        raise ValueError("underlying symbol unavailable")
    # Webull leg.id is an ORDER-leg identity, not a contract/instrument identity.
    # Include deliverables/category to avoid merging adjusted contracts.
    contract = (symbol, expiry, str(strike.normalize()), direction, str(multiplier),
                str(leg.get("option_category", "")),
                str(leg.get("option_contract_deliverable", "")))
    return {"id": str(o.get("order_id") or o["client_order_id"]), "symbol": symbol,
            "expiry": expiry, "strike": float(strike), "direction": direction,
            "quantity": int(qty), "price": price, "at": timestamp(o), "side": side,
            "contract": contract, "status": o.get("status", ""),
            "order_type": o.get("order_type", ""),
            "terminal": o.get("status") in {"FILLED", "CANCELLED", "CANCELED", "EXPIRED",
                                             "FAILED", "REJECTED"}}


def project(records):
    """One stable entry per BUY order; weighted exits allocated FIFO. No short P&L."""
    fills, result = [], {}
    for record in records:
        o = record["order"]
        identity = str(o.get("order_id") or o["client_order_id"])
        try:
            fill = normalize(record)
            if fill:
                fills.append(fill)
        except (ValueError, KeyError, TypeError, OverflowError):
            result["issue:"+identity] = {"state": "unsupported", "symbol": o.get("symbol", ""),
                                         "flags": ["Unsupported/incomplete filled order; "
                                                   "inspect broker details"],
                                         "order_ids": [identity]}
    fills.sort(key=lambda f: (f["at"], f["id"]))
    queues = defaultdict(deque)
    for f in fills:
        if f["side"] == "BUY":
            base = {k: f[k] for k in ("symbol", "direction", "expiry", "strike", "quantity")}
            base.update(state="open", entry_price=float(f["price"]),
                        entry_at=f["at"].isoformat(),
                        entry_time=f["at"].astimezone(ET).strftime("%H:%M:%S"),
                        date=f["at"].astimezone(ET).date().isoformat(), exit_time="", exit_price=0.,
                        flags=["FIFO; order-average prices and last/completion fill times "
                               "(not execution tape)"],
                        order_ids=[f["id"]], exits=[], remaining=f["quantity"],
                        provisional=not f["terminal"])
            if not f["terminal"]:
                base["flags"].append("Entry order still active; cumulative fills may change")
            result["buy:"+f["id"]] = base
            queues[f["contract"]].append((f, base))
            continue
        remaining = f["quantity"]
        while remaining and queues[f["contract"]]:
            opening, base = queues[f["contract"]][0]
            qty = min(remaining, base["remaining"])
            base["exits"].append({"order_id": f["id"], "quantity": qty,
                                  "price": float(f["price"]), "at": f["at"].isoformat()})
            base["order_ids"].append(f["id"])
            base["provisional"] = base["provisional"] or not f["terminal"]
            base["remaining"] -= qty
            remaining -= qty
            if base["remaining"] == 0:
                cost = sum(number(e["price"])*e["quantity"] for e in base["exits"])
                base.update(exit_price=float(cost/base["quantity"]),
                            exit_at=f["at"].isoformat(),
                            exit_time=f["at"].astimezone(ET).strftime("%H:%M:%S"),
                            state="provisional" if base["provisional"] else "complete")
                queues[f["contract"]].popleft()
            if len(queues[f["contract"]]) > 1:
                base["flags"].append("Overlapping entry orders allocated FIFO; "
                                     "grouping needs review")
        if remaining:
            result["sell:"+f["id"]] = {"state": "unmatched", "symbol": f["symbol"],
                                       "direction": f["direction"], "expiry": f["expiry"],
                                       "strike": f["strike"], "quantity": remaining,
                                       "date": f["at"].astimezone(ET).date().isoformat(),
                                       "order_ids": [f["id"]],
                                       "flags": ["Exit has no imported opening lot; "
                                                 "widen sync range or review manually"]}
    return result
