#!/usr/bin/env bash
# GitHub Actions entrypoint (see .github/workflows/paper-trader.yml). PAPER trading only.
# Runs the worker loop until DEADLINE_S, then persists. On SIGTERM (cancel or
# timeout) we still publish+persist so a cancelled run does not lose data.
set -u
cd "$(dirname "$0")"
mkdir -p logs data
# continue from the published portfolio (root state.json is the source of truth between runs)
[ -f ../state.json ] && cp ../state.json state.json

SAVED=0
save_state() {
  if [ "$SAVED" -eq 1 ]; then
    return
  fi
  SAVED=1
  echo "$(date -u +%FT%TZ) shutdown: publishing and persisting" >> logs/loop.log
  python3 publisher.py || true
  python3 persist.py || true
}

term() {
  echo "$(date -u +%FT%TZ) SIGTERM/INT: stopping loop, then persist" >> logs/loop.log
  if [ -n "${LOOP_PID:-}" ]; then
    kill -TERM "$LOOP_PID" 2>/dev/null || true
    for _ in $(seq 1 20); do
      kill -0 "$LOOP_PID" 2>/dev/null || break
      sleep 1
    done
    kill -KILL "$LOOP_PID" 2>/dev/null || true
    wait "$LOOP_PID" 2>/dev/null || true
  fi
  save_state
  exit 0
}
trap term TERM INT
trap save_state EXIT

# run_loop honours DEADLINE_S itself (leaves a persist buffer). Do not wrap it
# in timeout(1), which can SIGKILL the process group before this trap persists.
DEADLINE_S="${DEADLINE_S:-20700}"
export DEADLINE_S
python3 run_loop.py >> logs/loop.out 2>&1 &
LOOP_PID=$!
wait "$LOOP_PID" || true
echo "$(date -u +%FT%TZ) run_loop exited ($?)" >> logs/loop.log
save_state
tail -n 30 logs/loop.log || true
