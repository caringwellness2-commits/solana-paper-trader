#!/usr/bin/env bash
# GitHub Actions entrypoint (see .github/workflows/paper-trader.yml). PAPER trading only.
# Runs the worker loop until DEADLINE_S, restarting it if it dies, then persists data.
set -u
cd "$(dirname "$0")"
mkdir -p logs data
# continue from the published portfolio (root state.json is the source of truth between runs)
[ -f ../state.json ] && cp ../state.json state.json
DEADLINE=$(( $(date +%s) + ${DEADLINE_S:-20700} ))
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  LEFT=$(( DEADLINE - $(date +%s) ))
  timeout "$LEFT" python3 run_loop.py >> logs/loop.out 2>&1
  echo "$(date -u +%FT%TZ) run_loop exited ($?)" >> logs/loop.log
  sleep 2
done
python3 publisher.py || true
python3 persist.py || true
tail -n 30 logs/loop.log || true
