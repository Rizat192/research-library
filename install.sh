#!/bin/bash
# macOS: installs or updates everything and puts the "Мои документы" app on the Desktop. Safe to run again.
#   curl -fsSL https://raw.githubusercontent.com/Rizat192/research-library/main/install.sh -o /tmp/library-install.sh && bash /tmp/library-install.sh
# Needs no git, Python, Homebrew or password. Documents and corrections are never touched.
set -eo pipefail
ZIP="https://github.com/Rizat192/research-library/archive/refs/heads/${LIBRARY_BRANCH:-main}.zip"

own_python() { # inside this folder: nothing in the system changes, and system updates cannot break it
  export UV_PYTHON_INSTALL_DIR="$PWD/.python"
  if [ ! -x .uv/uv ]; then
    curl -fsSL https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="$PWD/.uv" sh >&2
  fi
  .uv/uv python install --no-bin 3.13 >&2
  .uv/uv python find --managed-python 3.13
}

main() {
  local here dir tmp py
  here=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)
  if [ -f "$here/install.py" ] && [ "$1" != "--update" ]; then
    dir=$here
  else
    dir=${LIBRARY_DIR:-$HOME/research-library}
    [ -f "$here/install.py" ] && dir=$here
    echo "1/4 Загружаю программу в $dir"
    tmp=$(mktemp -d)
    curl -fsSL "$ZIP" -o "$tmp/library.zip"
    unzip -q "$tmp/library.zip" -d "$tmp"
    mkdir -p "$dir"
    cp -R "$tmp"/research-library-*/. "$dir"/
    rm -rf "$tmp"
  fi
  cd "$dir"
  if [ ! -x .venv/bin/python ]; then
    echo "2/4 Готовлю Python"
    rm -rf .venv
    py=$(own_python)
  else
    py=.venv/bin/python
  fi
  echo "3/4 Устанавливаю части программы и модели (около 1 ГБ, несколько минут)"
  if ! "$py" install.py --documents; then
    rm -f .mcp.json # not finished: the next start installs again
    echo "ОШИБКА: установка не закончилась. Проверьте интернет и запустите ещё раз." >&2
    exit 1
  fi
  if [ "$(uname)" = Darwin ]; then
    echo "4/4 Создаю значок"
    bash mac/make_app.sh
  fi
  # a running program goes on with the new version
  curl -fs -m 5 -X POST http://127.0.0.1:8765/api/restart >/dev/null 2>&1 || true
  echo "ГОТОВО: $dir"
}

main "$@"
exit
