# ScalpMasterV3 — Live GEX & Options Context Toolkit

A local research and decision-support toolkit for SPY, QQQ, SPX and selected single-name options. It ingests Webull bars, GEXfocus strike ladders / NDF flow, macro and news context, and optional custom data; computes GEX, movement, entry-geometry and location context; and serves a set of local web windows for live monitoring, expiry ladders, replay, swing positioning and signal review.

> **Not financial advice.** Signals and levels are research context, not a promise of edge or a trade instruction. The live `momentum_v1` policy is **unvalidated**; historical studies are underlying-price tests, not option P&L. Trade smaller, read the data yourself, and start in paper mode.

## What runs

| Tool | What it shows |
|---|---|
| `watch` / `context-web` | Live GEX ladder, FLOW / NDF, READ (macro/news), chart, expiry scopes |
| `context-multi` / `sections` | Three GEX ladders + charts in one window (default `SPX,QQQ`, with a picker for the third) |
| `gex-window` / `replay` | Intraday GEX ladder and a stored session / replay timeline |
| `replay-web` | Web replay with candles, ladder, FLOW, history, expiry and optional OPRA chain |
| `signals-window` | Signal cards / READ / scanner alerts |
| `swing-web` | Expiry-selected gamma and delta exposure by strike |
| `scanner` | Break / retest / hold levels against GEX + structure |
| `brief` / `premarket` | Pre-market context, gappers, macro calendar, ranked news |

The main data paths are:

- **Bars:** Webull first (`BARS_PROVIDER=webull`), whole-frame yfinance fallback.
- **GEX / options context:** GEXfocus Trading API if `GEXFOCUS_API_KEY` is set (`watch` + context windows), optional FlashAlpha advisory provider, or `GEX_PROVIDER=none` / price-only mode.
- **AI READ:** optional OpenRouter model for the context panel and chat.
- **Macro / news:** FRED, free RSS feeds, optional GEXfocus MCP calendar.

## Quick start

Requirements: Python 3.11+, [Poetry](https://python-poetry.org/docs/), and a Linux desktop for the GTK web windows (optional; all engines work headless).

```bash
git clone https://github.com/PurrGod/trading-script-analyzer.git
cd trading-script-analyzer

# Install Python deps; Webull SDK is an optional extra
poetry install -E webull

# Create your own local configuration (never commit .env)
cp .env.example .env
# Fill in the keys you actually have:
#   GEXFOCUS_API_KEY=your_trading_api_key
#   WEBULL_API_KEY=..., WEBULL_API_SECRET_KEY=...   (optional; yfinance fallback works)
#   OPENROUTER_API_KEY=...                            (optional AI READ)
#   FRED_API_KEY=...                                  (optional macro calendar)
```

The app creates `data/` and its SQLite files on first run. Market data, archives and research output are intentionally **not** committed. A fresh clone starts empty; live data populates as you run it. For historical replay, either let `watch` collect sessions or point replay tools at your own vendor/archive files as described below.

```bash
# First useful checks
poetry run python scripts/check_gexfocus.py --symbol QQQ --seconds 20
poetry run python -m src.runner.main watch --symbol QQQ

# In another terminal: the live context window
poetry run python -m src.runner.main context-web --symbol QQQ
```

No paid key? `watch` can still run price-only (`GEX_PROVIDER=none`) with yfinance/Webull bars, while GEX panels show unavailable until a GEX source is connected.

`source shell.sh` gives shorter commands (`watch`, `context`, `sections`, `gexwin`, `replayweb`, `swingweb`, `smhelp`). Run `make` or `python -m src.runner.main --help` for the full list.

### Useful commands

```bash
make watch SYMBOL=QQQ                 # live signal feed + GEX publisher
make watch SYMBOL=QQQ ARGS="--tui"    # in-place terminal dashboard
make context-web SYMBOL=QQQ           # live web context window
make gex-win SYMBOL=QQQ               # gamma ladder window
make signals-win SYMBOL=QQQ           # signal cards
make replay-web SYMBOL=QQQ DATE=2026-12-04
make swing-web SYMBOL=SPX
make brief                            # premarket brief + gapper scan
make check-bars SYMBOL=QQQ            # compare Webull vs yfinance bars
make test                             # full test suite
make lint                             # ruff
```

Flags go in make variables (`SYMBOL=... ARGS="..."`), never directly after a make target.

## Live context and GEX scopes

The live context window reads two sources:

- **Aggregate scope:** the vendor intraday GEX ladder / stream written by `watch` to `data/gex_live_<SYMBOL>.json` and `data/gex_archive_<SYMBOL>_<DATE>.jsonl`.
- **Expiry scopes:** the vendor weekly / per-expiry matrix cached locally in `data/gex_weekly.sqlite` by the watch process (`0dte`, `1dte`, `dte:0,1`, `week`, `exp:YYYY-MM-DD,...`).

Scopes are separate views, not interchangeable levels. `0DTE` and weekly walls / flip / FEP are never blended with the aggregate ladder. Positive and negative GEX are shown neutrally; a large positive strike is a potential damping area, not a guaranteed magnet or directional target. Missing / stale data is shown as unavailable rather than as zero.

Useful environment controls are documented in `.env.example`; the important ones are:

| Variable | Purpose |
|---|---|
| `GEX_PROVIDER` | `gexfocus`, `flashalpha` or `none` |
| `GEXFOCUS_API_KEY` | Trading API key (not the MCP key) |
| `GEXFOCUS_REFRESH_SECONDS` | REST ladder poll interval; provider floor 15s |
| `GEXFOCUS_MULTI_WS` | One WebSocket for up to 8 tickers (`ws/ndf-multi`) |
| `OPENROUTER_API_KEY` / `OPENROUTER_MODEL` | Optional AI READ / chat |
| `WEBULL_API_KEY` / `WEBULL_API_SECRET_KEY` | Optional Webull bars and journal sync |
| `BARS_PROVIDER` | `webull` or `yfinance` |
| `SIGNAL_POLICY` | `momentum_v1` (default, unvalidated) or legacy `risk_v2` |
| `ENTRY_REQUIRE_GEX` | Wait on stale/unknown GEX unless explicitly disabled |
| `ENTRY_GAMMA_MIN_BY_SYMBOL` | Per-symbol positive-GEX floor in vendor units |
| `SIGNAL_POWER_HOUR` | Last-hour pin/vacuum watch card |

## Signal policy in one paragraph

The live default is `momentum_v1`: a closed prior-20-bar range break or a frozen-boundary retest within 5 bars / 0.1 ATR, followed by shared entry geometry (structural stop + room/risk ≥ 1R + positive-GEX room). The final action is one frozen `GO=TAKE` / `WAIT=CAUTION` / `NO=SKIP` record; it is **unvalidated** and does not predict option P&L. A missing, stale or future GEX source returns `WAIT`, never a silent fallback to a legacy `TAKE`. Research-only legacy squeeze / fade patterns can still be collected but are hidden unless `SIGNAL_SHOW_RESEARCH=true`. `SIGNAL_POLICY=risk_v2` restores the older score/verdict helpers for comparison.

## Data, replay and storage

`data/` is gitignored. It contains runtime state such as:

- `data/gex_live_<SYMBOL>.json` — latest live ladder / flow frame.
- `data/gex_archive_<SYMBOL>_<DATE>.jsonl` — archived frames for replay and ladder history.
- `data/gex_weekly.sqlite` — cached weekly / expiry matrices.
- `data/trades.db`, `data/journal.db`, `data/context_state_*.jsonl` — local signals, journal and context history.

Databento exports can be placed under `data/equs-mini/` or `data/equs-mini-3yr/` for historical research; they are licensed data and should never be committed. The loader API is `src.data.databento.load_databento` and `src.data.databento.load_range`; generated or downloaded files under `data/` stay local.

Replay needs source frames for the date you want:

- Live frames collected by `watch` work directly.
- GEXfocus sessions can be fetched after the close with `bash -c 'source shell.sh && backfill QQQ,SPY --days 1'` (use `--force` to replace a partial archive).
- Optional OPRA chains: `scripts/databento_opra_fetch.py` for historical 0DTE chains or `scripts/wb_chain.py` to cache a Webull chain.
- Index candles: `scripts/itick_backfill.py` for SPX/NDX/DJI/RUT when `ITICK_API_KEY` is set; otherwise the replay falls back to available archive / provider data.

## Optional feeds and extras

- **GEXfocus Trading API** — set `GEXFOCUS_API_KEY` to the Trading API key, not the MCP key. `poetry run python scripts/check_gexfocus.py --symbol SPY --seconds 20` verifies REST + one WebSocket update. `watch` owns the stream and publishes the shared file; do not run two multi-socket publishers on the same key. A second multi socket is rejected by the vendor.
- **FlashAlpha** — optional advisory GEX; set `FLASHALPHA_API_KEY` and the daily budget / refresh settings in `.env`. It is advisory only and charged per refresh pair.
- **Webull** — install with `poetry install -E webull`, then set keys. Webull powers bars, live context watchlists and journal sync; yfinance is the labelled fallback for bars.
- **OpenRouter / Gemini** — optional AI READ, brief summary and MCP chat. Model names change; use a current OpenRouter model ID.
- **FRED / iTick / Databento** — optional macro calendar, index candles and historical OPRA research. Declare only the keys you use in `.env`.

## Services and headless operation

Live signal feeds do not need GUI windows. A systemd user-service template is included:

```bash
./scripts/install_services.sh              # install user units
./scripts/install_services.sh --start      # install and start
# Override ticker sets:
WATCH_SYMBOLS=QQQ,SPX,SPY WATCH_SINGLE_SYMBOLS=TSLA ./scripts/install_services.sh --restart
```

`scalpmaster-watch.service` runs one `watch --symbols ...` process on one multi socket plus a separate single-symbol service for extra tickers; `scalpmaster-scanner.service` runs the level scanner on `:8765`. Logs are in the user journal (`journalctl --user -u scalpmaster-watch -f`). The watch poll idles outside weekday extended hours (04:00–20:00 ET) while the GEX publisher stays connected.

## Project layout

```
src/data/      vendor feeds, caches, bars, replay, ladder history, storage
src/engine/    indicators, signals, momentum_v1, GEX reading / geometry, location
src/runner/    watch, brief, premarket, CLI, ORB and publisher loops
src/scanner/   level scanner service
src/web/       FastAPI dashboard, replay and swing apps + static UI
scripts/       diagnostics, windows, backfill/replay/research utilities
tests/         unit + integration suites
webull/        Pine/TypeScript indicator source
vault/         archived Tkinter fallback window
```

`README.md`, `.env.example`, `Makefile`, `shell.sh` and code docstrings are the maintained entry points. Older research notes may remain in the working copy but are not required for the toolkit to run.

## Testing

```bash
make test
poetry run pytest tests/engine/test_indicators.py -v
poetry run pytest --cov=src --cov-report=term-missing
```

Some replay/window tests use generated fixtures; a fresh checkout does not ship market data or local databases.

## Disclaimer

This software is for educational and research purposes only. It is not financial, investment or tax advice. Trading options involves substantial risk of loss; past or simulated results do not guarantee future results.
