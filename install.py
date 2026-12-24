"""One-time setup for macOS, Linux and Windows: python3 install.py

Creates .venv, installs the requirements, writes .mcp.json and .claude/launch.json with the paths of
this computer (files that exist are kept) and creates an empty library.

--documents (used by dashboard.command): also downloads what reading scans needs and turns on search in Russian
and other languages, so that everything works offline afterwards.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def write_once(path, data):
    if path.exists():
        print("kept   ", path.relative_to(ROOT))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("written", path.relative_to(ROOT))


def main():
    if sys.version_info < (3, 11):
        sys.exit("Python 3.11 or newer is needed, this is %s. On a Mac: brew install python@3.13, "
                 "then python3.13 install.py" % sys.version.split()[0])
    if not VENV_PY.exists():
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    subprocess.run([str(VENV_PY), "-m", "pip", "install", "--disable-pip-version-check",
                    "-r", str(ROOT / "requirements.txt")], check=True)
    py = VENV_PY.as_posix()
    write_once(ROOT / ".mcp.json", {"mcpServers": {"research-kb": {
        "command": py, "args": [(ROOT / "mcp_server" / "server.py").as_posix()], "env": {"PYTHONUTF8": "1"}}}})
    write_once(ROOT / ".claude" / "launch.json", {"version": "0.0.1", "configurations": [{
        "name": "dashboard", "runtimeExecutable": py, "runtimeArgs": ["dashboard/app.py", "--no-browser"], "port": 8765}]})
    subprocess.run([str(VENV_PY), "-c", "from research_kb.store import ResearchStore; ResearchStore()"], cwd=str(ROOT), check=True)
    if "--documents" in sys.argv:
        subprocess.run([str(VENV_PY), "-c", "from research_kb.documents import ensure_tessdata; from research_kb.ocr_cyrillic import ensure_model; "
                        "ensure_tessdata(); ensure_model()"], cwd=str(ROOT), check=True)
        subprocess.run([str(VENV_PY), "cli.py", "search-model", "multilingual"], cwd=str(ROOT), check=True)
        subprocess.run([str(VENV_PY), "-c", "from research_kb.store import ResearchStore; ResearchStore().embedder.embed_query('a')"], cwd=str(ROOT), check=True)
    print("\nReady. Dashboard: %s dashboard/app.py" % VENV_PY.relative_to(ROOT).as_posix())


if __name__ == "__main__":
    main()
