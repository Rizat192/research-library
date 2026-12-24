"""Fresh install, end to end: an own PDF goes in through the command line and shows up in the dashboard.

Run in a new clone after install.py: .venv/bin/python tests/smoke.py
"""
import json
import subprocess
import sys
import tempfile
import time
import urllib.parse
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


def post(path, body):
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data=body, headers={"X-Library": "1"}), timeout=60) as r:
        return json.loads(r.read())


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

        page = pymupdf.open().new_page()
        page.insert_htmlbox((60, 60, 540, 400), "<p style='font-size:14px'>ДОГОВОР АРЕНДЫ СКЛАДА</p><p style='font-size:14px'>Арендатор платит неустойку 48,5 тенге за каждый день просрочки.</p><p style='font-size:14px'>Подписан 31.02.2024 года.</p>")
        name, data = "Договор.png", page.get_pixmap(dpi=200).tobytes("png")
        if sys.platform == "darwin":  # a photo from an iPhone
            with tempfile.TemporaryDirectory() as tmp:
                png, heic = Path(tmp) / "a.png", Path(tmp) / "a.heic"
                png.write_bytes(data)
                if subprocess.run(["sips", "-s", "format", "heic", str(png), "--out", str(heic)], capture_output=True).returncode == 0:
                    name, data = "Договор.heic", heic.read_bytes()
        doc_id = post("/api/docs/upload?name=" + urllib.parse.quote(name), data)["id"]
        started = time.time()
        while get("/api/docs")[0]["status"] in ("waiting", "reading") and time.time() - started < 300:
            time.sleep(1)
        state = get("/api/docs")[0]
        assert state["status"] == "ready" and state["to_check"] == 1, state
        assert "неустойку" in get(f"/api/docs/text?id={doc_id}", raw=True).decode()
        assert get(f"/api/docs/page?id={doc_id}&no=1", raw=True)[:2] == b"\xff\xd8"
        rec = get(f"/api/docs/item?id={doc_id}")["pages"][0]["lines"]
        i, j = next((i, j) for i, ln in enumerate(rec) for j, w in enumerate(ln) if "why" in w)
        assert post("/api/docs/correct", json.dumps({"id": doc_id, "page": 0, "line": i, "word": j, "text": "29.02.2024"}).encode())["left"] == 0
        post("/api/docs/remove", json.dumps({"id": doc_id}).encode())
        assert doc_id not in [d["id"] for d in get("/api/docs")]
        print(f"scan {name}: read in {time.time() - started:.0f} s, corrected, removed: ok")
    finally:
        srv.terminate()
        srv.wait(10)


if __name__ == "__main__":
    main()
