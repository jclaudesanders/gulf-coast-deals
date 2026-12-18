#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"

usage() {
  cat <<'EOF'
Usage: ./manage.sh <command> [args...]

Commands:
  import        Import Walmart/Sam's Club CSV, XLSX & text receipts from data/receipts/
  run           Run collectors, matcher, pruning, regenerate index.html, and send daily iMessage summary
                (supports --fixtures, --only rss_deals, --no-imessage, --no-html)
  report        Print compact (<25 lines) summary of net gas, Azure winners, coupons, and big deals
  basket        Print Azure Standard drop-cutoff basket & estimated dollar savings
  html          Generate public index.html + personal private.html to iCloud Drive & data/
  publish       Publish public index.html to GitHub Pages repo docs/index.html (commit & push if changed)
  check-alerts  Poll fast feeds and push brand-new high-signal deals via ntfy.sh (tracks alerted_at)
  ntfy-summary  Push concise daily summary report via ntfy.sh with GitHub Pages Click link
  health-check  Alert via ntfy.sh if total extracted deals or flyers dropped to 0
  notify-test   Send a test ping via both osascript iMessage and ntfy.sh
  test          Run unit test suite
EOF
}

CMD="${1:-}"
if [[ -z "$CMD" ]]; then
  usage
  exit 1
fi
shift || true

case "$CMD" in
  import)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" import "$@"
    ;;
  run)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" run "$@"
    ;;
  report)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" report "$@"
    ;;
  basket)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" basket "$@"
    ;;
  html)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" html "$@"
    ;;
  publish)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" publish "$@"
    ;;
  check-alerts)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" check-alerts "$@"
    ;;
  ntfy-summary)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" ntfy-summary "$@"
    ;;
  health-check)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" health-check "$@"
    ;;
  notify-test)
    exec "$PYTHON_BIN" "$SCRIPT_DIR/pipeline.py" notify-test "$@"
    ;;
  test)
    exec "$PYTHON_BIN" -m unittest discover -s "$SCRIPT_DIR/tests" -v "$@"
    ;;
  -h|--help|help)
    usage
    exit 0
    ;;
  *)
    echo "Unknown command: $CMD" >&2
    usage
    exit 1
    ;;
esac
