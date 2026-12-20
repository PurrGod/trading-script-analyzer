"""Descriptive GEX display context, never a directional entry policy."""

import math


def finite(value):
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def usable_ladder(state):
    return [b for b in state.get("ladder") or [] if isinstance(b, dict)
            and finite(b.get("strike")) and finite(b.get("total"))]


def snapshot_key(state):
    """Ignore relay heartbeats, but invalidate AI on any change to its numeric inputs."""
    return (state.get("price"), state.get("flip"), state.get("net_gex"), state.get("ndf"),
            state.get("regime"), state.get("shape_regime"),
            state.get("stale"), state.get("flow_stale"), state.get("ladder_stale"),
            state.get("ladder_as_of"),
            tuple(sorted((b["strike"], b["total"]) for b in usable_ladder(state))))


def read_lines(state, *, changes=None, change5=None, flip_span=None, details=False,
               compact=False):
    """Local concentrations and aggregate exposure are deliberately separate scopes.

    ``compact`` keeps only what a trader acts on: staleness warnings, the
    aggregate net, and the nearest significant positive obstacle above/below.
    The mechanism/disclaimer lines (DIRECTION, LOCAL counts, NEGATIVE/POSITIVE
    hedging notes, VENDOR FLIP) stay in the full read for the Tk dashboard.
    """
    lines = [] if compact else [
        "DIRECTION   Price decides; neither net nor local GEX is a buy/sell signal."]
    if state.get("stale", True):
        lines.insert(0, "STALE       Aggregate unavailable/stale — exposure context only")
    if state.get("ladder_stale", True):
        lines.insert(0, "STRIKE MAP  Stale/unknown age — levels may be outdated")
    net = state.get("net_gex")
    if finite(net):
        lines.append(f"AGGREGATE   {net:+.2f}bn vendor units; separate from local concentrations")
    price = state.get("price")
    ladder = usable_ladder(state)
    if finite(price) and ladder:
        near = [b for b in ladder if abs(b["strike"] - price) <= 5]
        pos = [b["total"] for b in near if b["total"] > 0]
        neg = [b["total"] for b in near if b["total"] < 0]
        if not compact:
            lines.append(f"LOCAL ±5    {len(pos)} positive / {len(neg)} negative strikes; "
                         f"{sum(pos)/1e9:+.2f} / {sum(neg)/1e9:+.2f}bn "
                         "— counts do not prove pinning")
        # Same significance floor as entry geometry, before choosing proximity.
        # This is a display convention, not a validated universal wall threshold.
        for above, label in ((True, "POS ABOVE"), (False, "POS BELOW")):
            rows = [b for b in ladder if b["total"] >= 1e9
                    and (b["strike"] > price if above else b["strike"] < price)]
            if rows:
                b = min(rows, key=lambda b: abs(b["strike"] - price))
                delta = (changes or {}).get(b["strike"])
                delta_text = f" · Δ update {delta/1e6:+,.0f}M" if finite(delta) else ""
                lines.append(f"{label:<12}{b['strike']:.2f} {b['total']/1e6:+,.0f}M "
                             f"({b['strike']-price:+.2f} pts){delta_text} "
                             "— potential obstacle, not guaranteed")
            else:
                lines.append(f"{label:<12}No >=1bn in supplied ladder; not proof of open space")
        if not compact:
            lines.append("NEGATIVE    Possible amplification UP or DOWN if short-gamma hedging "
                         "dominates; not sell pressure")
            lines.append("POSITIVE    Possible damping if long-gamma hedging dominates; "
                         "not automatic support or a target")
        if details:
            for label, rows, choose in (("MAX POS", [b for b in ladder if b["total"] > 0], max),
                                        ("MAX NEG", [b for b in ladder if b["total"] < 0], min)):
                if rows:
                    b = choose(rows, key=lambda b: b["total"])
                    lines.append(f"{label:<12}{b['strike']:.2f} {b['total']/1e6:+,.0f}M "
                                 "— concentration, not gravity")
            changes5 = [(s, d) for s, d in (change5 or {}).items() if finite(d)]
            if changes5:
                s, d = max(changes5, key=lambda pair: abs(pair[1]))
                lines.append(f"LARGEST Δ5m {s:.2f} {d/1e6:+,.0f}M "
                             "— exposure change, not proof of buying/closing")
    flip = state.get("flip")
    if finite(flip) and not compact:
        moving = (f"; span {flip_span:.2f} pts in 5m" if finite(flip_span) else "")
        lines.append(f"VENDOR FLIP {flip:.2f}{moving} "
                     "— portfolio estimate, not a strike-color boundary or entry trigger")
    if details:
        ndf = state.get("ndf")
        if finite(ndf):
            status = "stale" if state.get("flow_stale", True) else "advisory"
            lines.append(f"NDF         {ndf/1e6:+,.0f}M ({status}) "
                         "— accumulated options delta flow, not equity buying/selling")
    return lines
