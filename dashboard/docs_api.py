"""The Documents page: upload, reading in the background, correction of doubtful places. The only part of the dashboard that writes."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote

from research_kb import docstore
from research_kb.config import PAPERS_DIR
from research_kb.documents import IMAGE_SUFFIXES, is_poor, open_document, page_picture
from research_kb.fetcher import file_slug
from research_kb.pipeline import index_document

MAX_BYTES = 300 * 1024 * 1024
SETTLE = 5.0  # seconds without corrections before the search index is updated
JSON = "application/json; charset=utf-8"

_jobs: queue.Queue[str] = queue.Queue()
_dirty: dict[str, float] = {}
_summaries: dict[str, tuple[int, dict]] = {}
_started = False
_busy = False
_last_request = time.monotonic()


def start_worker() -> None:
    global _started
    if _started:
        return
    _started = True
    for rec in docstore.all_documents():  # work left by the last run
        if rec["status"] in ("waiting", "reading"):
            _jobs.put(rec["id"])
        elif rec.get("dirty"):
            _dirty[rec["id"]] = 0.0
    threading.Thread(target=_work, daemon=True).start()


def stop_when_unused(server, seconds: float) -> None:
    """For the app icon: there is no window to close, so the program ends some time after its page was closed."""
    def watch() -> None:
        while _busy or _dirty or not _jobs.empty() or time.monotonic() - _last_request < seconds:
            time.sleep(min(10, seconds))
        server.shutdown()

    threading.Thread(target=watch, daemon=True).start()


def _work() -> None:
    while True:
        try:
            _index(_jobs.get(timeout=1))
        except queue.Empty:
            pass
        for doc_id, at in list(_dirty.items()):
            if time.monotonic() - at > SETTLE:
                _dirty.pop(doc_id, None)
                _index(doc_id)


def _index(doc_id: str) -> None:
    global _busy, _last_request
    _busy = True
    try:
        index_document(doc_id)
    except FileNotFoundError:
        pass  # removed while it was waiting
    except Exception as exc:
        try:
            docstore.set_state(doc_id, status="error", error=str(exc))
        except FileNotFoundError:
            pass
    finally:
        _busy = False
        _last_request = time.monotonic()


def _summary(rec: dict) -> dict:
    return {
        **{k: rec[k] for k in ("id", "title", "added", "status", "error", "total")},
        "done": len(rec["pages"]),
        "scans": sum(p["kind"] == "scan" for p in rec["pages"]),
        "poor": [p["no"] for p in rec["pages"] if is_poor(p)],
        "to_check": docstore.to_check(rec),
    }


def documents() -> list[dict]:
    out = []
    for path in docstore.DOCS_DIR.glob("*/review.json"):
        try:
            stamp = path.stat().st_mtime_ns
            old = _summaries.get(path.parent.name)
            if not old or old[0] != stamp:
                _summaries[path.parent.name] = old = (stamp, _summary(docstore.load(path.parent.name)))
            out.append(old[1])
        except FileNotFoundError:
            continue
    return sorted(out, key=lambda d: d["added"], reverse=True)


def upload(name: str, data: bytes) -> dict:
    name = Path(name.replace("\\", "/")).name or "document"
    suffix = Path(name).suffix.lower()
    if suffix in (".heic", ".heif") and sys.platform == "darwin":
        data, name, suffix = _from_heic(data), Path(name).stem + ".jpg", ".jpg"
    if suffix not in {".pdf", *IMAGE_SUFFIXES}:
        raise ValueError("Подходят PDF и картинки (JPG, PNG, TIFF). Файл Word сначала сохраните как PDF: Файл → Экспортировать → PDF.")
    if same := docstore.same_content(data):
        return {"id": same["id"], "title": same["title"], "already": True}
    try:
        with open_document(data) as doc:
            if doc.needs_pass:
                raise ValueError("Файл защищён паролем. Откройте его и сохраните копию без пароля.")
            if not len(doc):
                raise ValueError("В файле нет страниц.")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Файл не открывается: возможно, он повреждён.") from exc
    base = "local-" + file_slug(Path(name).stem)[:60]
    doc_id, n = base, 1
    while docstore.folder(doc_id).exists() or (PAPERS_DIR / f"{doc_id}.md").exists():
        n += 1
        doc_id = f"{base}-{n}"
    rec = docstore.add(doc_id, name, data)
    _jobs.put(doc_id)
    return {"id": doc_id, "title": rec["title"], "already": False}


def _from_heic(data: bytes) -> bytes:
    """Photos from an iPhone: macOS converts them itself."""
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "photo.heic", Path(tmp) / "photo.jpg"
        src.write_bytes(data)
        done = subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", str(src), "--out", str(dst)], capture_output=True)
        if done.returncode or not dst.exists():
            raise ValueError("Не получилось открыть фото HEIC. Сохраните его как JPG.")
        return dst.read_bytes()


def picture(doc_id: str, no: int) -> bytes:
    rec = docstore.load(doc_id)
    page = rec["pages"][no - 1]
    with open_document(docstore.source_path(rec).read_bytes()) as doc:
        img = page_picture(doc[no - 1], page.get("angle", 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=75)
    return buf.getvalue()


def search(run, q: str) -> list[dict]:
    """`run`: the search of the dashboard. Research papers are left out."""
    known = {d["id"]: d["title"] for d in documents()}
    hits = [h for h in run(q, "hybrid", "sections", 100) if h["id"] in known]
    return [{"id": h["id"], "title": known[h["id"]], "snippet": h["snippet"]} for h in hits[:20]]


def text_file(doc_id: str) -> tuple[bytes, str]:
    rec = docstore.load(doc_id)
    body = docstore.build_document(rec["pages"]).markdown
    return body.encode("utf-8-sig"), rec["title"]


def allowed(handler) -> bool:
    """Only this page on this computer: another site open in the browser can send neither the header nor the right Host."""
    port = handler.server.server_address[1]
    if handler.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return False
    return handler.command == "GET" or handler.headers.get("X-Library") == "1"


def handle(handler, path: str, q: dict[str, str], run_search) -> None:
    global _last_request
    _last_request = time.monotonic()

    def reply(obj, code: int = 200) -> None:
        handler.send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), JSON, code)

    def file(body: bytes, ctype: str, name: str, how: str) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Content-Disposition", f"{how}; filename*=UTF-8''{quote(name)}")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        handler.wfile.write(body)

    if not allowed(handler):
        return reply({"error": "Запрос не с этой страницы."}, 403)
    action = path.removeprefix("/api/docs").strip("/")
    try:
        if handler.command == "POST":
            size = int(handler.headers.get("Content-Length") or 0)
            if size > MAX_BYTES:
                handler.close_connection = True
                return reply({"error": "Файл больше 300 МБ. Разделите его на части."}, 413)
            body = handler.rfile.read(size)
            if action == "upload":
                return reply(upload(q["name"], body))
            data = json.loads(body)
            if action == "correct":
                left = docstore.correct(data["id"], int(data["page"]), int(data["line"]), int(data["word"]), str(data["text"])[:2000])
                _dirty[data["id"]] = time.monotonic()
                return reply({"left": left})
            if action == "remove":
                _dirty.pop(data["id"], None)
                docstore.remove(data["id"])
                return reply({"ok": True})
            if action == "retry":
                docstore.set_state(data["id"], status="waiting", error="")
                _jobs.put(data["id"])
                return reply({"ok": True})
        elif action == "ping":
            return reply({"ok": True})
        elif action == "":
            return reply(documents())
        elif action == "item":
            return reply(docstore.load(q["id"]))
        elif action == "search":
            return reply(search(run_search, q.get("q", "")))
        elif action == "page":
            return handler.send(picture(q["id"], int(q["no"])), "image/jpeg", 200, "private, max-age=86400")
        elif action == "text":
            body, title = text_file(q["id"])
            return file(body, "text/plain; charset=utf-8", title + ".txt", "attachment")
        elif action == "original":
            rec = docstore.load(q["id"])
            path_ = docstore.source_path(rec)
            types = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
            ctype = types.get(path_.suffix, "application/octet-stream")
            return file(path_.read_bytes(), ctype, rec["title"] + path_.suffix, "inline")
        reply({"error": "Нет такого действия."}, 404)
    except FileNotFoundError:
        reply({"error": "Документ не найден."}, 404)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        reply({"error": str(exc)}, 400)
    except Exception as exc:
        reply({"error": str(exc)}, 500)
