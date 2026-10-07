# Project Specification: Headless ScalpMasterV3 Trading Pipeline & AI Regime Evaluator

## Executive Summary

### Problem
Executing technical analysis via Webull's desktop platform requires manual chart monitoring and screenshot copy-pasting to LLMs for market context analysis. Furthermore, Webull’s custom TypeScript indicator engine (metrix) runs inside a sandboxed client environment with no outbound network capabilities, preventing automated trade logging, automated signal routing, or scalable historical backtesting.

### Preferred Solution
Decouple the technical analysis logic from the Webull UI by creating a headless Python data and execution pipeline. The system will ingest live 1-minute OHLCV data for index ETFs (SPY/QQQ), compute custom indicator logic (ScalpMasterV3) in real-time, log signals to a local database to track win-rate metrics, and automatically route signal context to the Gemini API for instant market regime evaluation and automated trade rationale generation.

### Goal
Build a scalable, automated engine that continuously evaluates ScalpMasterV3 signals during market hours, tracks signal accuracy against price outcomes to refine win-rate metrics, eliminates manual chart analysis, and provides an extensible foundation for systematic strategy backtesting.

---

## Technical Stack

*   **Core Runtime & Async Framework:** Python 3.11+, asyncio, FastAPI (for local control/webhooks)
*   **Market Data Ingestion:** alpaca-py (Alpaca Market Data API) or polygon-api-client (WebSocket/REST 1-minute OHLCV streams); yfinance for historical offline backtests.
*   **Data Processing & Technical Indicators:** pandas, pandas-ta, numpy
*   **AI Integration:** google-genai SDK (utilizing gemini-2.0-flash or gemini-1.5-flash)
*   **Database & Persistence:** SQLite with SQLAlchemy (ORM) or DuckDB for analytical query speed on historical tick data.
*   **Environment & Config Management:** pydantic-settings, .env management.

---

## System Architecture & Data Flow

```text
┌────────────────────────┐
│  Live Market Data      │ (Alpaca / Polygon 1m Bars)
└───────────┬────────────┘
            │
            ▼
┌────────────────────────┐
│  Indicator Engine      │ (Pandas / Numpy logic for ScalpMasterV3)
└───────────┬────────────┘
            │
            ▼
┌────────────────────────┐
│  Signal Detector       │ (Evaluates Call/Put Mean Reversion & Breakouts)
└───────────┬────────────┘
            │
      [Signal Fired]
            ├──────────────────────────────────────┐
            ▼                                      ▼
┌────────────────────────┐            ┌────────────────────────┐
│  Gemini AI Evaluator   │            │ Trade Tracker & Logger │
│  (Constructs JSON Payload           │ (Stores entry bar,     │
│   & requests LLM regime)            │  target RR, outcomes)  │
└────────────────────────┘            └────────────────────────┘
```

---

## Core Features

### 1. Market Data Ingestion Pipeline
*   Stream real-time 1-minute candles for SPY and QQQ using WebSockets with REST fallback polling.
*   Maintain a rolling buffer of the last 100 1-minute bars in memory for indicator calculations.

### 2. Python ScalpMasterV3 Indicator Engine
Re-implement the Metrix TypeScript indicator logic natively into vectorized Python:
*   **EMA 9 & SMA 50 calculation.**
*   **Bollinger Bands (20-period, 2.0 StdDev)** + Bollinger Band Width squeeze expansion detection ($BB_{width} > \text{Min}(BB_{width_{20}}) \times 1.15$).
*   **RSI (14-period) calculation.**
*   **Volume Moving Average (20-period)** + High Volume Filter ($Volume > 1.2 \times VolAvg$).
*   **Dynamic Point of Control (POC):** Volume profile binning algorithm across recent 100 bars using a 0.25 bin size.
*   **Regime 1 (Mean Reversion / Rubber Band Fades):**
    *   *Call Fade:* $\text{Low} \le \text{BB}_{lower} \land \text{RSI} < 35 \land \text{HighVol} \land \text{GreenBar}$
    *   *Put Fade:* $\text{High} \ge \text{BB}_{upper} \land \text{RSI} > 65 \land \text{HighVol} \land \text{RedBar} \land \vert{}\text{Close} - \text{POC}\vert{} < 2.00$
*   **Regime 2 (Momentum Breakouts / Squeeze Rides):**
    *   *Call Breakout:* $\text{Close} > \text{EMA}_9 \land \text{Close} > \text{BB}_{mid} \land 52 \le \text{RSI} \le 72 \land \text{HighVol} \land \text{GreenBar} \land \text{SqueezeRelease}$
    *   *Put Breakout:* $\text{Close} < \text{EMA}_9 \land \text{Close} < \text{BB}_{mid} \land 28 \le \text{RSI} \le 48 \land \text{HighVol} \land \text{RedBar} \land \text{SqueezeRelease}$

### 3. Gemini LLM Regime Evaluator
*   Construct a structured JSON payload on signal generation containing:
    *   Signal Type (e.g., `CALL_BREAKOUT`, `PUT_FADE`).
    *   Trigger Candle Details (Open, High, Low, Close, Volume).
    *   Indicator Context (RSI, Distance to POC, BB Width expansion factor).
    *   Recent 10-bar OHLCV price action table.
*   Send the payload to Gemini using a strict System Instruction prompt:
    > "You are an expert quantitative scalp trader. Given the indicator signal and recent 10-bar market context, evaluate the market regime. Return a structured JSON output with: 1. confidence_score (0–100), 2. regime_type (Trending, Ranging, Choppy Trap), 3. key_risks, 4. trade_recommendation (CONFIRM / REJECT)."

### 4. Automated Win-Rate & Outcome Logger
*   Log every generated signal to SQLite/DuckDB with columns: `timestamp`, `symbol`, `signal_type`, `entry_price`, `gemini_recommendation`, `status` (`PENDING`, `WIN`, `LOSS`).
*   Monitor future price bars ($N$ bars forward or hit $+1.5\text{x}$ ATR target vs $1.0\text{x}$ stop loss) to automatically resolve signal outcome.
*   Provide CLI/API endpoints to output real-time win-rate percentages categorized by signal type and Gemini approval status.

---

## Step-by-Step Implementation Plan

### Phase 1: Environment & Data Layer Setup
*   Initialize Python project structure with poetry or pipenv.
*   Configure Alpaca/Polygon client connection in `config.py`.
*   Create `data_stream.py` to stream or fetch rolling 100-bar OHLCV DataFrames.

### Phase 2: Indicator Translation & Engine
*   Implement `indicators.py` containing pure functions for EMA, SMA, RSI, BB, and the custom Volume Profile POC binning logic.
*   Build `scalp_master.py` to ingest price DataFrames, apply indicator calculations, and append boolean signal flags (`is_call_mean`, `is_put_mean`, `is_call_breakout`, `is_put_breakout`).
*   Write unit tests comparing sample bar inputs against expected indicator outputs.

### Phase 3: AI Context Engine & Gemini Integration
*   Setup `ai_evaluator.py` using `google-genai`.
*   Define Pydantic response models for structured outputs from Gemini (`TradeEvaluationResponse`).
*   Write system prompts optimizing for low-latency market context validation.

### Phase 4: Database & Win-Rate Tracker
*   Set up `database.py` with SQLAlchemy models for `Signals` and `TradeOutcomes`.
*   Implement background tracker task (`tracker.py`) that monitors active trades against live price feeds to update win/loss statuses.

### Phase 5: Real-Time Runner & Backtester CLI
*   Build `main.py` to run the live event loop combining Data Stream -> Indicator Check -> Signal Logging -> Gemini Evaluation.
*   Build `backtest.py` script allowing historical data replay across custom date ranges to compute baseline win-rates prior to live execution.