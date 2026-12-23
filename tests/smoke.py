"""Fresh install, end to end: an own PDF goes in through the command line and shows up in the dashboard.

Run in a new clone after install.py: .venv/bin/python tests/smoke.py
"""
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
PORT = 8799
BASE = f"http://127.0.0.1:{PORT}"


def get(path, raw=False):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        body = r.read()
    return body if raw else json.loads(body)


def main():
    if list((ROOT / "papers").glob("*.md")):
        sys.exit("This check is for an empty library only.")
    srv = subprocess.Popen([sys.executable, "dashboard/app.py", "--no-browser", "--serve", "--port", str(PORT)], cwd=ROOT)
    try:
        for _ in range(60):
            try:
                get("/", raw=True)
                break
            except OSError:
                time.sleep(0.5)
        assert get("/api/papers") == [], "a new library must be empty"
        for p in ("/app.js", "/style.css", "/api/library-graph", "/api/citations-graph", "/api/bookshelf", "/api/calls", "/api/cross-tier"):
            get(p, raw=True)
        print("empty dashboard: ok")

        with tempfile.TemporaryDirectory() as tmp:
            doc = pymupdf.open()
            text = "Snowmelt raises rivers in spring, and a gauge records the level every day. " * 12
            for title in ("Snowmelt Floods on Steppe Rivers\n\nAbstract", "1 Introduction", "2 Method", "3 Results"):
                page = doc.new_page()
                page.insert_text((72, 72), title.split("\n")[0], fontsize=18)
                page.insert_textbox((72, 100, 520, 700), text, fontsize=11)
            pdf = Path(tmp) / "snowmelt.pdf"
            doc.save(pdf)
            subprocess.run([sys.executable, "cli.py", "ingest", str(pdf), "--tag", "smoke"], cwd=ROOT, check=True)
        papers = get("/api/papers")
        assert len(papers) == 1, papers
        assert get("/api/paper?id=" + papers[0]["id"])["sections"], "no sections"
        for mode in ("bm25", "hybrid"):
            assert "snowmelt" in json.dumps(get(f"/api/search?q=snowmelt&mode={mode}&scope=all&k=5")).lower(), mode
        print("own PDF, dashboard and search: ok")
    finally:
        srv.terminate()
        srv.wait(10)


if __name__ == "__main__":
    main()
