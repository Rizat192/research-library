#!/bin/bash
# macOS: double-click in Finder. Installs on the first run, then opens the dashboard.
cd "$(dirname "$0")" || exit 1
if [ ! -f .mcp.json ] || [ ! -x .venv/bin/python ]; then
  for py in python3.14 python3.13 python3.12 python3.11 python3; do
    p=$(command -v "$py" || ls "/opt/homebrew/bin/$py" "/usr/local/bin/$py" 2>/dev/null | head -1)
    [ -n "$p" ] && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null && break
    p=""
  done
  if [ -z "$p" ]; then
    echo "Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/ and open this file again."
    exit 1
  fi
  "$p" install.py || exit 1
fi
exec .venv/bin/python dashboard/app.py "$@"
