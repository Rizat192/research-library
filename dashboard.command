#!/bin/bash
# macOS, for a start from Terminal: installs on the first run, then opens the page. Usually the app icon is used instead.
cd "$(dirname "$0")" || exit 1
if [ ! -f .mcp.json ] || [ ! -x .venv/bin/python ]; then
  bash install.sh || exit 1
fi
exec .venv/bin/python dashboard/app.py --documents "$@"
