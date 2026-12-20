# shell.sh — short commands for ScalpMasterV3.
#
#   source shell.sh          # for this terminal
#   echo 'source ~/projects/trading-script-analyzer/shell.sh' >> ~/.bashrc   # persistent
#
# These are shell FUNCTIONS, not aliases, so they accept real flags:
#
#   watch                 QQQ live signal feed
#   watch TSLA            TSLA live signal feed
#   watch TSLA --tui      in-place terminal dashboard
#
# The first argument is the symbol; everything after it is passed straight
# through to the underlying command. That is what `make watch --symbol qqq`
# cannot do — make eats --symbol before the recipe runs.

# Directory containing this file, so the functions work from anywhere.
_SP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-${(%):-%x}}")" && pwd)"
export SM_ROOT="$_SP_ROOT"

_sm_poetry() { ( cd "$SM_ROOT" && poetry run "$@" ); }

# _sm_symbol "$@" -> prints the first arg if it looks like a ticker, else QQQ.
_sm_symbol() {
    case "${1:-}" in
        ''|--*|-*) echo QQQ ;;
        *)         echo "$1" ;;
    esac
}

# _sm_rest "$@" -> everything after the first arg (if it was a ticker).
_sm_rest() {
    case "${1:-}" in
        ''|--*|-*) shift 0 ;;
        *)         shift ;;
    esac
    echo "$@"
}

# ── signals ────────────────────────────────────────────────────────────────
watch() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main watch --symbol "$sym" $(_sm_rest "$@")
}

# Several GEX sections (ladder + GEX + chart) in ONE window from ONE server:
# SPX and QQQ fixed, plus a symbol you pick in the window. Only vendor-supported
# tickers can be a live section (AMD/MU have no vendor GEX feed).
sections() {
    local syms="${1:-SPX,QQQ}"; [ "$#" -gt 0 ] && shift
    _sm_poetry python -m src.runner.main context-multi --symbols "$syms" "$@"
}

# Signal feed + GEX publisher for SEVERAL tickers in ONE process on ONE
# ws/ndf-multi socket (vendor: one multi socket per key, <=8 tickers; MU/AMD not
# streamable). Replaces N `watch <sym>` processes. Do NOT also run gexpub/watch
# for the same tickers — a second multi socket is closed with 1008.
watchm() {
    local syms="${1:-QQQ,SPX,SPY}"; [ "$#" -gt 0 ] && shift
    _sm_poetry python -m src.runner.main watch --symbols "$syms" "$@"
}

# GEX/NDF for up to 8 tickers from ONE process on ONE multi socket (no signal
# feed). gexpub owns the per-key multi socket; watch keeps per-ticker sockets.
# Single names get NDF here (GEX fields null); MU/AMD are not vendor-streamable.
gexpub() {
    local syms="${1:-QQQ,SPY,NVDA}"
    [ "$#" -gt 0 ] && shift
    _sm_poetry python -m src.runner.main gexpub --symbols "$syms" "$@"
}

# Backfill a session you didn't collect live: ladder + NDF/FEP/premium flows.
#   backfill QQQ,SPY,NVDA --days 1 --force   (--force overwrites a partial day)
backfill() {
    local syms="${1:-QQQ,SPY,NVDA}"
    [ "$#" -gt 0 ] && shift
    _sm_poetry python scripts/gex_backfill.py --symbols "$syms" "$@"
}

# Backfill index candles (SPX/NDX/DJI/RUT) from iTick for the replay chart.
#   indexfill SPX                       (last 30 days)
#   indexfill SPX --start 2026-11-16 --end 2026-12-09
indexfill() { _sm_poetry python scripts/itick_backfill.py "$@"; }

# Level scanner: break/retest/reject alerts vs GEX + technical levels (needs market hours).
#   scanner                      default watchlist, evaluates 09:30-16:00 ET
#   scanner --symbols SPX,MU     subset; --always-on to test outside hours
#   curl -s localhost:8765/alerts
scanner() { _sm_poetry python -m src.scanner "$@"; }

# Cache a Webull OPRA 0DTE chain for the replay viewer (no Databento needed).
#   wbchain QQQ                today's 0DTE
#   wbchain SPX --window 30 --days 5
wbchain() { local sym; sym="$(_sm_symbol "$@")"; _sm_poetry python scripts/wb_chain.py "$sym" $(_sm_rest "$@"); }

# ── GEX ────────────────────────────────────────────────────────────────────
checkbars() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python scripts/check_webull.py --symbol "$sym" $(_sm_rest "$@")
}

# Is `watch` alive and is the bar cache complete? The two things that look
# like strategy bugs and are not.
checkdata() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python scripts/check_data.py "$sym" $(_sm_rest "$@")
}

gex() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main gex --symbol "$sym" $(_sm_rest "$@")
}

# Tick side-semantics evidence (aggressor vs passive); gates tick CVD.
checkticks() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python scripts/check_ticks.py --symbol "$sym" $(_sm_rest "$@")
}

# Rule-based GEX alerts in the terminal, driven by watch's shared state.
alerts() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python scripts/gex_alerts.py --symbol "$sym" $(_sm_rest "$@")
}

# How many forward-return labels exist, and are they ready to validate?
outcomes() { _sm_poetry python scripts/outcomes_report.py "$@"; }

# Label the signals already in the audit log from cached bars (no live needed).
backfill() { _sm_poetry python scripts/backfill_outcomes.py "$@"; }

# Did YOUR selection (taken) beat the mechanical signals (skipped)?
taken() { _sm_poetry python scripts/taken_report.py "$@"; }

# Does volume quality separate outcomes? Reads the collected labels.
voltest() { _sm_poetry python scripts/volume_quality_test.py "$@"; }

# Did the lagging regime skip profitable trend-change breakouts?
regimetest() { _sm_poetry python scripts/regime_lag_test.py "$@"; }

# Live gamma ladder window.
gexwin() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main gex-window --symbol "$sym" $(_sm_rest "$@")
}

# Separate weekly-context window; existing intraday gexwin is unchanged.
gexweek() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main gex-weekly-window --symbol "$sym" $(_sm_rest "$@")
}

weeklycollect() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main gex-weekly-collect --symbol "$sym" $(_sm_rest "$@")
}

# Study a past session.  replay 2026-10-22   |   replay 2026-10-22 --span 12
replay() {
    local day="${1:-}"; [ -n "$day" ] && shift
    _sm_poetry python -m src.runner.main replay ${day:+--date "$day"} "$@"
}

# Which dates can be replayed (local GEX archive first, then vendor history).
replaylist() { _sm_poetry python scripts/gex_replay_window.py --symbol "${1:-QQQ}" --list; }

# ── context / brief ────────────────────────────────────────────────────────
# Primary: native web window (GTK+WebKit, lightweight-charts). context-tk is
# the archived Tkinter fallback (vault/live_context_window_tk.py).
# Symbol-first like the other shortcuts: context QQQ --no-ai.
context() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main context-web --symbol "$sym" $(_sm_rest "$@")
}
contextwin() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main context-web --symbol "$sym" $(_sm_rest "$@")
}
# Web replay window (ladder + chart + GEX over a stored session).
#   replayweb QQQ --date 2026-12-04
replayweb() { _sm_poetry python -m src.runner.main replay-web "$@"; }
# Swing positioning window (expiry-selected gamma/delta exposure by strike).
#   swingweb SPX
swingweb() { _sm_poetry python -m src.runner.main swing-web "$@"; }
context-tk() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main context-window --symbol "$sym" $(_sm_rest "$@")
}
# Daily S/R levels: levels QQQ | levels SPY --test --days 30
levels()    { _sm_poetry python scripts/sr_levels.py --symbol "${1:-QQQ}" $(_sm_rest "$@"); }
# Why a zone mattered: explain QQQ --date 2026-11-16 --price 660
explain()   { _sm_poetry python scripts/sr_explain.py --symbol "${1:-QQQ}" $(_sm_rest "$@"); }
brief()     { _sm_poetry python -m src.runner.main brief "$@"; }
premarket() { _sm_poetry python -m src.runner.main brief --no-ai --no-save "$@"; }

# ── pipeline / study ───────────────────────────────────────────────────────
run()      { _sm_poetry python -m src.runner.main run "$@"; }
serve()    { _sm_poetry python -m src.runner.main serve "$@"; }
backtest() { _sm_poetry python -m src.runner.main backtest "$@"; }
journal()  { _sm_poetry python -m src.runner.main journal "$@"; }

orb() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main orb --symbol "$sym" $(_sm_rest "$@")
}

# ── windows ────────────────────────────────────────────────────────────────
signals() {
    local sym; sym="$(_sm_symbol "$@")"
    _sm_poetry python -m src.runner.main signals-window --symbol "$sym" $(_sm_rest "$@")
}

windows() {
    local sym; sym="$(_sm_symbol "$@")"
    ( cd "$SM_ROOT" && bash scripts/dashboards.sh "$sym" $(_sm_rest "$@") )
}

# ── dev ────────────────────────────────────────────────────────────────────
# Named smtest/smlint because `test` and `lint` are too easy to shadow.
smtest() { _sm_poetry pytest -q "$@"; }
smlint() { _sm_poetry ruff check src/ tests/ "$@"; }

# ── help ───────────────────────────────────────────────────────────────────
smhelp() {
    cat <<'EOF'

  ScalpMasterV3 — shell shortcuts        (flags pass straight through)

  LIVE
    watch      [SYM] [flags]   signal feed + GEX publisher    watch TSLA --tui
    gexpub     [SYMS]          GEX/NDF ≤8 tickers, 1 socket   gexpub SPY,AAPL,MSFT,NVDA
    watchm     [SYMS]          signals ≤8 tickers, 1 socket    watchm QQQ,SPX
    sections   [SYMS]          3 GEX sections, 1 window/server sections SPX,QQQ
    backfill   [SYMS]          re-pull GEX+NDF for a past day  backfill QQQ,SPY,NVDA
    indexfill  [SYM]           iTick index candles for replay  indexfill SPX
    alerts     [SYM]           rule-based GEX alerts          alerts QQQ
    scanner    [flags]         level scanner: approach + 5m    scanner --symbols SPX,MU
                               reject/hold vs GEX walls,      scanner --help
                               top gamma bars, OI, your levels
    scanner levels list|add|rm your manual levels             scanner levels add MU 770
    orb        [SYM]           opening-range breakout         orb QQQ --replay
    run                        Alpaca/Gemini pipeline         run
    serve                      FastAPI control plane          serve --port 8080

  GAMMA
    gex        [SYM]           one-shot GEX snapshot          gex QQQ
    gexwin     [SYM]           gamma ladder window            gexwin QQQ
    gexweek    [SYM]           cached weekly GEX + NDF window  gexweek QQQ
    weeklycollect [SYM]        one-shot weekly cache bootstrap weeklycollect QQQ
    windows    [SYM]           all four windows at once       windows QQQ

  PRE-MARKET / CONTEXT
    brief                      premarket brief, AI read       brief
    premarket                  gapper scan, no AI             premarket
    context                    macro / flow / AI web window   context
                                                             (contextwin = same)
    context-tk                 archived Tkinter fallback      context-tk --ai

  SESSIONS
    signals    [SYM]           signal cards window            signals QQQ
    replay     <DATE> [flags]  study a past GEX session       replay 2026-11-03
    replaylist [SYM]           dates you can replay           replaylist QQQ

  DATA / RESEARCH
    checkdata  [SYM]           is watch alive, bars complete  checkdata QQQ
    checkbars  [SYM] [flags]   Webull shadow validation       checkbars QQQ --ticks
    checkticks [SYM]           tick side-semantics            checkticks QQQ
    outcomes                   labels collected + quality     outcomes
    backfill                   label old signals from bars    backfill
    taken                      your takes vs mechanical       taken
    voltest                    volume vs outcome test         voltest
    regimetest                 is the regime gate too laggy   regimetest
    backtest                   bars through the engine        backtest --help
    journal                    trade journal stats            journal stats

  DEV
    smtest                     pytest                         smtest -k gex
    smlint                     ruff check src/ tests/         smlint

  Default symbol is QQQ. The symbol is the first argument only if it is not
  a flag:  watch TSLA --tui   ·   replay 2026-11-03 --span 12

EOF
}

# Deliberately silent: ~/.bashrc is sourced on every new shell AND by
# `source ~/.bashrc` while working, so a message here would repeat constantly.
# The functions are self-documenting via `smhelp`.
