"""Own documents: the original file, every recognised page and what a person corrected, in documents/<id>/.

The searchable text is always built from here, so reading a document again never loses a correction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path

from research_kb.config import ROOT_DIR
from research_kb.documents import DocumentText, build_document, read_pages

DOCS_DIR = ROOT_DIR / "documents"
TRASH_DIR = DOCS_DIR / ".trash"
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_lock = threading.RLock()


def folder(doc_id: str) -> Path:
    if not _ID_RE.fullmatch(doc_id):
        raise ValueError("Bad document id")
    return DOCS_DIR / doc_id


def load(doc_id: str) -> dict:
    return json.loads((folder(doc_id) / "review.json").read_text(encoding="utf-8"))


def save(rec: dict) -> None:
    path = folder(rec["id"]) / "review.json"
    part = path.with_suffix(".part")
    part.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(part, path)


def source_path(rec: dict) -> Path:
    return folder(rec["id"]) / rec["file"]


def all_documents() -> list[dict]:
    return [load(p.parent.name) for p in sorted(DOCS_DIR.glob("*/review.json"))]


def add(doc_id: str, name: str, data: bytes) -> dict:
    """The stored document with exactly this content, or a new one waiting to be read."""
    digest = hashlib.sha256(data).hexdigest()
    with _lock:
        if (folder(doc_id) / "review.json").exists():
            rec = load(doc_id)
            if rec["sha256"] == digest:
                return rec
            shutil.move(folder(doc_id), _trash_place(doc_id))
        folder(doc_id).mkdir(parents=True, exist_ok=True)
        rec = {
            "id": doc_id,
            "title": Path(name).stem.replace("_", " "),
            "file": "original" + Path(name).suffix.lower(),
            "sha256": digest,
            "added": datetime.now().isoformat(timespec="seconds"),
            "status": "waiting",
            "error": "",
            "total": 0,
            "pages": [],
        }
        source_path(rec).write_bytes(data)
        save(rec)
        return rec


def same_content(data: bytes) -> dict | None:
    digest = hashlib.sha256(data).hexdigest()
    return next((r for r in all_documents() if r["sha256"] == digest), None)


def read(doc_id: str) -> DocumentText:
    """Reads the pages that are not read yet; after a stop it goes on from the same page."""
    from research_kb.documents import open_document

    rec = load(doc_id)
    data = source_path(rec).read_bytes()
    with open_document(data) as doc:
        total = len(doc)
    if len(rec["pages"]) < total:
        for page in read_pages(data, rec["pages"]):
            with _lock:
                rec = load(doc_id)
                if page["no"] > len(rec["pages"]):
                    rec.update(status="reading", error="", total=total, pages=[*rec["pages"], page])
                    save(rec)
    return build_document(load(doc_id)["pages"])


def set_state(doc_id: str, **fields) -> None:
    with _lock:
        rec = load(doc_id)
        rec.update(fields)
        save(rec)


def to_check(rec: dict) -> int:
    return sum("why" in w for p in rec["pages"] if p["kind"] == "scan" for ln in p["lines"] for w in ln)


def correct(doc_id: str, page: int, line: int, word: int, text: str) -> int:
    """A person's reading of one word (empty: nothing is written there). Returns how many places are left."""
    if min(page, line, word) < 0:
        raise ValueError("Bad place")
    with _lock:
        rec = load(doc_id)
        w = rec["pages"][page]["lines"][line][word]
        text = re.sub(r"\s+", " ", text).strip()
        if text != w["text"]:
            w.setdefault("was", w["text"])
        w["text"] = text
        w["checked"] = True
        w.pop("why", None)
        rec["dirty"] = True
        save(rec)
        return to_check(rec)


def _trash_place(doc_id: str) -> Path:
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    return TRASH_DIR / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{doc_id}"


def remove(doc_id: str) -> None:
    """Out of the library; the original and the corrections stay in documents/.trash."""
    from research_kb.config import CARDS_DIR, PAPERS_DIR
    from research_kb.store import ResearchStore

    with _lock:
        place = _trash_place(doc_id)
        shutil.move(folder(doc_id), place)
    ResearchStore().delete_paper(doc_id)
    for d in (PAPERS_DIR, CARDS_DIR):
        if (d / f"{doc_id}.md").exists():
            shutil.move(d / f"{doc_id}.md", place / f"{d.name}.md")
