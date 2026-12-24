#!/bin/bash
# Starts the program if it is not running and opens its page. It closes itself an hour after the page was closed.
cd "$(dirname "$0")/.." || exit 1
url=http://127.0.0.1:8765
ready() { curl -fs -m 5 "$url/api/docs/ping" >/dev/null 2>&1; }
if ! ready; then
  mkdir -p logs
  nohup .venv/bin/python dashboard/app.py --documents --no-browser --idle-exit >logs/app.log 2>&1 </dev/null &
  for _ in $(seq 1 120); do
    ready && break
    sleep 0.5
  done
fi
if ! ready; then
  tail -3 logs/app.log
  exit 1
fi
open "$url/documents"
