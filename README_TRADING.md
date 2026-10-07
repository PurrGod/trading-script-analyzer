# ScalpMasterV3 Trading Guide — Using the Analyzer on Webull (QQQ / SPY)

> **Educational use only. This is not financial advice.** This document explains
> how to *interpret* the analyzer's output. It does not guarantee success.
> Options trading involves substantial risk of loss. You are responsible for
> your own decisions, sizing, and risk management. Paper trade first.

---

## Table of Contents

1. [What the Script Actually Does](#1-what-the-script-actually-does)
2. [Is a Signal Enough to Get In?](#2-is-a-signal-enough-to-get-in)
3. [When to Get Out](#3-when-to-get-out)
4. [The Best Indicator to Watch](#4-the-best-indicator-to-watch)
5. [Understanding the Win Rate (and Why 28.85% Is Not Profitable)](#5-understanding-the-win-rate)
6. [How the Win Rate Is Measured (Timeframe Per Signal)](#6-how-the-win-rate-is-measured)
7. [Methods to Raise the Win Rate](#7-methods-to-raise-the-win-rate)
8. [What YOU Add as the Trader](#8-what-you-add-as-the-trader)
9. [The Locked-Away Edge: Volume Profile Delta](#9-the-locked-away-edge-volume-profile-delta)
10. [Complete Trade Workflow](#10-complete-trade-workflow)
11. [Webull Setup & Execution Checklist](#11-webull-setup--execution-checklist)
12. [Risk Management Rules](#12-risk-management-rules)
13. [How to Run the Analyzer](#13-how-to-run-the-analyzer)

---

## 1. What the Script Actually Does

This analyzer is a **Python re-implementation** of your Metrix `ScalpMasterV3`
indicator. It reads 1-minute OHLCV bars and produces four signal types:

| Signal | Regime | Direction | What it means |
|--------|--------|-----------|---------------|
| `CALL_FADE` | Mean reversion | Bullish | Price got washed out to the lower Bollinger Band with oversold RSI → expect a rubber-band bounce |
| `PUT_FADE` | Mean reversion | Bearish | Price stretched to the upper Bollinger Band, overbought RSI, still near POC → expect a fade back down |
| `CALL_BREAKOUT` | Momentum | Bullish | Bollinger squeeze released upward, price above EMA9 and BB-mid, RSI building 52–72 |
| `PUT_BREAKOUT` | Momentum | Bearish | Bollinger squeeze released downward, price below EMA9 and BB-mid, RSI breaking down 28–48 |

**It is a scanner and bookkeeper, not an autopilot.** It tells you *when its
conditions are met* and *how those conditions have historically resolved*. It
does not place trades, does not manage positions, and does not know your
account.

---

## 2. Is a Signal Enough to Get In?

**No. A signal is a *setup*, not an *entry trigger*.**

Treat a signal the way you'd treat an alert on a chart — it says "conditions
are interesting *here*." It does **not** say "buy now." Reasons:

1. **The backtest resolution is mechanical, not realistic.** The engine assumes
   you enter at the close of the signal bar and that targets/stops fill exactly
   at the ATR level. Real fills, spreads, and slippage are worse — especially on
   options.
2. **~29–47% win rate on raw signals is below breakeven** (see Section 5). Firing
   on every signal loses money. The signals require *your* filtering.
3. **Context is missing.** The script can't see higher-timeframe trend, market
   regime (Fed day, CPI, open auction), or the volume-profile structure you
   mentioned. Those decide whether a signal is worth taking.

**Use a signal as:** the start of a checklist. If a `CALL_BREAKOUT` fires, you
then ask: Is the 5-min/15-min trend up? Is price sitting on support? Is this the
first 15 minutes (avoid) or the lunch chop (avoid)? Does the volume delta agree?

Only when the signal **and** your contextual filters align do you enter.

---

## 3. When to Get Out

The analyzer uses a fixed, ATR-based exit model. This is what the win-rate
numbers are based on, and it's what you should mirror unless you have a
different plan:

| Parameter | Value | Meaning |
|-----------|-------|---------|
| **Target** | `entry ± 1.5 × ATR(14)` | Take profit |
| **Stop** | `entry ∓ 1.0 × ATR(14)` | Cut loss |
| **Timeout** | `20 bars` | Exit at market if neither hit |

`ATR` = 14-period Average True Range **on the 1-minute chart**.

- **Call signals:** target = entry **+** 1.5×ATR, stop = entry **−** 1.0×ATR
- **Put signals:** target = entry **−** 1.5×ATR, stop = entry **+** 1.0×ATR

This is a **1:1.5 risk-to-reward** ratio. You risk $1 to make $1.50.

**In practice on Webull (options):**
- Set a bracket order: limit (target) + stop (loss) at the same time.
- 20 bars = **20 minutes** on the 1-minute chart. If neither target nor stop
  hits, close it — don't turn a scalp into a swing trade.
- On options, price the exit off the **underlying**, not the option premium
  (premium has delta/theta noise).

---

## 4. The Best Indicator to Watch

If you watch only one thing, watch **RSI**, because it is the gate on every
signal and tells you whether price is extended or has room:

| RSI reading | Interpretation |
|-------------|----------------|
| `< 35` | Oversold — prerequisite for `CALL_FADE` |
| `> 65` | Overbought — prerequisite for `PUT_FADE` |
| `52–72` | Building bullish momentum — `CALL_BREAKOUT` zone |
| `28–48` | Breaking down — `PUT_BREAKOUT` zone |
| `~50` | Neutral / chop — usually **no trade** |

**Importance ranking (all four matter, but if you rank them):**

1. **RSI** — momentum & exhaustion; the timing gate
2. **Volume vs. 20-bar average** — is this move real? (`> 1.2×` average)
3. **EMA9 / SMA50** — short and intermediate trend alignment
4. **Bollinger Bands (20, 2σ)** — where price is relative to extremes
5. **BB Width / squeeze** — is volatility expanding (breakout fuel)?
6. **POC (Volume Point of Control)** — the magnet/mean price; fades must be near it

Best *combination* to trust: **price aligned with EMA9/SMA50 + RSI in the right
zone + high volume + squeeze release**. That's the highest-quality setup the
script produces.

---

## 5. Understanding the Win Rate

### The math you must internalize

With target 1.5× ATR and stop 1.0× ATR, **every win = +1.5R and every loss = −1R**.

```
Expectancy per trade = (WinRate × 1.5) − (LossRate × 1.0)
```

**Breakeven win rate = 1 / (1.5 + 1.0) = 40%.**

| Win rate | Expectancy | Profitable? |
|----------|-----------|-------------|
| **28.85%** | **−0.28R** | **NO — loses money** |
| 30.30% | −0.24R | NO |
| 35.00% | −0.13R | NO |
| **40.00%** | **0.00R** | **Breakeven** |
| 45.00% | +0.13R | YES |
| 50.00% | +0.25R | YES |
| 55.00% | +0.38R | YES |

### So — is 28.85% profitable?

**No.** At 1.5:1 reward-to-risk, you need **≥ 40%** just to break even before
commissions and fees. A 28.85% win rate means the raw, unfiltered signal set
**loses money**. It is a starting dataset to study — not a system to trade
blindly.

If you had a **higher** reward-to-risk (say 3:1), the breakeven drops to 25%,
and 28.85% would be marginally profitable. So there are two levers:
**raise the win rate**, or **improve the reward-to-risk** (let winners run).

---

## 6. How the Win Rate Is Measured

Direct answer to *"what timeframe within each signal?"*:

- **Base timeframe:** 1-minute bars.
- **Max hold per signal:** **20 bars = 20 minutes.** After 20 minutes without a
  target or stop hit, the trade is closed at market and marked `EXPIRED`.
- **Outcome determined by:** whether price (high/low) touches the ATR target or
  ATR stop within those 20 minutes.
- **Win rate formula:** `wins ÷ resolved` — `EXPIRED` trades are tracked
  separately and excluded from the win/loss percentage.

So the win rate is a **20-minute-lookahead** statistic. A signal is "successful"
if it moves 1.5×ATR in your favor within 20 one-minute bars. It says nothing
about whether the trade would have eventually worked over an hour, or whether
it first went against you.

### Important caveats about the number

- **Sample size.** 2 days ≈ 33 signals (SPY). That is far too small to be
  statistically meaningful. You need hundreds of signals across different
  market regimes (trending, ranging, high-vol events) before the number means
  anything.
- **No costs.** The backtest ignores spread, slippage, and options fees — all
  of which make the real number *worse*.
- **Close-price entry.** Entries are assumed at the signal bar's close, which
  you may not achieve in practice.
- **Long-biased windows matter.** If the 2 days were choppy, breakout signals
  fail more; if they trended, they succeed more. Always look at the market
  context behind the number.

**How to read it properly:** compare win rates *by signal type* and *by market
regime*, not as one blended number. E.g., `PUT_BREAKOUT` may carry the win rate
up on a down day while fades drag it down.

---

## 7. Methods to Raise the Win Rate

Concrete levers, roughly in order of impact:

### A. Filter by Gemini confirmation
Run the live pipeline (not just backtest) so the AI evaluator scores each signal
`CONFIRM` / `REJECT`. Only take `CONFIRM` signals with high confidence. This is
built into the script (`src/ai/evaluator.py`) but requires a Gemini API key.
Historical evidence: filtering to confirmed signals typically lifts hit rate at
the cost of fewer trades. (The backtest does **not** call Gemini for speed, so
its numbers are the *unfiltered* baseline.)

### B. Filter by time of day (huge for scalping)
| Window (ET) | Action |
|-------------|--------|
| 9:30–9:45 | **Avoid** — opening auction chaos, widest spreads |
| 9:45–11:00 | **Best** — directional volume, clean trends |
| 11:00–13:30 | **Avoid** — lunch chop, false breakouts |
| 13:30–15:30 | **Good** — afternoon trend resumption |
| 15:30–16:00 | **Caution** — MOC volatility |

The raw win rate is diluted by signals fired during dead zones. Filtering them
alone is one of the easiest win-rate gains.

### C. Align with the higher timeframe
Take `CALL` signals only when the 15-min trend is up (price above 15-min EMA9)
and `PUT` signals only when it's down. Counter-trend scalps are the main source
of losses. The script sees only 1-min data — you supply the HTF bias.

### D. Require level confluence
Only take a signal when price is reacting at a real level: prior day high/low,
VWAP, round numbers, or the POC. A `CALL_BREAKOUT` in the middle of nowhere is
far weaker than one breaking a level that was already resistance.

### E. Improve reward-to-risk instead of (or along with) win rate
Letting winners run past 1.5×ATR (trailing stop, or 2.5–3×ATR target) lowers the
breakeven win rate dramatically. Consider taking partials at 1.5×ATR and
trailing the rest.

### F. Skip low-volume / chop regimes
Require the volume filter to be genuinely strong and BB Width to be expanding.
If the market is quiet, the signals are noise.

### G. Exclude news events
No signals 5 minutes either side of CPI, FOMC, NFP, or major earnings. The
script has no event awareness.

---

## 8. What YOU Add as the Trader

The script supplies **mechanical triggers**. Your edge comes from what it cannot
see. As a discretionary scalper, you add:

1. **Market regime read** — trending (favor breakouts) vs. ranging (favor fades).
   The script fires both; you pick the one that matches the day.
2. **Higher-timeframe structure** — support/resistance, trendlines, VWAP.
3. **Order-flow / volume context** (Section 9) — where the real volume sits.
4. **Patience** — you'll reject most signals. That's correct. The edge is in
   what you *don't* trade.
5. **Position sizing** — fixed fractional risk (e.g., 0.5–1% of account per
   trade), never all-in on one signal.
6. **Emotional discipline** — a signal is not a command. Missing a trade costs
   nothing; forcing a bad one costs real money.

Rule of thumb: **the script narrows 100% of the market down to ~1% of moments.
You narrow that ~1% down to the handful worth risking capital on.**

---

## 9. The Locked-Away Edge: Volume Profile Delta

You mentioned Webull locks away tick-by-tick volume profile delta (the split of
trading volume at each price by buy vs. sell aggression). That data is genuinely
valuable and is exactly the kind of context the script lacks. Here's how to
conceptually substitute for it:

**What volume profile delta gives you:**
- **High-volume nodes (HVN):** prices where lots of volume traded → magnets /
  consolidation → *support/resistance*.
- **Low-volume nodes (LVN):** thin areas → price moves through fast → *targets*.
- **Delta (buy vs. sell):** positive delta = buyers in control (green); negative
  = sellers (red). Divergence (price up, delta down) often precedes reversals.

**How to approximate it without the locked feed:**
1. **The script's POC is already a proxy for the HVN** — the price with maximum
   traded volume over 100 bars. Treat POC like the volume-profile magnet.
2. **Use cumulative volume + VWAP on Webull** — VWAP is the institutional mean;
   price above VWAP with rising volume = bullish control.
3. **Watch red/green volume bars at a level** — if price tests a level and the
   red volume bars dominate, that level is acting as resistance; if green
   dominates, support.
4. **Use an external tool if available** (an order-flow / footprint platform) to
   get the delta the Webull UI hides.
5. **Note the limitation honestly** — without true delta, confirmations are
   probabilistic, not precise. Size accordingly.

**Practical use:** if a `PUT_BREAKOUT` fires right into a high-volume node
(strong support), be skeptical — the level may absorb the move. If it fires
through a low-volume node, the path of least resistance agrees with the signal.

> **Roadmap note:** this project could be extended to ingest a volume-profile /
> order-flow data source and add a `delta_confirmation` field to the signal
> payload. That would be a meaningful future enhancement — see the plan file.

---

## 10. Complete Trade Workflow

For each signal the analyzer produces, run this gate. **Only trade when every
box is checked.**

```
[ ] Signal fired (CALL_FADE / PUT_FADE / CALL_BREAKOUT / PUT_BREAKOUT)
        │
[ ] 1. TIME:  Am I in 9:45–11:00 or 13:30–15:30 ET?   (not open/lunch)
        │
[ ] 2. HTF:   Does the 15-min trend agree with signal direction?
        │
[ ] 3. LEVEL: Is price at a real S/R level, VWAP, or the POC?
        │
[ ] 4. RSI:   Is RSI in the expected zone and not diverging?
        │
[ ] 5. VOL:   Is volume genuinely above 1.2× its 20-bar average?
        │
[ ] 6. AI:    (if enabled) Did Gemini say CONFIRM with good confidence?
        │
[ ] 7. EVENT: No major news in the next 15 minutes?
        │
[ ] 8. SIZE:  Is my risk ≤ 1% of account and stop ≤ 1.0×ATR?
        │
        ▼
      ENTER (bracket order: target +1.5×ATR, stop −1.0×ATR)
        │
        ▼
      EXIT: target hit, stop hit, OR 20 bars elapsed → close.
```

If any box fails → **skip it**. Rejecting is a winning action.

---

## 11. Webull Setup & Execution Checklist

Webull does not run this Python script. The script runs **outside** Webull and
tells you when to look at your Webull charts. Workflow:

1. **Charts:** Open QQQ (or SPY) **1-minute** candles in Webull. Add EMA(9),
   SMA(50), Bollinger Bands(20, 2), RSI(14), and Volume with a 20-period MA.
2. **Run the analyzer** in your terminal (see Section 13) — either live
   (`run`) or a recent backtest to see the day's signals.
3. **On alert:** when a signal fires, open Webull and apply the Section 10
   checklist *before* clicking anything.
4. **Instrument:** for QQQ, trade the **QQQ options** (calls for CALL signals,
   puts for PUT signals) or QQQ shares if you prefer no options risk. For a
   scalp, choose a near-the-money strike with tight spread and enough volume —
   avoid illiquid strikes.
5. **Bracket order:** Enter with a bracket: limit at target, stop at loss, time
   awareness of 20 minutes. On options, set the underlying-based levels.
6. **Log it:** note entry time, signal type, and outcome. Compare against the
   analyzer's own logged result to calibrate.

---

## 12. Risk Management Rules

These are non-negotiable and matter more than the win rate:

1. **Never risk more than 0.5–1% of your account on one scalp.**
2. **One loss is one loss.** Do not "average down" on a failed signal.
3. **Hard 20-minute timeout.** Scalps that don't work quickly are not scalps.
4. **Daily stop.** After 2–3 losses, stop for the day. Chop kills accounts.
5. **No trades in the first 15 minutes** or during major news.
6. **Paper trade for at least 2–4 weeks** and log every trade before risking
   real money. Target **≥ 100 logged trades** before judging the system.
7. **Expect the raw system to lose.** Your filtering is what creates the edge —
   be honest with yourself about whether it actually works before scaling.

---

## 13. How to Run the Analyzer

```bash
cd /home/advaitavedanta/projects/trading-script-analyzer

# 1) Backtest a recent window (no API keys needed)
python -m src.runner.main backtest --symbol QQQ --start 2026-09-29 --end 2026-10-01

# 2) Backtest SPY
python -m src.runner.main backtest --symbol SPY --start 2026-09-29 --end 2026-10-01
```

The backtest prints: total signals, wins, losses, expired, win rate, and a
breakdown by signal type.

**Live mode (requires API keys — Alpaca for data, Gemini for AI evaluation):**

```bash
cp .env.example .env     # add ALPACA_API_KEY, ALPACA_SECRET_KEY, GEMINI_API_KEY
python -m src.runner.main run      # live signal pipeline + Gemini + tracking
python -m src.runner.main serve    # REST API to query signals/win rates
```

**Reading the output:** sort by `signals_by_type`. If, say, `PUT_BREAKOUT` wins
60% while `CALL_FADE` wins 20%, that day favored one regime — trade *with* it
and skip the rest.

---

## Quick Answers to Your Questions

| Question | Answer |
|----------|--------|
| Is a signal enough to get in? | **No.** It's a setup; require time-of-day, HTF trend, level, and volume confluence. |
| When to get out? | Target = ±1.5×ATR, stop = 1.0×ATR, or **20 minutes** timeout. |
| Best indicator? | **RSI** (timing gate), supported by volume, EMA9/SMA50, BB, POC. |
| Win rate timeframe? | 1-minute bars, **20-minute max hold**, ATR-based target/stop. |
| Is 28.85% profitable? | **No.** Breakeven at 1.5:1 is **40%**. It's a losing baseline unfiltered. |
| How to raise the win rate? | Gemini CONFIRM filter, time-of-day filter, HTF alignment, level confluence, higher R:R, skip news/chop. |
| What do I add as a trader? | Regime read, HTF structure, order-flow context, patience, sizing, discipline. |
| Volume profile delta? | Locked away — approximate with the script's POC, VWAP, and red/green volume at levels; a roadmap enhancement. |

**Bottom line:** the script is a **signal generator and record-keeper**. Success
comes from using it as one input inside a disciplined, filtered, risk-managed
process — not from following its raw signals blindly.
