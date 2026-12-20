.PHONY: help menu check-data check-bars check-ticks volume-test regime-test outcomes backfill-outcomes taken install test lint run backtest watch gex brief premarket orb serve \
        journal dashboards gex-win weekly-win weekly-collect alerts signals-win context-web context-win replay-win replay-list levels levels-test explain clean recovered-test timing-test confirmation-test factor-test pipeline-test veto-test decision-test

# ===========================================================================
# HOW TO PASS FLAGS
#
#   make watch SYMBOL=qqq                 <- preferred
#   make watch ARGS="--tui --poll 5"      <- any other flag
#   make replay DATE=2026-10-22           <- date for the replay tool
#
# `make watch --symbol qqq` CANNOT work: make consumes --symbol as its own
# option ("unrecognized option '--symbol'") before the recipe runs. Likewise
# `make --help` shows MAKE's help, not this project's — use `make` or
# `make help` to see the command list below.
# ===========================================================================

ARGS ?=
SYMBOL ?=
DATE ?=
FONT ?=

MAIN = poetry run python -m src.runner.main
SCRIPTS = poetry run python scripts

# Only emit --symbol when SYMBOL is set, so the CLI default still applies.
SYM = $(if $(SYMBOL),--symbol $(SYMBOL),)
DATEFLAG = $(if $(DATE),--date $(DATE),)
FONTFLAG = $(if $(FONT),--font $(FONT),)

# Reusable help footer shown by every tool target.
define FLAGS_HELP
	@echo ""
	@echo "  Variables: SYMBOL=$(SYMBOL) DATE=$(DATE) ARGS=\"$(ARGS)\""
	@echo "  Example:   make $@ SYMBOL=qqq ARGS=\"--tui\""
	@echo "  (flags via SYMBOL= / DATE= / ARGS=, never 'make $@ --flag')"
endef

# ---------------------------------------------------------------------------
# Default target: bare `make` prints the command menu.
# ---------------------------------------------------------------------------
.DEFAULT_GOAL := help

weekly-win:
	$(MAIN) gex-weekly-window $(SYM) $(FONTFLAG) $(ARGS)

weekly-collect:
	$(MAIN) gex-weekly-collect $(SYM) $(ARGS)

help:
	@$(MAIN) --help

# Extended menu with the make-specific recipes: the Rich help above does not
# know about the window shortcuts, and `make -n help` prints the command
# instead of running it (dry-run never executes Python, so Rich never renders).
menu:
	@echo ""
	@echo "  MAKE SHORTCUTS — flags go in VARIABLES, not after the target"
	@echo ""
	@echo "    make watch          SYMBOL=qqq         live signal feed"
	@echo "    make watch          SYMBOL=qqq ARGS=--tui"
	@echo "    make brief                             brief + gapper scan"
	@echo "    make premarket                         gapper scan only"
	@echo "    make dashboards     SYMBOL=qqq         all four windows"
	@echo "    make gex-win        SYMBOL=qqq         gamma ladder window"
	@echo "    make signals-win    SYMBOL=qqq         signal cards window"
	@echo "    make context-web    SYMBOL=qqq         macro / flow / AI web window"
	@echo "    make context-win                       legacy Tkinter fallback (vault)"
	@echo "    make replay-win     DATE=2026-10-22    study a past session"
	@echo "    make replay-list    SYMBOL=qqq         dates you can replay"
	@echo "    make levels         SYMBOL=qqq         daily S/R levels (+gamma)"
	@echo "    make levels-test    SYMBOL=qqq DAYS=30 score levels vs sessions"
	@echo "    make explain        SYMBOL=qqq ARGS='--date 2026-11-16 --price 660'"
	@echo ""
	@echo "    make outcomes                          collected labels + quality"
	@echo "    make recovered-test                    fixed-outcome recovered signal variants"
	@echo "    make timing-test                       calls ex-Nov5: horizons, pairs and exits"
	@echo "    make confirmation-test                 closed-candle confirmation replay"
	@echo "    make factor-test                       directional price/GEX factor audit"
	@echo "    make pipeline-test                     end-to-end single-position replay"
	@echo "    make veto-test                         fixed-input veto before/after"
	@echo "    make decision-test                     offline momentum-v1 vs legacy / gamma-free"
	@echo "    make volume-test                       does volume separate outcomes?"
	@echo "    make regime-test                       is the regime gate too laggy?"
	@echo "    make check-ticks    SYMBOL=qqq         tick side-semantics evidence"
	@echo ""
	@echo "  Daily typing is faster with the shell shortcuts:"
	@echo "    source shell.sh      then:  watch TSLA --tui"
	@echo ""

# ---------------------------------------------------------------------------
# Setup / dev
# ---------------------------------------------------------------------------
install:
	poetry install

test:
	poetry run pytest -v

decision-test:
	$(SCRIPTS)/backtest_momentum.py --output data/backtests/momentum-v1-$$(date +%Y%m%d-%H%M%S) $(ARGS)

lint:
	poetry run ruff check src/ tests/

# Are watch and the price feed actually healthy?
check-data:
	$(SCRIPTS)/check_data.py $(or $(SYMBOL),QQQ)

# Read-only comparison. Optional --ticks; --duration is in minutes.
check-bars:
	$(SCRIPTS)/check_webull.py --symbol $(or $(SYMBOL),QQQ) $(ARGS)

# Tick side-semantics: is the vendor handing us aggressor or passive codes?
check-ticks:
	$(SCRIPTS)/check_ticks.py --symbol $(or $(SYMBOL),QQQ) $(ARGS)

# Does volume quality separate outcomes? Reads the collected labels.
volume-test:
	$(SCRIPTS)/volume_quality_test.py $(ARGS)

# Did the lagging regime skip profitable trend-change breakouts?
regime-test:
	$(SCRIPTS)/regime_lag_test.py $(ARGS)

# How many forward-return labels have been collected, and how good are they?
outcomes:
	$(SCRIPTS)/outcomes_report.py $(ARGS)

# Read-only ablations; each run gets its own artifact directory.
recovered-test:
	$(SCRIPTS)/backtest_recovered.py --output data/backtests/recovered-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

timing-test:
	$(SCRIPTS)/backtest_timing_exits.py --output data/backtests/timing-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

confirmation-test:
	$(SCRIPTS)/backtest_closed_confirmation.py --output data/backtests/confirmation-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

factor-test:
	$(SCRIPTS)/audit_signal_factors.py --output data/backtests/factors-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

pipeline-test:
	$(SCRIPTS)/backtest_pipeline.py --output data/backtests/pipeline-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

veto-test:
	$(SCRIPTS)/backtest_veto_revision.py --output data/backtests/veto-$$(date -u +%Y%m%dT%H%M%SZ) $(ARGS)

# Label the signals already in the audit log from cached bars (no live needed).
backfill-outcomes:
	$(SCRIPTS)/backfill_outcomes.py $(ARGS)

# Did your selection (taken) beat the mechanical signals (skipped)?
taken:
	$(SCRIPTS)/taken_report.py $(ARGS)

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	rm -rf data/trades.db

# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------
run:
	$(MAIN) run $(ARGS)

watch:
	@if [ -z "$(SYMBOL)" ]; then echo "  Using default symbol. Tip: make watch SYMBOL=qqq"; fi
	$(MAIN) watch $(SYM) $(ARGS)

gex:
	$(MAIN) gex $(SYM) $(ARGS)

orb:
	$(MAIN) orb $(SYM) $(ARGS)

serve:
	$(MAIN) serve $(ARGS)

# ---------------------------------------------------------------------------
# Pre-market
# ---------------------------------------------------------------------------
brief:
	$(MAIN) brief $(SYM) $(ARGS)

premarket:
	$(MAIN) brief --no-ai --no-save $(ARGS)

# ---------------------------------------------------------------------------
# Windows — no need to remember scripts/*.py
# ---------------------------------------------------------------------------
# Run only tests for files changed in git (fast loop while coding).
# Full suite: make test-full. Dry run: make test-changed ARGS=--dry-run
# Fast 1-min EMA/MACD trend state vs the regime gate (research, cached bars).
fast-state-test:
	poetry run python scripts/fast_state_test.py $(ARGS)

# Fast confirmation tier on existing price triggers (research, cached bars).
confirm-test:
	poetry run python scripts/confirm_state_test.py $(ARGS)

# EMA/MACD flip at 5/15/30-minute horizons, by period (research).
ema-horizon-test:
	poetry run python scripts/ema_horizon_test.py $(ARGS)

# Always-in EMA crossover system: enter on a cross, exit on the next (research).
ema-flip-hold-test:
	poetry run python scripts/ema_flip_hold_test.py $(ARGS)

test-changed:
	poetry run python scripts/test_changed.py $(ARGS)

test-full:
	poetry run pytest tests -q --ignore=tests/test_tools_launcher.py -p no:cacheprovider

dashboards:
	$(SCRIPTS)/dashboards.sh --symbol $(if $(SYMBOL),$(SYMBOL),QQQ) $(ARGS)

gex-win:
	$(MAIN) gex-window --symbol $(or $(SYMBOL),QQQ) $(FONTFLAG) $(ARGS)

alerts:
	$(SCRIPTS)/gex_alerts.py --symbol $(or $(SYMBOL),QQQ) $(ARGS)

signals-win:
	$(MAIN) signals-window --symbol $(or $(SYMBOL),QQQ) $(FONTFLAG) $(ARGS)

context-web:
	$(MAIN) context-web --symbol $(or $(SYMBOL),QQQ) $(ARGS)

# Legacy Tkinter context window, archived in vault/ (fallback).
context-win:
	$(MAIN) context-window --symbol $(or $(SYMBOL),QQQ) $(FONTFLAG) $(ARGS)

replay-win:
	$(MAIN) replay $(DATEFLAG) $(FONTFLAG) $(ARGS)

replay-list:
	$(SCRIPTS)/gex_replay_window.py --symbol $(or $(SYMBOL),QQQ) --list

levels:
	$(SCRIPTS)/sr_levels.py --symbol $(or $(SYMBOL),QQQ) --gamma $(ARGS)

levels-test:
	$(SCRIPTS)/sr_levels.py --symbol $(or $(SYMBOL),QQQ) --test --days $(or $(DAYS),30) $(ARGS)

explain:
	$(SCRIPTS)/sr_explain.py --symbol $(or $(SYMBOL),QQQ) $(ARGS)

# ---------------------------------------------------------------------------
# Study
# ---------------------------------------------------------------------------
backtest:
	$(MAIN) backtest $(ARGS)

journal:
	$(MAIN) journal stats $(ARGS)

# Power-hour study: canonical clean 1m GEX-ladder snapshot from the watch archive
#   make study-snapshot SYMBOL=QQQ DATE=2026-12-15
study-snapshot:
	poetry run python data/power_hour_study/snapshot_1m.py $(or $(SYMBOL),QQQ) $(DATE)
