#!/usr/bin/env bash
# Run one job on the VPS the way every cron job must run: with ~/kite/.env
# loaded and the venv's interpreter (bare python3 lacks the dependencies).
#
#   run_job.sh [--heavy] script.py [args...]
#
# --heavy  wait for the machine-wide heavy-job lock first. The VPS has
#          956 MB; two scanners or a scanner plus a monthly screener at
#          once is how the swing scanner got OOM-killed. api.py takes the
#          same lock for dashboard-triggered scans.
#
# Output is appended to logs/<script>.log. A failure — including giving up
# on the lock — is sent to Telegram, because cron logs go unread.
set -uo pipefail

KITE_DIR="${KITE_DIR:-$HOME/kite}"
HEAVY_WAIT_SEC="${HEAVY_WAIT_SEC:-5400}"   # 90 min: covers a monthly screener

heavy=0
if [[ "${1:-}" == "--heavy" ]]; then heavy=1; shift; fi
script="${1:?usage: run_job.sh [--heavy] script.py [args...]}"
shift

cd "$KITE_DIR" || exit 1
set -a
# shellcheck disable=SC1091
source ./.env
set +a

name="$(basename "$script" .py)"
mkdir -p logs
log="logs/${name}.log"
lock="${HEAVY_JOB_LOCK:-$KITE_DIR/data/heavy_job.lock}"
mkdir -p "$(dirname "$lock")"

notify() {
    venv/bin/python - "$1" <<'PY' >>"$log" 2>&1 || true
import sys
import tg
tg.send(sys.argv[1])
PY
}

{
    echo "=== $(date -u '+%Y-%m-%d %H:%M:%S') UTC · $script $* ==="
    [[ $heavy == 1 ]] && echo "waiting for heavy-job lock ($lock)"
} >>"$log"

if [[ $heavy == 1 ]]; then
    # flock holds the lock for the life of the python process only.
    flock -w "$HEAVY_WAIT_SEC" -E 75 "$lock" venv/bin/python -u "$script" "$@" >>"$log" 2>&1
else
    venv/bin/python -u "$script" "$@" >>"$log" 2>&1
fi
rc=$?

echo "=== exit $rc · $(date -u '+%Y-%m-%d %H:%M:%S') UTC ===" >>"$log"
if [[ $rc == 75 && $heavy == 1 ]]; then
    notify "⏳ $name did not run: waited $((HEAVY_WAIT_SEC / 60)) min for another heavy job to finish. See $log on the VPS."
elif [[ $rc != 0 ]]; then
    notify "❌ $name exited $rc on the VPS. See $log."
fi
exit "$rc"
