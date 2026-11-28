#!/usr/bin/env bash
# One command to (re)start everything, idempotent: starts the guard if not running; the guard
# starts/restarts the supervisor loop (trader, publisher, scout, recorder, tuner). PAPER only.
# Passes GITHUB_TOKEN_PAPER_TRADER through from the environment (or optional ./secrets.env).
cd "$(dirname "$0")" || exit 1
mkdir -p logs data
# The bots now run on GitHub Actions. Starting the box copy too would double-write state.json.
if [ -f MOVED_TO_ACTIONS ] && [ "${FORCE_BOX:-0}" != "1" ]; then
  echo "bots run on GitHub Actions (MOVED_TO_ACTIONS present); not starting box workers."
  echo "Fallback only if Actions is down: rm MOVED_TO_ACTIONS (or FORCE_BOX=1 ./start.sh)"; exit 0
fi
[ -f secrets.env ] && . ./secrets.env
GP=logs/guard.pid
if [ -f "$GP" ] && kill -0 "$(cat "$GP")" 2>/dev/null && grep -q guard.py "/proc/$(cat "$GP")/cmdline" 2>/dev/null; then
  echo "guard already running (pid $(cat "$GP")); loop pid $(cat logs/loop.pid 2>/dev/null)"; exit 0
fi
export GITHUB_TOKEN_PAPER_TRADER="${GITHUB_TOKEN_PAPER_TRADER:-}"
nohup setsid python3 guard.py >> logs/guard.out 2>&1 < /dev/null &
echo $! > "$GP"
sleep 3
echo "guard started (pid $(cat "$GP")); loop pid $(cat logs/loop.pid 2>/dev/null)"
