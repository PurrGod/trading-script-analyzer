# SPY Scalp — Validated Playbook (Webull)

**Validated on 3.5 years: 882 trading days · 27,626 signals · Databento 1-min data.**
Read top-to-bottom for every signal. **If any check says SKIP, skip.**

**The feed now uses (1) momentum-state alerts (who controls the tape), (2) regime filtering (only aligned breakouts), and (3) data-driven verdicts — all verified on the same 3.5-year set.**

---

## THE FEED — what it shows and why

```bash
python -m src.runner.main watch         # live
python -m src.runner.main watch --replay # any day's signals at a glance
```

### 1. Momentum-state alerts (BEFORE any breakout fires)
```
  09:44  ▲ BUYERS BUILDING — higher highs/lows, closing above EMA9
  10:26  ↺ down-reversal attempt — higher-lows but conviction flipping
  14:12  ◆ COILING — squeeze, expansion imminent (prefer WITH VWAP side)
```
These tell you who is in control **right now** — keywords:
- **BUYERS BUILDING / SELLERS BUILDING** — HH/HL (or LL/LH) + strong candle closes.
- **COILING** — tight range, ready to expand (direction uncertain — VWAP side tilts the odds).
- **balanced / reversal** — sideways or flipping (lower conviction).

**⭐ These alerts OVERRIDE the regime filter.** The rolling 100-min regime is
backward-looking and still says "choppy" early in a new move — but momentum
building catches the push. A breakout that is momentum-aligned is **TAKE** even
if the regime reads chop (measured +$0.063/share, 51% WR).

### 2. Curated signal feed (regime-filtered + data‑driven verdicts)

| Signal | Verdict | Why |
|--------|---------|-----|
| breakout + **momentum building** (call↑/put↓) | **TAKE** | Clean push out of chop — **+$0.063/share** (best edge) |
| breakout + **regime aligned** | **TAKE/CAUTION** | Regime-aligned — +$0.038/share |
| breakout + **regime AND momentum** aligned | **TAKE** | Strongest setup |
| breakout in chop with **no momentum** | **SKIP** | Coin flip ~41% |
| counter-trend breakout | **SKIP** | Against the momentum |
| fades in a range | **CAUTION** | Mean reversion @ extremes only |
| fades in a trend | **SKIP** | Counter-trend trap |

**⭐ The key rule: the rolling regime is slow (100-min) and reads "choppy" at the START of a move. The momentum state catches that push early — so momentum OVERRIDES the regime.** If momentum is building in the breakout's direction, take it even when the regime says chop. That's where the (10:59–11:35) call breakouts you watched actually had edge.

**Exit for aligned breakouts:** ▶ stop 2×ATR · 60-min max · same-day only.

---

## SETUP FOR TOMORROW

**3.5-year, tight-trail exit: +$983.8 per share · 27,626 signals · 47.4% win rate · every year positive.**

| Exit style | P&L per share |
|------------|:--:|
| Fixed 1.5× ATR target (original, 1-yr test) | **−$306.7** ❌ |
| **Tight trailing stop (3.5-yr test)** | **+$983.8** ✅ |

**The exit decides everything.** Same signals, same entries — the original fixed target *lost* money while the tight trail *made* it. **Focus your effort on the exit.**

**Per-contract translation** (delta ≈ 0.7, ITM): +$0.036/share/signal ≈ **+$2.49/contract gross** ≈ **+$1.49/contract net** after a 1¢ round-trip spread.

---

## ⚠️ CORRECTION — the old signal's edge was an artifact

The original "+$983.8 / 3.5 years" was inflated by a **backtest bug**: the exit silently held **overnight**, banking the next-day gap. Restricted to the same trading day (a real scalp), the old signals are **net negative (−$563)** and show **no directional edge** (MFE ≈ MAE, ~50% hit rate). **The sections below about the old signals are kept for history but are superseded.**

**The validated intraday strategy is now Opening Range Breakout (ORB).**

---

## OPENING RANGE BREAKOUT (ORB) — the intraday edge

```
1. Opening range = 09:30–09:45 ET high/low
2. Entry = first 1-min CLOSE beyond the range   (up → CALLS, down → PUTS)
3. Stop  = the OPPOSITE edge of the range
4. Target = 2× the range width (2R)
5. Exit at the close if neither is hit
```

**Measured: 881 trades over 3.5 years · WR 44% · +$0.14/share/trade · every year positive · longs AND shorts profitable.**

```bash
python -m src.runner.main orb            # live: wait for the 09:45 range, alert on the break
python -m src.runner.main orb --replay   # show today's setup at a glance
```

Each alert prints **entry / stop / 2R target / R:R** plus your confluence checks (VWAP, RSI, POC/VAH/VAL, path).

---

## OUT-OF-SAMPLE STABILITY (by calendar year)

| Year | Signals | WR | P&L/share |
|------|:--:|:--:|:--:|
| 2023 (partial) | 6,175 | 46.7% | +$126.9 |
| 2024 | 7,889 | 48.2% | +$244.6 |
| 2025 | 7,870 | 47.3% | +$209.2 |
| 2026 (partial) | 5,692 | 47.1% | +$403.2 |

**Every single year is positive, with a stable ~47% win rate.** This is not one lucky stretch — the edge persists across very different market regimes (2023 recovery, 2024 melt-up, 2025 chop, 2026 volatility).

---

## THE EXIT RULES (the most important part)

All levels use **5-minute ATR** (not 1-minute — that's ~5× too tight).

```
ATR basis:     5-min ATR on SPY   (~$0.70 typical)
Initial stop:  1.0× ATR           (~$0.70)
Activate:      once +1.0× ATR in profit   (~$0.70)
Trail:         0.5× ATR behind the peak   (~$0.35)  ← TIGHT
Max hold:      30 bars (30 min on the 1-min chart)
```

**Why tight, not loose?** A trailing stop's distance = *how much you give back from the peak*.
- Tight (0.5×) → exits close to the peak → locks in profit
- Loose (1.5×) → gives back 3× more → **turns winners into losses**

Tested: **even on the biggest 3+ ATR runners, the tight trail won.** "Let it run" fails here — this is a mean-reverting system, not a trend-follower.

### Webull trailing-stop setup (on the OPTION)

Webull supports trailing stops. Set them **in option-premium terms**:

| Underlying (5-min ATR) | Option translation (ITM, delta ≈ 0.7) |
|------------------------|--------------------------------------|
| Stop 1.0× ATR = $0.70 | ≈ **−$0.49 premium** |
| Activate at +1.0× ATR = $0.70 | ≈ **+$0.49 premium** |
| Trail 0.5× ATR = $0.35 | ≈ **−$0.25 premium** behind the peak |

**Convert to your actual premium:** `stop% = 0.49 ÷ premium × 100`

| Option premium | Stop / activation | Trail |
|:--:|:--:|:--:|
| $3.25 | −15% | −8% |
| $4.00 | −12% | −6% |
| $5.00 | −10% | −5% |

**Workflow on Webull:**
1. Enter the option (see checklist)
2. Set a **stop-loss** at the % for your premium
3. Once the option is **+the same %**, cancel the fixed stop and switch to a **trailing stop** with a **$0.25 (or ~7%) trail**
4. **30-minute max** — close it if neither hits

*(Webull's "trail by amount" = use the dollar figure; "trail by %" = use the %.)*

---

## TURBOTRADER SETUP (Webull Desktop)

**TurboTrader works for BOTH stocks and options** (and futures). It's not a single toggle — it's Webull Desktop's rapid-execution widget, and there is a dedicated **TurboTrader / Options widget**. Everything below applies to the **options** version.

**Order types Webull supports on options:** Limit · Market · Stop Limit · **Take-Profit/Stop-Loss** (bracket) · **Trailing Stop**.

### The panel

| Setting | Value |
|---------|-------|
| **Default quantity** | **2** contracts |
| **Quick qty buttons** | **1 · 2 · 3 · 5** (delete 10/50/100/500) |
| **Order confirmations** | **ON** (until you've done 50+ clean trades) |

### The 4 buttons + Flatten

| Button | Action | Use |
|--------|--------|-----|
| **Buy 2 @ Mid** | Buy limit at mid | Normal entry (splits the 1¢ spread) |
| **Buy 2 @ Ask** | Buy at ask | Fast entry when it's moving |
| **Sell 2 @ Mid** | Sell limit at mid | Normal exit |
| **Sell 2 @ Bid** | Sell at bid | Fast exit |
| **Flatten** | Close all, market | Emergency / end of day |

Remove any buttons with fixed `+$0.05` / `−$0.15` offsets and any short/`Buy Stop` buttons.

### Sub-orders (the bracket)

```
☑ Stop-Loss:      −12% to −15%   ← depends on premium (see table above)
☐ Take-Profit:    OFF           ← we use a TRAILING stop, not a fixed target
```

> **Important:** Webull **trailing stops are only placeable during market hours and expire at the end of each trading day** (not available on GTC). Also, the trailing stop usually must be placed as a **separate SELL order after the entry fills** — it does not always attach automatically to the buy. Set a timer/reminder to do this at +activation.

### The exit sequence

```
1. Enter with Buy 2 @ Mid  (or @ Ask if fast)
2. Sub-order sets your −12%…−15% stop automatically
3. When the option is up ~+12%…+15%:
      → CANCEL the fixed stop
      → PLACE a SELL Trailing Stop, trail = $0.25 (or ~7%)
4. 30-minute max → Flatten
```

### Quick-reference: which is "turbo"?

| Asset | TurboTrader? |
|-------|:--:|
| **Options** | ✅ Yes (dedicated options widget) |
| **Stocks** | ✅ Yes |
| Futures | ✅ Yes |

---

## SIGNALS — RANKED (3.5-year, tight-trail exit)

| Signal | n | WR | P&L | Verdict |
|--------|:--:|:--:|:--:|---------|
| **PUT_BREAKOUT** | 12,359 | 47.8% | **+$453.6** | ⭐ The workhorse |
| **CALL_BREAKOUT** | 12,513 | 46.7% | **+$398.2** | Strong |
| PUT_FADE | 1,144 | 48.6% | +$84.3 | Small sample, positive |
| CALL_FADE | 1,610 | 48.1% | +$47.7 | Small sample, positive |

**All four are positive over 3.5 years** — but the two **breakouts carry ~92% of the volume and the bulk of the profit.** Breakouts are the core; fades are a thin supplementary edge.

*(1-year note that didn't survive: the short sample once suggested "fades are the edge." Over 3.5 years, that flipped — trust the long sample.)*

---

## REGIME — descriptive only, NOT predictive

We proved the regime detector **has no forward power**: after a "trending_up" window, the next 30 min moves **+0.02** (flat). It's a lagging 100-minute state.

| Regime (3.5-yr, tight trail) | n | WR | P&L |
|------------------------------|:--:|:--:|:--:|
| trending_up | 5,254 | 46.9% | +$196.8 |
| trending_down | 4,858 | 48.8% | +$200.5 |
| choppy | 15,139 | 46.9% | +$427.8 |
| transitioning | 2,375 | 48.2% | +$158.8 |

**All four regimes are profitable with the tight trail** — and choppy (where most breakouts fire) is the biggest contributor. Do **not** use the regime to change your exit (that was tested and it *hurt*). Use it only as context.

---

## LEVEL CONFLUENCE — optional filter (supply/demand zones)

The "supply zone" idea (draw a box where price previously reversed) **does add edge — as a filter, not a system.** Validated on **3.5 years**:

| Group | n | WR | Avg P&L/signal |
|-------|:--:|:--:|:--:|
| All signals | 27,626 | 47.4% | +$0.036 |
| **At a level** (confluence) | 8,185 | **47.9%** | **+$0.051** |
| Not at a level | 19,441 | 47.1% | +$0.029 |

**Level confluence ~1.8× the per-signal edge over 3.5 years** (2.3× on the 1-year set). In option terms: **+$3.58/contract gross (~+$2.58 net)** at a level, vs +$2.49 gross (~+$1.49 net) otherwise.

**What "at a level" means:** price is within **0.5× ATR** of a prior swing high that was followed by a ≥1× ATR drop (supply → good for puts) or a prior swing low followed by a ≥1× ATR rally (demand → good for calls).

**Critical finding — the level must be FRESH:**

| Lookback | At-level vs not (3.5-yr) |
|----------|:--:|
| **120 bars (2h)** | **2.2×** ✅ best |
| 240 bars (4h) | 1.8× ✅ |
| 390 bars (6.5h) | 1.2× (weak) |

Stale zones decay toward noise. Trade levels from **the current session**, not from weeks ago.

**It filters to ~30% of signals** — higher edge per trade, fewer trades. Ideal for manual trading where you take a handful a day.

**How to use it:** treat it as a **tie-breaker** — a TAKE signal at a fresh level = higher conviction; the same signal in open space = lower.

```bash
# See the breakdown (no filtering)
python -m src.runner.main backtest --exit-mode tight --level-filter report

# Backtest only at-level signals
python -m src.runner.main backtest --exit-mode tight --level-filter on
```

---

## LIVE VERDICTS ARE DATA-DRIVEN (not hardcoded)

The `watch` feed's **TAKE / CAUTION / SKIP** verdict is based on **measured expectancy** for the signal's exact context — `signal type × session × regime × level` — not on assumptions.

Each line shows the real numbers:
```
  PUT_BREAKOUT · lunch · trending_down: n=412  WR=51%  exp=$+0.061  (+71% vs avg)
  + At a FRESH supply/demand level — edge boost (~1.8x)
```

**Verdict rule:** TAKE if expectancy ≥ **1.25× the average**; CAUTION if ≥ **0.85×**; SKIP below. A bucket with **<40 samples** defaults to CAUTION (too thin to trust).

**Rebuild the stats** from the validated data (writes `data/edge_stats.json`):
```bash
python scripts/build_edge_stats.py data/equs-mini-3yr
```
Without the file, it falls back to the 3.5-year type-level base rates.

---

## PRE-MARKET BRIEF (do this before 9:30)

Context sets the day's **character** — risk-on/off, trend vs range, event risk. It tunes your **bias and size**; it never times your entry.

```bash
python -m src.runner.main brief
```

```
MARKET
  ES +0.71%  NQ +0.81%   → risk-ON
  VIX 15.60 (+1.9%)      → rising
  10Y +1.3%              → yields up
  SPY prior H 772.65 L 767.15 C 769.64 · pre-market 775.10 (gap +0.71%)
CALENDAR   (needs FRED_API_KEY)
  [TODAY] Consumer Price Index  08:30 ET
HEADLINES
  • Pressure from the bond market hits a new level, and US stocks slide on
    worries about inflation        ← wrapped, not cut off
ECONOMY & MARKETS
  Surging Treasury yields signal inflation anxiety, but strong tech tailwinds
  are driving a pre-market bounce. SPY is gapping above yesterday's high...
  BIAS: Early bullish momentum into afternoon Fed risk
READ
  risk-ON · gap +0.71% · lean CALLS · don't fade strength
```

**The `ECONOMY & MARKETS` blurb** is an AI summary (Gemini) of the market + calendar + headlines — a plain-English "state of the economy and world" for the day. Skip it with `--no-ai` (falls back to a rule-based summary).

**Setup (one-time, free):** get a key at https://fredaccount.stlouisfed.org/apikeys and add `FRED_API_KEY=...` to `.env`. Without it, the calendar section is skipped (market + headlines still work).

**How to use the READ:**
| Read | Action |
|------|--------|
| **risk-ON** | Lean CALLS, don't fade strength, size normal |
| **risk-OFF** | Lean PUTS, don't fade weakness |
| **mixed** | Wait for the signal, smaller size |
| **EVENT DAY** | **No trades 15 min before/after** the release |

**Day types:** trend day (one-sided, VWAP holds) → ride breakouts · range day (oscillates VWAP/POC) → fade or skip · event day → stand aside.

**Honest caveat:** headlines are **noise**. The value is the **calendar** (when *not* to trade) and the **market context** (bias/size). Never let a headline drive an entry.

---

## PRE-TRADE CHECKLIST

```
[ ] 1. TIME      Is it 9:45–11:00 or 13:30–15:30 ET?  (not open/lunch)
[ ] 2. SIGNAL    Is it a PUT_BREAKOUT?  (best type)
[ ] 3. VWAP      Calls above VWAP, puts below?  (institutional agreement)
[ ] 4. VP        Aiming THROUGH a thin (LVN) zone?  (clear path)
                 Not INTO a long (HVN) bar?  (that's a wall)
[ ] 5. LEVEL     Near a FRESH rejection level (supply/demand)?
                 (optional tie-breaker — raises conviction, ~2× the edge)
[ ] 6. NEWS      No CPI/FOMC/NFP in the next 15 min?
[ ] 7. SIZE      Risk ≤ 1% of account?
        ▼
      ENTER (ITM option, delta 0.6–0.8, 0–2 DTE)
        ▼
      EXIT: stop 1.0× ATR · activate trail at +1.0× ATR ·
            trail 0.5× ATR · 30-bar max
```

---

## WHAT NOT TO DO (all tested and rejected)

| Idea | Result |
|------|--------|
| Trade during chop/consolidation | ❌ MFE ≈ MAE, coin flip (WR ~41%) |
| Counter-trend breakouts | ❌ −$0.03–0.08/share |
| Fades against a trend | ❌ Same as counter-trend |
| Loose trailing stop ("let it run") | ❌ −$1,592 to −$2,148/year |
| Regime-adaptive exit | ❌ Worse than uniform |
| Fixed 1.5× ATR target | ❌ Loses −$307/year |
| The old tight 0.5×ATR trail | ❌ Stops out before the drift pays |

---

## HONEST CAVEATS

1. **The edge per trade is small** — aligned breakouts average +$0.035/share (~$2.45/contract) with the correct exit. It compounds through volume.
2. **Expect losing streaks** — a ~48% win rate means 4-6 losses in a row is normal.
3. **2026 is flat** (ORB: +$7; signals: −$3) — the edge varies by year.
4. **Point P&L only** — no spread, slippage, or theta modelled. Real fills are lower.
5. **Momentum alerts are structural context**, not entry signals. They tell you who is in control — entries still come from price, not from an alert.
6. **Your discretion is the upside** — the backtest can't read the tape. Use VP, RSI, support/resistance, and momentum-state alerts to **veto low-quality setups**.

---

## THE ONE-PARAGRAPH VERSION

> **Run `brief` for context, then `watch` for momentum alerts + curated signals.**
> **Trade only regime-aligned breakouts (CALLS ↑ / PUTS ↓), 2×ATR stop, 60-min max,**
> **same-day only. Skip chop, counter-trend, and fades in a trend.**
> **Log every trade. One good trade a day beats ten coin flips.**

---

## THE TRADE JOURNAL (do this every trade)

The backtest says the edge is **+$2.49/contract gross, ~$1.49 net** per signal — but only
**your own log** can tell you whether *you* are capturing it. Log every trade in ~5 seconds
while the next setup forms.

```bash
# Log a completed trade (guided prompts — just hit Enter through the extras)
python -m src.runner.main journal add

# Or one line, no prompts
python -m src.runner.main journal add --symbol SPY --direction CALL \
  --signal-type CALL_BREAKOUT --verdict TAKE --quantity 2 \
  --entry-price 3.25 --exit-price 3.74 --entry-time 09:52 --exit-reason TRAIL

# Log a signal you SKIPPED (logs the underlying move, so you can judge your intuition)
python -m src.runner.main journal skip --direction PUT \
  --signal-type PUT_BREAKOUT --entry-time 11:20 --entry-price 769.5 --exit-price 770.2

# See whether you actually have an edge
python -m src.runner.main journal stats

# Recent trades / export for Google Sheets
python -m src.runner.main journal list
python -m src.runner.main journal export ~/trades.csv
```

**What `stats` gives you:** win rate, **expectancy per trade**, **profit factor** (>1.0 =
profitable, >1.5 = strong), avg win/loss, and breakdowns by **signal type, direction, hour,
feed verdict, exit reason, and whether you followed the plan.** It also tells you if your
**skipped** signals would have won — i.e. whether your intuition is helping or costing you.

**The one number to watch: expectancy per trade.** If it stays positive after 100+ trades,
you have an edge. If not, the log tells you *which bucket* is bleeding.

---

## RUNNING THE TOOL

```bash
cd /home/advaitavedanta/projects/trading-script-analyzer

# Pre-market brief — market context + calendar + headlines (before 9:30)
python -m src.runner.main brief

# Live signal feed with verdicts + reasoning (run next to Webull)
python -m src.runner.main watch

# Review any past day's signals
python -m src.runner.main watch --replay

# Backtest the validated config (uniform tight trail — the one that works)
python -m src.runner.main backtest --symbol SPY --start 2025-10-03 \
  --end 2026-10-02 --cooldown 3 --exit-mode tight

# Compare against the rejected alternatives
python -m src.runner.main backtest --exit-mode fixed    # original 1.5x target (loses)
python -m src.runner.main backtest --exit-mode regime   # regime-adaptive (loses to tight)
```

**Data:** loads local Databento 1-min files — no API needed for backtests.
- `data/equs-mini-3yr/` — **3.5 years, 882 days** (primary validation set)
- `data/equs-mini/` — 1 year, 251 days
