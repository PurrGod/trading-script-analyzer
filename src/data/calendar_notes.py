"""Mechanism notes for economic-calendar events — how a release reaches price.

NOT forecasts and NOT trade signals. Each note states the transmission channel
(what the number moves, and through which lever) and which instruments are most
exposed, so the calendar can be read rather than just watched. Direction is
never guaranteed: the reaction to a hot/cool print depends on what was priced in.

Matched by lowercase substring against the event name, most specific first.
"""

from __future__ import annotations

# (substrings, note). First entry whose substring appears in the name wins.
_NOTES: list[tuple[tuple[str, ...], dict]] = [
    (("core cpi", "cpi"), {
        "affects": "QQQ SPY TLT DXY",
        "watch": "core m/m vs forecast (the headline is noisy; the core is "
                 "the Fed's read)",
        "mechanism": "CPI is the headline inflation gauge for the Fed's path. A "
                     "hot print lifts the expected policy rate -> yields up -> "
                     "discount rates up, which squeezes long-duration growth/tech "
                     "(QQQ) hardest; a cool print relieves it. Rate-sensitive "
                     "(TLT) and the dollar (DXY) move first.",
    }),
    (("core ppi", "ppi", "producer price"), {
        "affects": "QQQ SPY TLT",
        "watch": "core m/m vs forecast — pipeline inflation feeds PCE two "
                 "weeks later",
        "mechanism": "Producer prices are upstream of consumer inflation. Hot PPI "
                     "nudges the inflation path up (a lead into PCE), so it trades "
                     "through the same rate-discount channel as CPI — smaller, but "
                     "it can front-run the narrative.",
    }),
    (("core pce", "pce", "personal income", "personal spending"), {
        "affects": "QQQ SPY TLT DXY",
        "watch": "core m/m vs forecast — this is the Fed's preferred "
                 "inflation measure",
        "mechanism": "PCE is the Fed's target inflation series, so it lands "
                     "directly on the policy path: hot -> yields up -> "
                     "duration/tech down; cool -> the reverse. Often the "
                     "quietest-looking print that moves rate expectations most.",
    }),
    (("non-farm", "nonfarm", "employment situation", "nfp"), {
        "affects": "SPY QQQ IWM TLT DXY",
        "watch": "headline change and average hourly earnings vs forecast; read "
                 "the unemployment rate and revisions too",
        "mechanism": "The jobs report is the Fed's other mandate. A strong print "
                     "keeps policy tight -> yields up (pressures QQQ); a weak "
                     "print raises cut odds -> yields down. Payrolls and wages can "
                     "pull opposite ways, so the reaction is rarely one-directional.",
    }),
    (("average hourly earnings",), {
        "affects": "SPY QQQ TLT",
        "watch": "m/m vs forecast — wage growth is sticky inflation",
        "mechanism": "Wages are the stickiest inflation input. Hot earnings imply "
                     "persistent inflation -> higher policy path -> yields up. "
                     "Part of the jobs report, so it usually lands with NFP.",
    }),
    (("unemployment rate",), {
        "affects": "SPY QQQ IWM",
        "watch": "tick vs forecast — a rising rate is the recession flag",
        "mechanism": "The unemployment rate (with participation) is the labor-slack "
                     "read. A rise softens the growth story but also lifts cut "
                     "odds — the sign of the market reaction flips with the "
                     "prevailing narrative.",
    }),
    (("adp",), {
        "affects": "SPY QQQ",
        "watch": "vs forecast — a preview, not the official number",
        "mechanism": "ADP is a private payrolls estimate that front-runs NFP "
                     "sentiment two days early. Moves the tape less than NFP, but "
                     "a big miss can re-price the same labor channel intraday.",
    }),
    (("jobless", "unemployment claims", "initial claims"), {
        "affects": "SPY QQQ IWM",
        "watch": "vs forecast and the 4-week average — the trend matters more "
                 "than the weekly number",
        "mechanism": "Weekly claims are a high-frequency labor-turn indicator. "
                     "Sustained increases are an early crack in the growth story; "
                     "a single week rarely moves the index, but it can swing "
                     "rate-cut odds at the margin.",
    }),
    (("fomc", "federal funds", "interest rate decision", "fed funds rate"), {
        "affects": "SPY QQQ IWM TLT DXY GOLD",
        "watch": "the decision, the statement wording, the projections/dot plot, "
                 "and the Powell press conference",
        "mechanism": "The rate decision sets the policy path itself. The headline "
                     "rate is often fully priced; the action is in the statement "
                     "language, the dot plot and the presser, which move rate "
                     "expectations and therefore every discount-rate-sensitive "
                     "asset at once.",
    }),
    (("minutes", "fomc meeting minutes"), {
        "affects": "SPY QQQ TLT",
        "watch": "hints about the next move and disagreement among members",
        "mechanism": "Minutes reveal the reasoning behind a decision already made "
                     "— a lagging but narrative-setting document. Moves markets "
                     "when the tone differs from the statement already digested.",
    }),
    (("fed chair", "powell", "fomc member", "fed speaks", "fed governor",
      "fed vice"), {
        "affects": "SPY QQQ TLT DXY",
        "watch": "any change in tone vs the last policy message; Q&A is where "
                 "surprises land",
        "mechanism": "Speeches move the expected policy path by shaping what the "
                     "Fed is likely to do next. Scheduled remarks are usually "
                     "low-variance; unscheduled or off-script comments can "
                     "re-price rate expectations quickly.",
    }),
    (("retail sales", "core retail sales"), {
        "affects": "SPY QQQ IWM XLY",
        "watch": "m/m vs forecast; the control group feeds GDP",
        "mechanism": "Retail sales are the consumer-spending pulse — two-thirds of "
                     "GDP. A strong print supports the growth story; a weak one "
                     "raises slowdown/cut odds. Interacts with the rate path, so "
                     "the index reaction can go either way.",
    }),
    (("gdp",), {
        "affects": "SPY QQQ IWM",
        "watch": "q/q annualized vs forecast; revisions and the price index "
                 "inside it",
        "mechanism": "GDP is the headline growth measure, but it is backward-looking "
                     "and usually revised. Matters most at turning points, or when "
                     "growth surprises the Fed's assumption.",
    }),
    (("ism manufacturing", "ism services", "ism non-manufacturing", "pmi"), {
        "affects": "SPY QQQ IWM",
        "watch": "headline vs the 50 boom/bust line and the prices-paid sub-index",
        "mechanism": "PMIs are forward-looking survey diffusion indices. Above 50 "
                     "signals expansion; the prices-paid sub-index also carries "
                     "inflation information, so a strong print can move both growth "
                     "and rate expectations.",
    }),
    (("jolts", "job openings"), {
        "affects": "SPY QQQ TLT",
        "watch": "openings and the quits rate vs forecast — labor demand cooling",
        "mechanism": "JOLTS measures labor demand and churn. Fewer openings imply a "
                     "cooling, less-inflationary labor market -> friendlier for "
                     "rate cuts; the print is delayed by a month, so it shapes the "
                     "narrative more than the open.",
    }),
    (("consumer confidence", "cb consumer", "consumer sentiment", "uom",
      "michigan"), {
        "affects": "SPY QQQ XLY",
        "watch": "headline vs forecast and the inflation-expectations component",
        "mechanism": "Sentiment surveys preview consumer behavior. The Michigan "
                     "inflation-expectations sub-index is the part the Fed watches, "
                     "so an inflation-expectation jump can move rates even with a "
                     "soft headline.",
    }),
    (("durable goods",), {
        "affects": "SPY QQQ IWM XLI",
        "watch": "core capital goods orders — the business-investment read",
        "mechanism": "Durable-goods orders track business equipment spending. The "
                     "headline is volatile (aircraft); the core capex series is the "
                     "signal for the investment side of growth.",
    }),
    (("industrial production",), {
        "affects": "SPY QQQ XLI",
        "watch": "m/m vs forecast and capacity utilization",
        "mechanism": "Industrial production measures factory/utility output — a "
                     "hard, narrower growth reading. Rarely index-moving alone, but "
                     "it corroborates or contradicts the PMI surveys.",
    }),
    (("housing starts", "building permits"), {
        "affects": "SPY QQQ XHB IWM",
        "watch": "permits (forward-looking) vs starts",
        "mechanism": "Housing is the most rate-sensitive sector, so starts/permits "
                     "are a real-time read on how high rates are biting. They also "
                     "carry inflation and employment implications.",
    }),
    (("existing home", "new home"), {
        "affects": "SPY QQQ XHB",
        "watch": "sales pace vs forecast — a rate-sensitivity gauge",
        "mechanism": "Home sales show how mortgage rates are transmitting into "
                     "demand. Secondary to starts/permits, but a useful confirmation "
                     "of the rate channel.",
    }),
    (("trade balance",), {
        "affects": "SPY DXY",
        "watch": "vs forecast — a GDP input, rarely a standalone mover",
        "mechanism": "The trade gap feeds net exports in GDP. Minor alone; "
                     "occasionally moves the dollar.",
    }),
    (("treasury", "bond auction", "note auction", "bill auction"), {
        "affects": "TLT SPY QQQ",
        "watch": "the auction tail (yield vs when-issued) and bid-to-cover/dealer "
                 "takedown",
        "mechanism": "Treasury auctions clear the supply of duration. A weak "
                     "auction (a tail) lifts yields and can pressure risk assets "
                     "through the discount-rate channel; a strong one eases them. "
                     "Matters at the long end, where the Fed is not buying.",
    }),
    (("crude oil inventories", "eia", "natural gas storage"), {
        "affects": "SPY XLE USO",
        "watch": "build/draw vs forecast",
        "mechanism": "Energy inventories move the oil price, which feeds headline "
                     "inflation and the energy sector. Usually a sector/commodity "
                     "event, not an index driver.",
    }),
]


def note_for(name: str) -> dict:
    """Return a mechanism note for an event name, or {} if nothing matches."""
    low = (name or "").lower()
    for keys, note in _NOTES:
        if any(k in low for k in keys):
            return dict(note)
    return {}
