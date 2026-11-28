#!/usr/bin/env bash
# Stops the guard first (so it doesn't restart the loop), then the loop and its workers.
cd "$(dirname "$0")" || exit 1
for f in logs/guard.pid logs/loop.pid; do
  if [ -f "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; then
    pid=$(cat "$f"); kill -- -"$(ps -o pgid= "$pid" | tr -d ' ')" 2>/dev/null || kill "$pid"; echo "stopped $f ($pid)"
  fi
  rm -f "$f"
done
