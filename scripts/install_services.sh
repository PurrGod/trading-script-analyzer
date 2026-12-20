#!/usr/bin/env bash
#
# Install (or refresh) systemd --user units for the HEADLESS ScalpMaster
# services, so they no longer need a terminal window each and restart on crash:
#
#   scalpmaster-watch.service    one process, ONE ws/ndf-multi socket, a feed per
#                                symbol (replaces N `watch <sym>` windows)
#   scalpmaster-scanner.service  the level scanner (`:8765`)
#
# The GUI context windows stay windows — systemd cannot draw GTK. Detached
# panels already share the window's server, so only the window itself is left.
#
#   ./scripts/install_services.sh              # write + enable (no start)
#   ./scripts/install_services.sh --start      # write + enable + start now
#   ./scripts/install_services.sh --restart    # write + enable + restart now
#
# Override the ticker sets:
#   WATCH_SYMBOLS=QQQ,SPX,SPY ./scripts/install_services.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR"

PY="$(cd "$ROOT" && poetry env info --path | tail -1)/bin/python"
[ -x "$PY" ] || { echo "No venv python at $PY (run: poetry install)"; exit 1; }

# Vendor limit: ws/ndf-multi carries at most EIGHT tickers on one socket.
# Any additional ticker runs as its own single-symbol `watch --symbol SYM`
# process on the single-ticker ws/ndf endpoint (a SEPARATE allowance from the
# multi socket; never a second ws/ndf-multi, which the vendor closes with 1008).
WATCH_SYMBOLS="${WATCH_SYMBOLS:-QQQ,SPX,SPY,AAPL,MSFT,AMZN,GOOGL,META}"
WATCH_SINGLE_SYMBOLS="${WATCH_SINGLE_SYMBOLS:-TSLA}"
SCAN_SYMBOLS="${SCAN_SYMBOLS:-SPX,QQQ,SPY,MU,MSFT,AMD}"

write_unit() {
    local name="$1" desc="$2" exec_line="$3"
    cat > "$UNIT_DIR/$name" <<EOF
[Unit]
Description=$desc
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT
ExecStart=$PY $exec_line
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=10
# stdout/stderr go to the journal: journalctl --user -u $name -f
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF
    echo "  wrote $UNIT_DIR/$name"
}

echo "ScalpMaster user services"
echo "  venv python : $PY"
echo "  watch       : $WATCH_SYMBOLS"
echo "  watch single: $WATCH_SINGLE_SYMBOLS"
echo "  scanner     : $SCAN_SYMBOLS"
ALL_UNITS="scalpmaster-watch.service scalpmaster-scanner.service"
write_unit "scalpmaster-watch.service" \
    "ScalpMaster multi-symbol watch (one ws/ndf-multi socket)" \
    "-m src.runner.main watch --symbols $WATCH_SYMBOLS"
for sym in ${WATCH_SINGLE_SYMBOLS//,/ }; do
    low="$(printf '%s' "$sym" | tr '[:upper:]' '[:lower:]')"
    unit="scalpmaster-watch-${low}.service"
    write_unit "$unit" \
        "ScalpMaster single-symbol watch ($sym, single ws/ndf endpoint)" \
        "-m src.runner.main watch --symbol $sym"
    ALL_UNITS="$ALL_UNITS $unit"
done
write_unit "scalpmaster-scanner.service" \
    "ScalpMaster level scanner (:8765)" \
    "-m src.scanner --symbols $SCAN_SYMBOLS"

systemctl --user daemon-reload
# shellcheck disable=SC2086
systemctl --user enable $ALL_UNITS

case "${1:-}" in
    --start)   systemctl --user start   $ALL_UNITS ;;
    --restart) systemctl --user restart $ALL_UNITS ;;
esac

echo
echo "  status : systemctl --user status scalpmaster-watch scalpmaster-scanner"
echo "  logs   : journalctl --user -u scalpmaster-watch -f"
echo "  start  : systemctl --user start scalpmaster-watch scalpmaster-scanner"
echo "  stop   : systemctl --user stop scalpmaster-watch scalpmaster-scanner"
echo
echo "  Do NOT also run 'watch <sym>' / 'gexpub' for the same tickers: a second"
echo "  multi socket is closed with 1008."
