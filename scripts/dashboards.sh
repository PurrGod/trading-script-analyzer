#!/usr/bin/env bash
#
# Launch the dashboards in their own terminal windows.
#
#   ./scripts/dashboards.sh            # QQQ, default windows
#   ./scripts/dashboards.sh SPY        # SPY instead
#   ./scripts/dashboards.sh QQQ,SPY,NVDA   # multi-symbol: one gexpub + one window each
#   ./scripts/dashboards.sh QQQ --tui  # terminal dashboards, current window
#
# What opens:
#   1. watch            — the signaler. MUST run: it owns the GEX connection.
#   2. signal_dashboard — signal cards
#   3. context_web      — macro, headlines, AI read + candle chart + GEX ladder
#
# The GEX dashboard now lives inside the context window (chart + aligned gamma
# ladder + GEX read), so no separate gex window is launched. It is still
# available on its own via `gexwin` / `make gex-win`.
#
# Only `watch` talks to the GEX API. Everything else reads shared files.

set -euo pipefail

SYMBOL="${1:-QQQ}"
MODE="${2:-}"
cd "$(dirname "$0")/.."

# ── helpers ───────────────────────────────────────────────────────────────
spawn() {
    # $1 = window title, rest = command
    local title="$1"; shift
    local cmd="$*"
    local line="cd $(pwd) && $cmd; echo; echo '[$title closed] press Enter…'; read"

    for term in gnome-terminal xterm alacritty kitty konsole; do
        if command -v "$term" >/dev/null 2>&1; then
            case "$term" in
                gnome-terminal) "$term" --title "$title" -- bash -c "$line" & ;;
                kitty)          "$term" --title "$title" bash -c "$line" & ;;
                *)              "$term" -T "$title" -e bash -c "$line" & ;;
            esac
            return 0
        fi
    done
    echo "No terminal emulator found (tried gnome-terminal, xterm, alacritty, kitty, konsole)."
    return 1
}

# spawn_gui() — launch a Tkinter app with NO terminal wrapper.
#
# A terminal wrapper means the GUI is a child of that terminal's bash, so
# closing the terminal (or the bash exiting) SIGHUPs the window away. Running
# detached with setsid gives a real standalone window, and output goes to a
# log file instead of a console that does not exist.
spawn_gui() {
    local title="$1"; shift
    local cmd="$*"
    local slug
    slug="$(echo "$title" | tr -cs 'A-Za-z0-9' '_' | sed 's/^_*//; s/_*$//')"
    local log="/tmp/scalpmaster_${slug}.log"

    ( cd "$(pwd)" &&       setsid nohup bash -c "exec $cmd" >"$log" 2>&1 & ) || {
        echo "  failed to launch $title — see $log"
        return 1
    }
    echo "  $title  (log: $log)"
}

hr() { printf '─%.0s' {1..64}; echo; }

# ── multi-symbol mode: one gexpub process + a context window per symbol ────
# The vendor serves one ticker per socket and caps concurrency, so several
# `watch` processes fight over it. `gexpub` holds them all in one process.
if [[ "$SYMBOL" == *","* ]]; then
    hr; echo "  Multi-symbol GEX: $SYMBOL"; hr
    echo "  gexpub   (one process owns the GEX streams for every ticker)"
    spawn "gexpub $SYMBOL" \
        "poetry run python -m src.runner.main gexpub --symbols $SYMBOL"
    sleep 6
    IFS=',' read -ra SYS <<< "$SYMBOL"
    for s in "${SYS[@]}"; do
        s="$(echo "$s" | tr -d ' ')"
        spawn_gui "context $s" \
            "poetry run python -m src.runner.main context-web --symbol $s --interval 20"
    done
    echo
    hr
    echo "  gexpub keeps every stream; each context window reads its own"
    echo "  data/gex_live_<SYM>.json. Do NOT also run watch for these symbols."
    hr
    exit 0
fi

# ── terminal mode: run in this window, watch in foreground ────────────────
if [[ "$MODE" == "--tui" ]]; then
    echo "Terminal mode — dashboards in this window, signals below."
    echo "Start the others in separate terminals if you want them side by side."
    echo
    echo "  GEX:      poetry run python scripts/gex_dashboard.py --symbol $SYMBOL --interval 5"
    echo "  CONTEXT:  poetry run python scripts/live_context.py --ai --interval 20"
    echo "  (or, for windows:  python -m src.runner.main gex-window / context-web)"
    echo
    hr
    exec poetry run python -m src.runner.main watch --symbol "$SYMBOL" --tui
fi

# ── window mode ───────────────────────────────────────────────────────────
hr
echo "  Launching dashboards for $SYMBOL"
hr

# 1. The signaler — must start first so it can claim the GEX connection.
echo "  1/3  watch            (owns the GEX connection)"
spawn "watch $SYMBOL" \
    "poetry run python -m src.runner.main watch --symbol $SYMBOL"

# Give watch a moment to connect and write the first shared state.
sleep 6

# 2-3. GUI windows — launched detached, no terminal wrapper.
echo "  2/3  signals window"
spawn_gui "signals $SYMBOL" \
    "poetry run python -m src.runner.main signals-window --symbol $SYMBOL"

echo "  3/3  context window (native web; includes the GEX ladder + chart)"
spawn_gui "context $SYMBOL" \
    "poetry run python -m src.runner.main context-web --symbol $SYMBOL --interval 20"

echo
hr
echo "  watch  runs in its own terminal (it is a scrolling feed)."
echo "  The other two are standalone windows — nothing to close behind them."
echo "  Closing a window stops that dashboard. watch keeps the GEX connection."
hr
