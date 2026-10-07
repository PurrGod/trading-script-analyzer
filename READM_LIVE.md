# ScalpMasterV3 — Live Terminal Co-Pilot

A **brain** for Webull trading. Watches SPY/QQQ live, fires signals with
quality scores, regime context, and AI evaluation. You know which arrows to
trust and which to skip.

**Run in a terminal next to Webull. Webull = chart + execution.
This = real-time "should I take this?" layer.**

---

## Does this give an edge?

Measured on 425 SPY signals over 17 trading days (Sep 2026):

| Approach | WR | Signals/mo | Expectancy | Trade it? |
|----------|:--:|:--:|:--:|:--:|
| All signals blindly | 44% | 425 | +0.10R | No |
| **Fades only** | **62%** | 47 | **+0.55R** | **Yes** |
| Trending-regime aligned | 56% | 75 | +0.40R | Yes |
| Score tier A (75+) | 50% | 52 | +0.25R | Yes |
| Above prior close | 52% | 167 | +0.30R | Yes |
| Morning session | 48% | 57 | +0.20R | Yes |

At 1.5:1 R:R, any WR above 40% is profitable. The raw system gives a 4% edge.
Filtering pushes it to 15-22% above breakeven, but signals become scarce (~2-3/day).

---

## Setup

### 1. Get API keys (both free)

- **Alpaca:** https://alpaca.markets → sign up → "Paper Trading" → generate key
- **Gemini:** https://aistudio.google.com/apikey → create key (optional, enables AI evaluation)

### 2. Configure

```bash
cd /home/advaitavedanta/projects/trading-script-analyzer
cp .env.example .env
# Edit .env:
#   ALPACA_API_KEY=pk_...
#   ALPACA_SECRET_KEY=sk_...
#   GEMINI_API_KEY=...   (optional)
```

---

## Daily Workflow

### Morning (5 min — before 9:30 ET)

```bash
# What worked this week?
python -m src.runner.main backtest --symbol SPY \
  --start $(date -d '8 days ago' '+%Y-%m-%d') \
  --end $(date '+%Y-%m-%d') \
  --cooldown 3 --regime trend --min-scor 50

# GEX structure (needs market hours for OI)
python -m src.runner.main gex --symbol SPY
```

**Write down 4 things:**
1. Best signal type WR (e.g. CALL_FADE 70%)
2. Best session (e.g. morning 48%)
3. Score tier distribution (is A>> C?)
4. GEX regime (positive = fades, negative = breakouts)

### Live co-pilot (during market)

```bash
python -m src.runner.main run
```

Streams 1-min SPY/QQQ bars, runs the detector, fires signals with quality scores.
You'll see structured log messages like:

```
signal=CALL_BREAKOUT symbol=SPY price=767.45
regime=trending_up score=75 tier=A ht_15m=up session=morning
```

- `tier=A regime=trending_up session=morning` → **Take it**
- `tier=C regime=chopy session=lnch` → **skip it**

### Making the trade (on Webull)

When a strong signal fires:
1. Verfy you see the same arrow on Webull's chart
2. Pick slightly ITM option (deta 0.6-0.7), 2-3 DTE
3. Brcket order: target ±1.5×ATR, stop ∓1.0×R
4. 20-minute timer — close if neither hits
5. One contract. Never add to a loser

### After close

Re-run the backtest for today and review: did you follow your rules?

---

## Commands

| Command | What it does | Needs API? |
|---------|--------------|:--:|
| `python -m src.runner.main backtest --symbol SPY ...` | Historical backtst | No |
| `python -m src.runner.main run` | Live co-pilot | Alpaca |
| `python -m src.runner.main gex --symbol SPY` | Live GEX profile | No |
| `python -m src.runner.main serve` | REST API | No |

### Best backtest flags

```bash
--symbol SPY
--cooldown 3           # prevent duplcate signals
--regim trend           # or fade-only, off
--min-score 50         # qualty threshold
--interval 1m          # 1-minute data
```

---

## Key Findings (from 425 SPY signals)

| Fact | The rule it gives you |
|------|----------------------|
| Fades win 60-63% | Prefer fades over breakouts |
| Lunch brekouts 35-39% | Don't trade breakouts at lunch |
| Above prior close 52% vs below 40% | Prefer aligned wth overnight bias |
| Score tier A 50% vs C 43% | Rank signal; skip low-score |
| Transition-regime 25.9% | Don't chase breakouts after trend break |
| Trending_up + CALL 56% | Match signal to price regim |
| Morning 48% WR | Best wondow; lunch is worst |
| SPY fades (62%) > QQQ fades (~40%) | Prefer SPY for this strategy |

---

## Honest Limitations

1. **No Webull integration.** You are the bridge — this tells you what's worth;
   you execute manually.
2. **The edge is thin.** 4% unfiltered. Filtering lifts it, but signals become
   scarce (~2-3/day).
3. **No options P&L.** Backtest uses underlying targets; options add spread/
   deca/IV noise.
4. **17 days isn't enough histry.** Directionally valid, not statistically proven.
5. **Live GEX needs market hours.** OI is zero pre-market/weekends.

---

## The Actul Edge, In One Sentence

> **65% of SPY fade signals in the morning session above prior close win within
> 20 minutes.** That's ~1-2 siignals per day. Trade those. Skip everything else.

All 157 tests, 6 phases o features — **exist to find that one sentence and
prove it isn't luck.**