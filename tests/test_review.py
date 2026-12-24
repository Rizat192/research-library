"""Two readings of a scan compared, a person's corrections, and the Documents page's rules."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_kb import docstore
from research_kb.documents import build_document
from research_kb.ocr_cyrillic import Char, Line
from research_kb.scan_check import compare_page

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import docs_api


def line(text, y=0, score=1.0, x=0):
    return Line((x, y, x + 10 * len(text), y + 20), [Char(c, score, x + 10 * i + 5, y + 10) for i, c in enumerate(text)])


def tess(text, y=0, x=0):
    out = []
    for word in text.split(" "):
        out.append([x, y, x + 10 * len(word), y + 20, word])
        x += 10 * (len(word) + 1)
    return out


def flagged(lines, words):
    return [(w["text"], w["alt"]) for ln in compare_page(lines, words) for w in ln if "why" in w]


def test_same_readings_need_no_check():
    assert flagged([line("Счёт № 15 — оплачен")], tess("Счет № 15 - оплачен")) == []


def test_different_number_is_shown_with_both_readings():
    assert flagged([line("Сумма 12500 руб")], tess("Сумма 12800 руб")) == [("12500", "12800")]


def test_spaces_come_from_the_other_reading():
    out = compare_page([line("Срокзайма 301018 10300")], tess("Срок займа 30101810300"))[0]
    assert [w["text"] for w in out] == ["Срок", "займа", "30101810300"] and not any("why" in w for w in out)


def test_number_read_once_is_shown():
    assert flagged([line("Сумма 12500 руб")], tess("Сумма")) and flagged([line("Сумма")], tess("Сумма") + tess("12500", y=100))


@pytest.mark.parametrize("text,bad", [
    ("ИНН 7707083893", False), ("ИНН 7707083898", True),
    ("БИН 971240001315", False), ("БИН 971240001316", True),
    ("от 29.02.2024 г.", False), ("от 31.02.2024 г.", True),
])
def test_numbers_with_a_built_in_rule(text, bad):
    assert bool(flagged([line(text)], tess(text))) is bad


def scan_page(*lines, w=1000):
    return {"no": 1, "kind": "scan", "angle": 0, "w": w, "h": 1400, "unsure": False, "lines": list(lines)}


def words(text, x, y):
    return compare_page([line(text, y=y, x=x)], tess(text, x=x, y=y))[0]


def test_two_columns_are_read_one_after_the_other():
    left = [words(f"левый столбец строка номер {i}", 0, 30 * i) for i in range(6)]
    right = [words(f"правый столбец строка номер {i}", 520, 30 * i + 4) for i in range(6)]
    text = build_document([scan_page(*left, *right)]).markdown
    assert text.index("левый столбец строка номер 5") < text.index("правый столбец строка номер 0")


def test_cells_of_a_table_stay_in_one_row():
    rows = [ln for i in range(5) for ln in (words(f"Товар{i}", 0, 40 * i), words(f"{i}00", 700, 40 * i))]
    assert "Товар3 | 300" in build_document([scan_page(*rows)]).markdown


@pytest.fixture
def docs(tmp_path, monkeypatch):
    monkeypatch.setattr(docstore, "DOCS_DIR", tmp_path)
    monkeypatch.setattr(docstore, "TRASH_DIR", tmp_path / ".trash")
    return tmp_path


def one_scan(monkeypatch):
    page = scan_page(compare_page([line("Сумма 12500 руб")], tess("Сумма 12800 руб"))[0])
    calls = []

    def fake(data, done):
        for no in (1, 2):
            if no > len(done):
                calls.append(no)
                yield {**page, "no": no}
            else:
                yield done[no - 1]

    monkeypatch.setattr(docstore, "read_pages", fake)
    monkeypatch.setattr("research_kb.documents.open_document", lambda data: _Doc())
    return calls


class _Doc:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def __len__(self):
        return 2


def test_correction_survives_reading_again(docs, monkeypatch):
    calls = one_scan(monkeypatch)
    docstore.add("local-a", "Счёт.pdf", b"one")
    before = docstore.read("local-a")
    assert before.to_check == 2 and "12500[?]" in before.markdown
    assert docstore.correct("local-a", 0, 0, 1, " 12800 ") == 1
    docstore.add("local-a", "Счёт.pdf", b"one")
    after = docstore.read("local-a")
    assert calls == [1, 2] and "12800 руб" in after.markdown and after.to_check == 1
    word = docstore.load("local-a")["pages"][0]["lines"][0][1]
    assert word["was"] == "12500"


def test_other_content_under_the_same_name_keeps_the_old_one(docs):
    docstore.add("local-a", "a.pdf", b"one")
    docstore.add("local-a", "a.pdf", b"two")
    assert [p.read_bytes() for p in docs.glob(".trash/*/original.pdf")] == [b"one"]


def test_upload_rules(docs):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page()
    data = doc.tobytes()
    first = docs_api.upload("../../Договор 1.pdf", data)
    assert first["id"] == "local-dogovor-1" and docs_api.upload("другое имя.pdf", data)["already"]
    doc.new_page()
    assert docs_api.upload("Договор 1.pdf", doc.tobytes())["id"] == "local-dogovor-1-2"
    for name, bad in (("a.docx", b"x"), ("a.pdf", b"not a pdf")):
        with pytest.raises(ValueError):
            docs_api.upload(name, bad)


def test_ids_cannot_leave_the_folder(docs):
    for bad in ("../x", "..", ".trash", "a/b", ""):
        with pytest.raises(ValueError):
            docstore.folder(bad)


@pytest.mark.parametrize("method,headers,ok", [
    ("GET", {"Host": "127.0.0.1:1"}, True), ("GET", {"Host": "evil.example"}, False),
    ("POST", {"Host": "127.0.0.1:1"}, False), ("POST", {"Host": "localhost:1", "X-Library": "1"}, True),
])
def test_only_this_page_may_write(method, headers, ok):
    handler = SimpleNamespace(command=method, headers=headers, server=SimpleNamespace(server_address=("127.0.0.1", 1)))
    assert docs_api.allowed(handler) is ok
