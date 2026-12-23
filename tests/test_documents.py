"""Ordinary documents and scans: nothing is lost, Russian is searchable, and OCR text is marked."""

import pymupdf
import pytest

from research_kb.documents import looks_like_paper, open_document, read_document
from research_kb.fetcher import clean_local_pdf, file_slug, read_local_document
from research_kb.store import ResearchStore, _extract_fts_terms

CONTRACT = [
    "ДОГОВОР АРЕНДЫ № 47",
    "1. Предмет договора",
    "Арендодатель передаёт помещение площадью 128,6 кв. м для размещения склада.",
    "2. Ответственность сторон",
    "За каждый день просрочки арендатор уплачивает неустойку 0,1 процента от суммы долга.",
]


def make_pdf(lines: list[str], scan: bool = False, turn: int = 0) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    for i, text in enumerate(lines):
        page.insert_htmlbox((60, 60 + 60 * i, 540, 115 + 60 * i), f"<p style='font-size:13px'>{text}</p>")
    if scan:
        pix = page.get_pixmap(dpi=200)
        doc = pymupdf.open()
        page = doc.new_page(width=pix.height * 0.36, height=pix.width * 0.36) if turn else doc.new_page()
        page.insert_image(page.rect, pixmap=pix, rotate=turn)
    return doc.tobytes()


def test_first_page_is_kept_and_headings_found():
    text = read_document(make_pdf(CONTRACT)).markdown
    for line in CONTRACT:
        assert line in text
    assert "## 1. Предмет договора" in text


def test_paper_and_document_are_told_apart():
    assert not looks_like_paper(make_pdf(CONTRACT))
    assert looks_like_paper(make_pdf(["A study of roofs", "Abstract", "We study roofs."]))
    assert looks_like_paper(make_pdf(["О крышах", "Список литературы", "1. Иванов И. Крыши."]))


@pytest.mark.parametrize("turn", [0, 90])
def test_scan_is_read_and_marked(turn):
    body, method = read_local_document(make_pdf(CONTRACT, scan=True, turn=turn))
    assert method == "ocr"
    assert "неустойку" in body and "128,6" in body
    assert "check names, numbers and dates" in body


def test_ruled_table_in_a_photo_is_read():
    doc = pymupdf.open()
    page = doc.new_page()
    rows = [("Склад", "74171,752"), ("Гараж", "24,364"), ("Контора", "563435,884"), ("Подвал", "1420,4")]
    for i, (name, number) in enumerate(rows):
        for x, text in ((60, name), (200, number)):
            page.draw_rect((x, 60 + 20 * i, x + 140, 80 + 20 * i), width=0.8)
            page.insert_htmlbox((x + 4, 61 + 20 * i, x + 138, 80 + 20 * i), f"<p style='font-size:11px'>{text}</p>")
    body, method = read_local_document(page.get_pixmap(dpi=220).tobytes("png"))
    assert method == "ocr" and "Poor scan" not in body
    for name, number in rows:
        assert name in body and number in body, body


def test_small_picture_gets_a_warning():
    body, _ = read_local_document(open_document(make_pdf(CONTRACT))[0].get_pixmap(dpi=120).tobytes("png"))
    assert "Poor scan" in body


def test_blank_scan_is_an_error():
    doc = pymupdf.open()
    page = doc.new_page()
    white = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 600, 800), False)
    white.clear_with(255)
    page.insert_image(page.rect, pixmap=white)
    with pytest.raises(ValueError, match="No text found"):
        read_local_document(doc.tobytes())


def test_picture_of_a_page_opens():
    png = open_document(make_pdf(CONTRACT))[0].get_pixmap(dpi=100).tobytes("png")
    assert open_document(png).page_count == 1


def test_file_names_in_any_script_get_different_ids():
    assert file_slug("Договор аренды №47") == "dogovor-arendy-47"
    assert file_slug("契約書") != file_slug("合同")


def test_russian_words_are_found_in_other_forms(tmp_path):
    path = tmp_path / "Договор аренды.pdf"
    path.write_bytes(make_pdf(CONTRACT))
    paper = clean_local_pdf(path)
    assert paper.meta.extraction_method == "document" and paper.meta.title == "Договор аренды"
    store = ResearchStore(tmp_path / "t.db")
    store.upsert_paper(paper, "", compute_embeddings=False)
    for query in ("неустойка", "передает", "складе", "что с просрочкой"):
        assert [h.paper_id for h in store.search(query, mode="bm25", top_k=3)] == ["local-dogovor-arendy"], query
    assert store.get_paper_section(paper.meta.paper_id, "ответственность")["heading"] == "2. Ответственность сторон"


def test_english_queries_are_unchanged():
    assert _extract_fts_terms("the few-shot learning of agents") == ['"few-shot"', "learning", "agents"]


def test_model_switch_is_recorded(tmp_path, monkeypatch):
    import numpy as np

    class Fake:
        def __init__(self, name):
            self.model_name = name

        def embed_texts(self, texts, batch_size=32):
            return [np.full(4, 0.5, dtype=np.float32) for _ in texts]

    monkeypatch.setattr("research_kb.store.LocalEmbedder", Fake)
    path = tmp_path / "contract.pdf"
    path.write_bytes(make_pdf(CONTRACT))
    store = ResearchStore(tmp_path / "t.db")
    store.upsert_paper(clean_local_pdf(path), "")
    assert store.switch_embedding_model("other/model") > 0
    assert ResearchStore(tmp_path / "t.db").embedder.model_name == "other/model"
