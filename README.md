# ScalpMasterV3 Pipeline

Headless ScalpMasterV3 Trading Pipeline & AI Regime Evaluator.

## Overview

Automated engine that continuously evaluates ScalpMasterV3 trading signals during
market hours, tracks signal accuracy against price outcomes, and uses Gemini AI
for market regime evaluation — all without manual chart analysis.

## Architecture

```
Live Market Data (Alpaca 1m Bars)
        │
        ▼
Indicator Engine (ScalpMasterV3)
        │
        ▼
Signal Detector (Call/Put Fade & Breakout)
        │
   [Signal Fired]
        ├──────────────────┐
        ▼                  ▼
Gemini AI Evaluator    Trade Tracker & Logger
```

## Prerequisites

- Python 3.11+
- [Poetry](https://python-poetry.org/docs/#installation)
- Alpaca Markets API key (for live data)
- Google Gemini API key (for AI evaluation)

## Quick Start

```bash
# Clone and install
git clone <repo-url>
cd trading-script-analyzer
poetry install

# Configure
cp .env.example .env
# Edit .env with your API keys

# Run live pipeline
poetry run python -m src.runner.main run

# Run backtest
poetry run python -m src.runner.main backtest --symbol SPY --start 2024-01-01 --end 2024-06-30

# Start API server
poetry run uvicorn src.runner.api:app --host 0.0.0.0 --port 8000
```

## CLI Commands

| Command | Description |
|---------|-------------|
| `python -m src.runner.main run` | Start the live trading pipeline |
| `python -m src.runner.main backtest` | Run historical backtest |
| `make test` | Run all tests |
| `make lint` | Run code linting |

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | Health check |
| `/signals` | GET | List signals with filters |
| `/winrate` | GET | Win rate statistics |
| `/stats` | GET | Aggregate pipeline stats |
| `/backtest` | POST | Trigger a backtest |

## Configuration

All settings are in `.env`. See `.env.example` for the full template.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ALPACA_API_KEY` | Yes | — | Alpaca API key |
| `ALPACA_SECRET_KEY` | Yes | — | Alpaca secret key |
| `GEMINI_API_KEY` | Yes | — | Gemini API key |
| `DATABASE_URL` | No | `sqlite+aiosqlite:///./data/trades.db` | Database URL |
| `SYMBOLS` | No | `SPY,QQQ` | Comma-separated symbols |
| `PAPER_TRADING` | No | `true` | Paper trading mode |
| `LOG_LEVEL` | No | `INFO` | Logging level |

## Testing

```bash
# Run all tests
make test

# Run specific test file
poetry run pytest tests/engine/test_indicators.py -v

# Run with coverage
poetry run pytest --cov=src --cov-report=term-missing
```

## Project Structure

See `plan.md` for the complete architecture and implementation plan.

## Disclaimer

This software is for educational purposes only. It is not financial advice.
Trading involves substantial risk of loss. Past performance does not
guarantee future results.