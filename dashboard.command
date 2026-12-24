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
    echo "Не найден Python 3.11 или новее. Сейчас откроется страница загрузки: установите его и откройте этот файл ещё раз."
    open "https://www.python.org/downloads/macos/"
    exit 1
  fi
  echo "Первая установка: 5-15 минут, нужен интернет. Окно не закрывайте."
  if ! "$p" install.py --documents; then
    rm -f .mcp.json  # not finished: the next start installs again
    echo "Установка не закончилась. Проверьте интернет и откройте этот файл ещё раз."
    exit 1
  fi
fi
echo "Программа работает. Страница открывается в браузере. Чтобы закончить, закройте это окно."
exec .venv/bin/python dashboard/app.py --documents "$@"
