"""Comprehensive v2 unit & integration tests for research_kb, cleaner quality gates, cards, and MCP server."""

from __future__ import annotations

import asyncio
from pathlib import Path

import numpy as np
import pytest

from research_kb.cards import extract_personal_notes, generate_paper_card, sync_enriched_card
from research_kb.cleaner import (
    assemble_cleaned_paper,
    clean_arxiv_html,
    clean_latex_source,
    extract_code_urls,
    score_cleaned_markdown,
)
from research_kb.fetcher import resolve_source
from research_kb.models import PaperMeta
from research_kb.store import ResearchStore
from research_kb.topics import auto_tag_paper, rebuild_index_and_topics


class DummyEmbedder:
    """Fast deterministic local embedder for isolated unit tests."""

    dim = 32

    def embed_texts(self, texts, batch_size=32):
        out = []
        for t in texts:
            vec = np.zeros(self.dim, dtype=np.float32)
            for tok in t.lower().split():
                vec[hash(tok) % self.dim] += 1.0
            norm = float(np.linalg.norm(vec))
            if norm > 0:
                vec /= norm
            out.append(vec)
        return out

    def embed_query(self, query: str):
        return self.embed_texts([query])[0]


def test_resolve_source_variants():
    assert resolve_source("2612.07395").canonical_id == "2612.07395"
    assert resolve_source("https://arxiv.org/abs/2612.07395v2").canonical_id == "2612.07395"
    assert resolve_source("https://huggingface.co/papers/2612.18324").canonical_id == "2612.18324"
    r_or = resolve_source("https://openreview.net/forum?id=qoanAQUemS")
    assert r_or.source_type == "openreview"
    assert r_or.canonical_id == "openreview-qoanAQUemS"


def test_clean_arxiv_html_v2_strips_errors_noise_and_fixes_bold_spacing():
    html = """
    <html><body>
      <nav class="ltx_page_navbar">Nav junk</nav>
      <article class="ltx_document">
        <h1 class="ltx_title_document">Test Paper</h1>
        <div class="ltx_authors">Alice alice@example.com</div>
        <div class="ltx_abstract"><h6>Abstract</h6><p>We propose TestNet reducing latency by 4.2x on https://github.com/org/testnet.</p></div>
        <p>obeypunctuation=true]Purdue University</p>
        <p>[*]Equal contribution</p>
        <section>
          <h2>1 Introduction</h2>
          <p>Using <span class="ltx_font_bold">TestNet </span>improves speed. <span class="ltx_ERROR">\\defbibfilter</span></p>
          <p>Inline math <math alttext="\\mathcal{L} = \\sum_i x_i">L = sum x</math> works. Contact bob@uni.edu.</p>
          <h5 class="ltx_title_paragraph">Key Insight.</h5>
          <p>Paragraph headings stay inline prose, not micro-sections.</p>
          <ul><li>• Bullet without double marker</li></ul>
          <dl><dt>Term</dt><dd>Definition preserved cleanly.</dd></dl>
          <div class="ltx_equation"><math alttext="y = W x + b" display="block">y=Wx+b</math></div>
        </section>
        <section>
          <h2>2 Results</h2>
          <figure>
            <figcaption>Table 1: Main benchmark results.</figcaption>
            <table><tr><th>Model</th><th>Score</th></tr><tr><td>Ours</td><td>92.4%</td></tr></table>
          </figure>
        </section>
        <section><h2>Impact Statement</h2><p>Boilerplate impact.</p></section>
        <section><h2>Acknowledgments</h2><p>Grant #12345.</p></section>
        <section class="ltx_bibliography">
          <ul><li class="ltx_bibitem">[1] Vaswani et al., Attention Is All You Need, 2017.</li></ul>
        </section>
      </article>
    </body></html>
    """
    body, refs, abstract, err_cnt = clean_arxiv_html(html)
    assert err_cnt == 1
    assert "alice@example.com" not in body
    assert "bob@uni.edu" not in body
    assert "Purdue University" not in body
    assert "Equal contribution" not in body
    assert "defbibfilter" not in body
    assert "Grant #12345" not in body
    assert "Boilerplate impact" not in body
    assert "**TestNet** improves" in body  # No glued spacing!
    assert "- •" not in body
    assert "- Bullet without double marker" in body
    assert "**Term:** Definition preserved cleanly." in body
    assert "#### Key Insight" not in body
    assert "**Key Insight.**" in body
    assert r"$\mathcal{L} = \sum_i x_i$" in body
    assert "| Model | Score |" in body
    assert len(refs) == 1
    assert extract_code_urls(abstract, body) == ["https://github.com/org/testnet"]


def test_clean_latex_source_v2_converts_tabular_macros_and_strips_ieee_headers():
    tex = r"""
    \documentclass{article}
    \newcommand{\ours}{SuperNet}
    \definecolor{myblue}{HTML}{123456}
    \begin{document}
    \title{My Paper}
    \author{\IEEEauthorblockN{Alice Smith}\IEEEauthorblockA{Big University}}
    \begin{abstract}
    We introduce \ours improving accuracy by 12.5\%.
    \end{abstract}
    \section{Method}
    \label{sec:method}
    The proof appears in \Cref{proof:UCintro} and results are in Section~\ref{sec:exp}.
    \begin{equation}\label{eq:obj}
    \theta^* = \arg\min_\theta \mathcal{L}(\theta)
    \end{equation}
    See \eqref{eq:obj}.
    \begin{table}[t]
    \caption{Results with \textbf{nested \emph{braces}} cleanly parsed.}
    \begin{tabular}{lcc}
    \toprule
    \textbf{Model} & \textbf{Text} & \textbf{Score} \\
    \midrule
    \ours & \checkmark & 95.1 \\
    \bottomrule
    \end{tabular}
    \end{table}
    \section{Experiments}\label{sec:exp}
    \subsection{Proof Details}
    \begin{proof}\label{proof:UCintro}
    By induction.
    \end{proof}
    Experiments confirm strong gains across all benchmarks.
    \section{NeurIPS Paper Checklist}
    Checklist boilerplate.
    \begin{thebibliography}{9}
    \bibitem{ref1} Author, Paper, 2025.
    \end{thebibliography}
    \end{document}
    """
    body, refs, abstract = clean_latex_source(tex)
    assert "SuperNet" in abstract
    assert "IEEEauthorblock" not in body
    assert "Big University" not in body
    assert "definecolor" not in body
    assert "\\toprule" not in body
    assert "\\begin{tabular}" not in body
    assert "| **Model** | **Text** | **Score** |" in body
    assert "| SuperNet | ✓ | 95.1 |" in body
    assert "## 1 Method" in body
    assert "### 2.1 Proof Details" in body
    assert "Section 2.1" in body
    assert "Section 2." in body
    assert "See (1)." in body
    assert "proof:UCintro" not in body
    assert "Checklist boilerplate" not in body
    assert len(refs) == 1
    sc, issues = score_cleaned_markdown(body + " " * 1600, refs, expect_references=True)
    assert sc >= 95 and not issues


def test_cards_omit_authors_stay_compact_and_preserve_enriched_prose(tmp_path: Path):
    meta = PaperMeta(
        paper_id="2612.90001",
        title="Sparse Attention KV Cache Compression",
        authors=["Alice Smith", "Bob Lee"],
        published="2026-12-05",
        venue="NeurIPS 2026",
        abstract="Long verbose raw abstract. " * 25,
        url="https://arxiv.org/abs/2612.90001",
        extraction_method="arxiv_html",
        arxiv_categories=["cs.CL"],
    )
    meta.tags = auto_tag_paper(meta)
    body = (
        "## 1 Introduction\n\nIntro prose.\n\n"
        "## 2 Method\n\n### 2.1 Core Block\n\nMethod prose.\n\n"
        "## Appendix A Proofs\n\nProof A.\n\n"
        "## Appendix B Hyperparameters\n\nLR=3e-4."
    )
    paper = assemble_cleaned_paper(meta, body, ["[1] Ref A"])
    assert "authors:" not in paper.full_markdown  # Authors kept in SQLite only!

    card = generate_paper_card(paper, existing_notes="- Important note.")
    assert "authors:" not in card
    assert "**Appendices** (2 sections" in card
    assert extract_personal_notes(card) == "- Important note."

    # Verify sync_enriched_card preserves enriched synthesis while stripping authors & bloated map
    old_enriched = (
        "---\nid: '2612.90001'\nauthors:\n- Alice Smith\ncard_quality: enriched\n---\n\n"
        "# Sparse Attention KV Cache Compression\n\n"
        "## One-Line Thesis\n\nCustom distilled thesis.\n\n"
        "## Method & Core Mechanics\n\nCustom distilled method.\n\n"
        "## Key Results & Benchmarks\n\n- +15% speedup.\n\n"
        "## Section Map\n\n| # | Section |\n| --- | --- |\n| 0 | Huge old table |\n"
    )
    synced = sync_enriched_card(old_enriched, paper)
    assert "authors:" not in synced
    assert "card_quality: enriched" in synced
    assert "Custom distilled thesis." in synced
    assert "Custom distilled method." in synced
    assert "**Appendices** (2 sections" in synced


def test_store_cached_2stage_search_pagination_and_o1_index(tmp_path: Path):
    db_path = tmp_path / "test.db"
    store = ResearchStore(db_path=db_path, embedder=DummyEmbedder())

    meta1 = PaperMeta(
        paper_id="2612.90001",
        title="Sparse Attention KV Cache Compression for Long-Context LLMs",
        authors=["Alice Smith"],
        published="2026-12-05",
        abstract="SparseKV cuts KV cache by 4x.",
        url="https://arxiv.org/abs/2612.90001",
        extraction_method="arxiv_html",
        arxiv_categories=["cs.CL"],
    )
    meta1.tags = auto_tag_paper(meta1)
    p1 = assemble_cleaned_paper(meta1, "## 1 Intro\n\nContext.\n\n## Appendix A\n\nLR is 3e-4.", [])
    store.upsert_paper(p1, generate_paper_card(p1), compute_embeddings=True)

    # Searching by author STILL works via SQLite FTS even though authors are omitted from Markdown!
    hits_author = store.search("Alice Smith", mode="bm25", top_k=5)
    assert hits_author and hits_author[0].paper_id == "2612.90001"

    hits = store.search("SparseKV KV cache", mode="hybrid", top_k=5)
    assert hits and hits[0].paper_id == "2612.90001"

    # Pagination
    assert len(store.list_papers(limit=1, offset=0)) == 1
    assert len(store.list_papers(limit=1, offset=1)) == 0

    # O(1) Dashboard INDEX.md
    idx_file = tmp_path / "INDEX.md"
    topics_dir = tmp_path / "topics"
    rebuild_index_and_topics(store.list_papers(), index_path=idx_file, topics_dir=topics_dir)
    idx_txt = idx_file.read_text(encoding="utf-8")
    assert "Dashboard" in idx_txt
    assert "paper-analyst" in idx_txt


def test_mcp_server_and_paper_analyst_agent_present():
    from mcp_server.server import mcp

    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert {"library_overview", "list_papers", "search_papers", "get_paper_card", "get_paper_outline", "get_paper_section", "find_related_papers", "compare_papers", "save_paper_note", "update_paper_card", "ingest_paper"}.issubset(names)

    agent_file = Path(__file__).resolve().parents[1] / ".claude/agents/paper-analyst.md"
    assert agent_file.exists()
    content = agent_file.read_text(encoding="utf-8")
    assert "name: paper-analyst" in content
    assert "mcp__research-kb__search_papers" in content


def test_clean_arxiv_html_span_tabular_in_figure():
    # LaTeXML renders \resizebox-ed tables as span.ltx_tabular (no <table>), often with colspan/rowspan classes
    html = """<html><body><article class="ltx_document"><section><h2>4 Results</h2>
      <figure class="ltx_table"><figcaption>Table 1: Main results.</figcaption>
        <div class="ltx_inline-block ltx_transformed_outer"><span class="ltx_tabular">
          <span class="ltx_tr"><span class="ltx_td ltx_rowspan ltx_rowspan_2">Model</span>
            <span class="ltx_td ltx_colspan ltx_colspan_2">VStyle</span></span>
          <span class="ltx_tr"><span class="ltx_td">EN</span><span class="ltx_td">ZH</span></span>
          <span class="ltx_tr"><span class="ltx_td">Ours</span><span class="ltx_td">4.1</span><span class="ltx_td">3.9</span></span>
        </span></div></figure></section></article></body></html>"""
    body = clean_arxiv_html(html)[0]
    assert "**Table 1: Main results.**" in body
    assert "| Model | VStyle |  |" in body
    assert "|  | EN | ZH |" in body
    assert "| Ours | 4.1 | 3.9 |" in body


def test_html_table_rowspan_keeps_header_aligned():
    html = """<html><body><article class="ltx_document"><section><h2>4 Results</h2>
      <table class="ltx_tabular"><tr><td rowspan="2">Method</td><td colspan="2">6 views</td></tr>
        <tr><td>PSNR</td><td>SSIM</td></tr><tr><td>Ours</td><td>23.4</td><td>0.80</td></tr></table>
      </section></article></body></html>"""
    body = clean_arxiv_html(html)[0]
    assert "|  | PSNR | SSIM |" in body
    assert "| Ours | 23.4 | 0.80 |" in body


def test_force_reingest_never_overwrites_paper_with_metadata_stub(tmp_path, monkeypatch):
    import research_kb.pipeline as pl

    papers = tmp_path / "papers"
    papers.mkdir()
    (papers / "2612.00001.md").write_text("full paper", encoding="utf-8")
    monkeypatch.setattr(pl, "PAPERS_DIR", papers)
    monkeypatch.setattr(pl, "ensure_directories", lambda: None)
    stub = assemble_cleaned_paper(PaperMeta(paper_id="2612.00001", title="T", extraction_method="metadata_only"), "", [])
    monkeypatch.setattr(pl, "fetch_paper", lambda *a, **k: stub)

    res = pl.ingest_single("2612.00001", store=object(), force=True)
    assert res.status == "error"
    assert (papers / "2612.00001.md").read_text(encoding="utf-8") == "full paper"


def test_save_figures_crops_graphics_above_caption(tmp_path, monkeypatch):
    import pymupdf

    import research_kb.figures as fg

    monkeypatch.setattr(fg, "FIGURES_DIR", tmp_path)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Body text above the figure.")
    page.draw_rect(pymupdf.Rect(100, 120, 400, 300), color=(0, 0, 1))
    page.insert_text((72, 330), "Figure 2: A test diagram.")
    page.insert_text((72, 400), "Figure 2 shows that references in prose are not captions.")
    figs = fg.save_figures("t1", doc.tobytes())

    assert [f["figure"] for f in figs] == [2]
    assert figs[0]["caption"].startswith("Figure 2: A test diagram")
    png = pymupdf.Pixmap(str(tmp_path / "t1" / "fig2.png"))
    assert png.height < 600  # drawing + caption (~225pt at 150dpi = 470px); a full page would be ~1650px
    assert fg.figure_path("t1", 2) == tmp_path / "t1" / "fig2.png"
    assert fg.figure_path("t1", 9) is None


def test_annotate_figure_refs_is_idempotent(tmp_path, monkeypatch):
    import json

    import research_kb.figures as fg

    monkeypatch.setattr(fg, "FIGURES_DIR", tmp_path)
    (tmp_path / "p1").mkdir()
    (tmp_path / "p1" / "index.json").write_text(json.dumps([{"figure": 2, "file": "fig2.png", "caption": "Figure 2"}]))
    body = "Text.\n\n> **Figure 1: no snapshot.**\n\n> **Figure 2: A diagram.**\n\nMore. Figure 2 shows it."
    once = fg.annotate_figure_refs("p1", body)
    assert once.count("get_paper_figure('p1', 2)") == 1
    assert "get_paper_figure('p1', 1)" not in once
    assert fg.annotate_figure_refs("p1", once) == once


def test_save_figures_side_caption_and_unpunctuated_label(tmp_path, monkeypatch):
    import pymupdf

    import research_kb.figures as fg

    monkeypatch.setattr(fg, "FIGURES_DIR", tmp_path)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 140), "Figure 4 Side caption text.")
    page.draw_rect(pymupdf.Rect(300, 120, 520, 200), color=(0, 0, 1))
    figs = fg.save_figures("t2", doc.tobytes())

    assert [f["figure"] for f in figs] == [4]
    png = pymupdf.Pixmap(str(tmp_path / "t2" / "fig4.png"))
    assert png.height < 400  # side graphics found; not the whole page


def test_assemble_is_idempotent_for_paper_loaded_from_disk():
    from research_kb.cleaner import parse_paper_file

    meta = PaperMeta(paper_id="2601.00001", title="A Test Paper", abstract="We study things. It works.")
    first = assemble_cleaned_paper(meta, "## 1 Intro\n\nBody text here.\n", [])
    _fm, body, _secs = parse_paper_file(first.full_markdown)  # what load_cleaned_paper_from_disk passes on
    again = assemble_cleaned_paper(meta, body, [])
    assert again.full_markdown == first.full_markdown


def test_card_thesis_drops_lead_clause_and_method_skips_intro():
    from research_kb.cards import _pick_one_line_thesis

    meta = PaperMeta(
        paper_id="2601.00002",
        title="Bench",
        abstract="Agents fail at search. To address this gap, we introduce Bench, a suite of 47 tasks.",
    )
    body = "## 1 Introduction\n\nSearch engines are everywhere.\n\n## 2 Bench Tasks\n\nEach task gives a corpus and a latency limit.\n"
    paper = assemble_cleaned_paper(meta, body, [])
    assert _pick_one_line_thesis(paper) == "We introduce Bench, a suite of 47 tasks."
    card = generate_paper_card(paper)
    method = card.split("## Method & Core Mechanics", 1)[1]
    assert "latency limit" in method and "everywhere" not in method


def test_latex_tables_nested_makecell_longtable_and_leaked_inline_macros():
    tex = r"""\documentclass{article}\begin{document}
\section{Results}
Text with \emph {spaced} and \textbf{Bold (\colorsquare{pink}):} see \hyperref[sec:a]{Appendix \ref*{sec:a}}.
\begin{tabular}{lcc}
Model & \begin{tabular}{c}ICL\\Temp\end{tabular} & \makecell{Gemini\\3 Flash} \\
A & 0.6 & 1 \\
\end{tabular}
\begin{longtable}{ll}
Task & Note \\ \endfirsthead
\multicolumn{2}{l}{(continued)} \\ Task & Note \\ \endhead
x & y \\
\end{longtable}
\section{Conclusion}
Done.
\end{document}"""
    body, _refs, _abs = clean_latex_source(tex)
    assert "\\" not in body.replace("\\|", "")
    assert "| Model | ICL Temp | Gemini 3 Flash |" in body
    assert "| A | 0.6 | 1 |" in body
    assert "continued" not in body and body.count("| Task | Note |") == 1
    assert "*spaced*" in body and "**Bold" in body and "see Appendix (sec:a)." in body


def test_table_shape_flags_left_shift_but_not_group_headers():
    from research_kb.cleaner import detect_markdown_defects

    shifted = "| Method | 6 views |  |  |\n| --- | --- | --- | --- |\n| # GS | PSNR | SSIM |  |\n| A | 1 | 2 | 3 |"
    grouped = "|  | OpenCode |  |  |  |\n| --- | --- | --- | --- | --- |\n| Models | Bench |  | LAB |  |\n| A | 1 | 2 | 3 | 4 |"
    piped = "| a | b |\n| --- | --- |\n| $\\|x\\|$ | 1 |"
    assert detect_markdown_defects(shifted).get("table_shape") == 1
    assert "table_shape" not in detect_markdown_defects(grouped)
    assert "table_shape" not in detect_markdown_defects(piped)


def test_latex_one_arg_macros_and_body_definitions():
    tex = r"""\documentclass{article}
\newcommand{\env}[1]{\textsc{#1}}
\begin{document}
\section{Setup}
\newcommand{\Panel}[3][0.24\textwidth]{\includegraphics[width=#1]{#2}}
\def\sans{Source}
We run \env{Forklift} and \env{Daycare}.
\section{Conclusion}
Done.
\end{document}"""
    body, _refs, _abs = clean_latex_source(tex)
    assert "We run Forklift and Daycare." in body
    assert "#1" not in body and "#2" not in body and "textwidth" not in body and "Source" not in body


def test_d2l_book_import_cleans_numbers_and_cites(tmp_path):
    from research_kb.book_d2l import build_book

    (tmp_path / "_quarto.yml").write_text(
        "book:\n  chapters:\n    - index.qmd\n    - part: chapter_preface/index.qmd\n      chapters:\n        - chapter_notation/index.qmd\n"
        "    - part: chapter_basics/index.qmd\n      chapters:\n        - chapter_lin/index.qmd\n        - chapter_lin/a.qmd\n        - chapter_lin/plan.qmd\n        - chapter_lin/b.qmd\n",
        encoding="utf-8",
    )
    (tmp_path / "d2l.bib").write_text("@article{Hoerl.1970,\n author = {Hoerl, Arthur E. and Kennard, Robert W.},\n title = {Ridge {Regression}},\n journal = {Technometrics},\n year = {1970}\n}\n", encoding="utf-8")
    ch = tmp_path / "chapter_lin"
    ch.mkdir()
    (tmp_path / "chapter_notation").mkdir()
    (tmp_path / "chapter_notation" / "index.md").write_text("# Notation\n\n" + "Symbols we use throughout. " * 20, encoding="utf-8")
    (ch / "index.md").write_text("# Linear Models\n:label:`chap_lin`\n\nThis chapter is about lines. " * 1 + "x " * 200, encoding="utf-8")
    (ch / "a.md").write_text(
        "# Losses\n:label:`sec_a`\n\nRidge :cite:`Hoerl.1970` and :citet:`Hoerl.1970` <!-- hidden plan -->.\n\n"
        "$$L = \\|w\\|^2$$\n:eqlabel:`eq_l`\n\n## Part One\n:label:`subsec_one`\n\nSee :eqref:`eq_l` and :numref:`sec_b` and :numref:`sec_missing`.\n\n"
        "```{.python .input}\n%%tab mxnet\nimport mxnet\nx = 1\n```\n\n```{.python .input}\n%%tab pytorch\nx = 2 #@save\n```\n\n"
        + "Prose. " * 60 + "\n<!-- slides -->\n::: {.slide}\nslide text\n:::\n",
        encoding="utf-8",
    )
    (ch / "plan.md").write_text("# Plan Only\n\n<!-- Author brief: everything here is a plan. " + "words " * 300 + "-->\n", encoding="utf-8")
    (ch / "b.md").write_text("# Second\n:label:`sec_b`\n\nBack to :numref:`subsec_one`. " + "More. " * 80, encoding="utf-8")

    papers = {p.meta.paper_id: p for p, _figs in build_book(tmp_path, "2026-12-02", use_site=False)}
    assert set(papers) == {"d2l-notation", "d2l-lin"}
    lin = papers["d2l-lin"]
    body = lin.full_markdown
    assert lin.meta.title == "Dive into Deep Learning, Ch. 1: Linear Models"
    assert "## 1.1 Losses" in body and "### 1.1.1 Part One" in body and "## 1.2 Second" in body  # stub page skipped
    assert "\\tag{1.1.1}" in body and "See (1.1.1) and Section 1.2 (Second) and sec_missing." in body
    assert "Back to Section 1.1.1 (Part One)." in body
    assert "Ridge (Hoerl and Kennard, 1970) and Hoerl and Kennard (1970)" in body
    assert lin.references == ["Hoerl, Arthur E., Kennard, Robert W. (1970). Ridge Regression. Technometrics."]
    assert "x = 2" in body and "mxnet" not in body and "#@save" not in body
    assert "slide text" not in body and "hidden plan" not in body and "Plan Only" not in body and ":label:" not in body


def test_mcp_calls_are_logged_and_quotes_verified(tmp_path, monkeypatch):
    import json

    import mcp_server.server as srv

    monkeypatch.setattr(srv, "CALL_LOG", tmp_path / "calls.jsonl")
    monkeypatch.setattr(srv, "ROOT", tmp_path)
    (tmp_path / "papers").mkdir()
    (tmp_path / "papers" / "p1.md").write_text("# T\n\n## Abstract\n\nIntro.\n\n## 3 Method\n\nWe use a **learning   rate** of 3e-4.\n", encoding="utf-8")
    res = asyncio.run(srv.mcp.call_tool("verify_quotes", {"paper_id": "p1", "quotes": ["learning rate of 3e-4", "rate of 1e-3"]}))
    out = json.loads(res.content[0].text)
    assert [q["found"] for q in out["quotes"]] == [True, False] and out["quotes"][0]["section"] == "3 Method"
    entry = json.loads((tmp_path / "calls.jsonl").read_text(encoding="utf-8"))
    assert entry["tool"] == "verify_quotes" and entry["tokens"] > 0 and entry["found"] == ["verified 1/2", "NOT FOUND: rate of 1e-3"]


def test_discover_papers_formats_openalex_results(tmp_path, monkeypatch):
    import json

    import mcp_server.server as srv

    monkeypatch.setattr(srv, "CALL_LOG", tmp_path / "calls.jsonl")
    work = {
        "doi": "https://doi.org/10.48550/arxiv.2606.00001", "title": "Lag Features Revisited", "publication_date": "2026-06-02",
        "cited_by_count": 3, "primary_location": {"source": {"display_name": "arXiv"}},
        "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/2606.00001"},
        "locations": [{"landing_page_url": "https://arxiv.org/abs/2606.00001"}],
    }

    class Resp:
        status_code = 200

        def json(self):
            return {"meta": {"count": 1}, "results": [work]}

    seen = {}
    monkeypatch.setattr(srv.httpx, "get", lambda url, params, timeout: seen.update(params) or Resp())
    res = asyncio.run(srv.mcp.call_tool("discover_papers", {"query": "lag features", "since": "2026-06-01", "sort": "citations"}))
    out = json.loads(res.content[0].text)
    assert out["papers"] == "2606.00001 | Lag Features Revisited | 2026-06-02 | arXiv | 3 | https://arxiv.org/pdf/2606.00001 | no"
    assert seen["filter"] == "title_and_abstract.search:lag features,from_publication_date:2026-06-01" and seen["sort"] == "cited_by_count:desc"


def test_pdf_split_numbered_headings_keep_appendix_after_references():
    import pymupdf

    from research_kb.cleaner import clean_pdf_bytes

    doc = pymupdf.open()
    page = doc.new_page()
    y = 60
    for text, size in [("ABSTRACT", 12), ("We study things. " * 3, 10), ("1", 12), ("INTRODUCTION", 12), ("Intro text here. " * 3, 10),
                       ("REFERENCES", 12), ("Smith, J. A paper. 2020.", 10), ("A", 12), ("APPENDIX DETAILS", 12), ("Appendix body text. " * 3, 10),
                       ("0.319", 10), ("TIME", 10)]:
        page.insert_text((72, y), text, fontsize=size)
        y += 22
    page.insert_text((80, 400), "123", fontsize=8)  # a review-copy line number in the left margin
    body, refs, _ = clean_pdf_bytes(doc.tobytes())
    assert "## A APPENDIX DETAILS" in body and "\n123\n" not in body
    assert "Appendix body text." in body and "# 0.319" not in body
    assert refs == ["Smith, J. A paper. 2020."]


def test_figure_caption_below_panel_labels_is_found():
    from research_kb.figures import _caption_text

    assert _caption_text("a                    b\nFigure 1. a) Land-use layer.") == "Figure 1. a) Land-use layer."
    assert _caption_text("Figure 2. Plain caption.") == "Figure 2. Plain caption."
    assert _caption_text("a significant result\nFigure 3. X") == "a significant result\nFigure 3. X"


def test_gemini_markdown_is_split_and_checked_against_pdf_text():
    from research_kb.gemini_pdf import check_against_pdf, split_markdown

    md = """---
title: Flood Zones
authors: [A. Author]
published: 2025-09-30
venue: J. Test 23
doi: 10.1/X
---

## Abstract

We model floods with HEC-RAS.

## Methods

The flood area was 1.81 km² with $p_m$ given by

$$
p_m = \\frac{m}{n+1}
\\tag{1}
$$

## References

[1] Smith, J. Floods. 2020."""
    meta, abstract, body, refs = split_markdown(md)
    assert meta["doi"] == "10.1/X" and abstract == "We model floods with HEC-RAS."
    assert body.startswith("## Methods") and refs == ["[1] Smith, J. Floods. 2020."]
    pdf_txt = "Abstract We model floods with HEC-RAS. Methods The flood area was 1.81 km2 with pm given by (1) References Smith, J. Floods. 2020."
    assert check_against_pdf(md, "Flood Zones A. Author " + pdf_txt).ok
    bad = check_against_pdf(md.replace("1.81", "1.91").split("---", 2)[2], pdf_txt)
    assert not bad.ok and bad.invented_numbers == ["1.91"]


def test_gemini_check_sets_aside_tables_without_text_layer():
    from research_kb.gemini_pdf import check_against_pdf

    pdf_txt = "Results are in Table 1.\n\fThe mean was 0.75 overall. TABLE 1. Scores."
    md = ("Results are in Table 1. The mean was 0.75 overall.\n\n> **Table 1.** Scores.\n\n"
          "| a | b |\n| --- | --- |\n| 0.11 | 0.22 |\n| 0.33 | 0.44 |\n| 0.55 | 0.66 |\n")
    c = check_against_pdf(md, pdf_txt)
    assert c.unverified_tables == ["1"] and not c.invented_numbers
    c = check_against_pdf(md.replace("0.75 overall", "0.85 overall"), pdf_txt)
    assert c.invented_numbers == ["0.85"]  # numbers outside such tables are still checked


def test_gemini_check_still_fails_a_wrong_number_in_a_text_layer_table():
    from research_kb.gemini_pdf import check_against_pdf

    pdf_txt = "TABLE 1. Scores.\nModel\nError\nLSTM\n0.11\nGRU\n0.22\n"
    md = "> **Table 1.** Scores.\n\n| Model | Error |\n| --- | --- |\n| LSTM | 0.11 |\n| GRU | 0.29 |\n"
    c = check_against_pdf(md, pdf_txt)
    assert c.unverified_tables == [] and c.invented_numbers == ["0.29"]


def test_detect_markdown_defects_ignores_fenced_code_and_cleans_abstract_macros():
    from research_kb.cleaner import assemble_cleaned_paper, detect_markdown_defects
    from research_kb.models import PaperMeta

    md = "## 1 Regex\n\n```text\n| ?\\p{L}+ letters\n| ?\\p{N}+ digits\n|\\s+ space\n```\n"
    assert "table_shape" not in detect_markdown_defects(md)

    meta = PaperMeta(
        paper_id="2699.00001",
        title="Test Paper",
        abstract=r"We introduce \emph{contract shielding} and \textbf{fast} bounds.",
        published="2026-12-20",
    )
    cp = assemble_cleaned_paper(meta, "## 1 Intro\n\nBody text.\n", [])
    assert r"\emph" not in cp.full_markdown and r"\textbf" not in cp.full_markdown
    assert "*contract shielding*" in cp.full_markdown and "**fast**" in cp.full_markdown


def test_figures_uppercase_caption_and_caption_shift_matching(tmp_path, monkeypatch):
    import json
    import research_kb.figures as figs

    assert figs.FIGURE_CAPTION_RE.match("FIGURE 1. Streamflow framework.")
    assert figs.FIGURE_CAPTION_RE.match("Figure 2: Results.")
    assert not figs.FIGURE_CAPTION_RE.match("Figure 3 shows that...")

    monkeypatch.setattr(figs, "FIGURES_DIR", tmp_path)
    pdir = tmp_path / "p1"
    pdir.mkdir()
    (pdir / "index.json").write_text(
        json.dumps([
            {"figure": 1, "caption": "Figure 1: Overview of system architecture."},
            {"figure": 2, "caption": "Figure 2: Comparison between FinVerse and GIFT-Eval rankings."},
        ]),
        encoding="utf-8",
    )
    body = (
        "**Figure 2: Table of lengths.**\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "> **Figure 3: Comparison between FinVerse and GIFT-Eval rankings.**\n"
    )
    annotated = figs.annotate_figure_refs("p1", body)
    assert "**Figure 2: Table of lengths.**\n> *[image:" not in annotated
    assert "> **Figure 3: Comparison between FinVerse and GIFT-Eval rankings.**\n> *[image: get_paper_figure('p1', 2)]*" in annotated


def test_cross_tier_numeric_extraction_and_overlap():
    from evals.cross_tier_check import extract_table_and_body_numbers, multiset_overlap

    md_a = "| M | Score |\n| --- | --- |\n| A | 79.5% |\n| B | 0.8960 |\n\nWe gain 4.48x speedup.\n"
    md_b = "| M | Score |\n| --- | --- |\n| A | 79.5% |\n| B | .896 |\n\nWe gain 4.48x speedup.\n"
    ta, ba, ca = extract_table_and_body_numbers(md_a)
    tb, bb, cb = extract_table_and_body_numbers(md_b)
    assert ca == cb == 1
    assert multiset_overlap(ta, tb)[0] == 1.0
    assert multiset_overlap(ba, bb)[0] == 1.0


def test_citations_bibtex_ieee_gost_and_internal_graph(tmp_path):
    import json
    from research_kb.citations import build_citation_edges, format_citations

    rows = [
        {
            "paper_id": "2612.00001",
            "title": "Fast Sparse Attention for Long Sequences",
            "authors_json": json.dumps(["Alice Smith", "Bob Jones"]),
            "published": "2026-12-01",
            "venue": "NeurIPS 2026",
            "url": "https://arxiv.org/abs/2612.00001",
            "source_type": "arxiv",
            "extraction_method": "arxiv_html",
        },
        {
            "paper_id": "2612.00002",
            "title": "Follow-Up on Sparse Attention Kernels",
            "authors_json": json.dumps(["Carol Lee"]),
            "published": "2026-12-10",
            "venue": "",
            "url": "https://arxiv.org/abs/2612.00002",
            "source_type": "arxiv",
            "extraction_method": "arxiv_html",
        },
    ]
    bib = format_citations(rows, style="bibtex")
    assert "@inproceedings{smith2026fast," in bib and "eprint        = {2612.00001}" in bib
    assert "@misc{lee2026follow," in bib
    assert "[1] A. Smith, and B. Jones," in format_citations(rows, style="ieee")
    assert "1. Smith A., Jones B." in format_citations(rows, style="gost")

    (tmp_path / "2612.00002.json").write_text(
        json.dumps({"paper_id": "2612.00002", "count": 1, "references": ["[1] Smith et al., Fast Sparse Attention for Long Sequences, arXiv:2612.00001, 2026."]}),
        encoding="utf-8",
    )
    edges = build_citation_edges(rows, refs_dir=tmp_path)
    assert edges == [("2612.00002", "2612.00001", "arxiv_id")]


def test_search_within_paper_and_reranker_hook(tmp_path):
    from research_kb.cleaner import assemble_cleaned_paper
    from research_kb.models import PaperMeta
    from research_kb.store import ResearchStore

    class DummyReranker:
        def score_documents(self, query: str, documents: list[str]) -> list[float]:
            return [10.0 if "TargetToken" in d else 1.0 for d in documents]

    store = ResearchStore(db_path=tmp_path / "test.db", reranker=DummyReranker())
    p1 = assemble_cleaned_paper(
        PaperMeta(paper_id="p1", title="First Paper", published="2026-12-01", abstract="Alpha overview."),
        "## 1 Introduction\n\nGeneral intro text.\n\n## 2 Method\n\nWe introduce TargetToken routing with sparse gates.\n\n## 3 Results\n\nAccuracy is 92%.\n",
        [],
    )
    p2 = assemble_cleaned_paper(
        PaperMeta(paper_id="p2", title="Second Paper", published="2026-12-02", abstract="Beta overview."),
        "## 1 Introduction\n\nRouting baseline overview.\n",
        [],
    )
    store.upsert_paper(p1, card_text="## One-Line Thesis\nAlpha.", compute_embeddings=False)
    store.upsert_paper(p2, card_text="## One-Line Thesis\nBeta.", compute_embeddings=False)

    sec_hits = store.search_within_paper("p1", "TargetToken sparse gates", top_k=2)
    assert sec_hits and sec_hits[0]["heading"] == "2 Method"

    reranked = store.search("routing", mode="bm25", top_k=2, rerank=True)
    assert reranked and reranked[0].paper_id == "p1" and reranked[0].match_type == "reranked"


def test_ingest_directory_with_metadata_sidecar(tmp_path, monkeypatch):
    import json
    import pymupdf
    import research_kb.pipeline as pl
    from research_kb.store import ResearchStore

    monkeypatch.setattr(pl, "PAPERS_DIR", tmp_path / "papers")
    monkeypatch.setattr(pl, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(pl, "REFS_DIR", tmp_path / "refs")
    monkeypatch.setattr(pl, "ensure_directories", lambda: [d.mkdir(parents=True, exist_ok=True) for d in (tmp_path / "papers", tmp_path / "cards", tmp_path / "refs")])
    monkeypatch.setattr(pl, "rebuild_index_and_topics", lambda *a, **k: {})
    monkeypatch.setattr(pl, "_save_paper_figures", lambda *a, **k: None)

    drop = tmp_path / "drop"
    drop.mkdir()
    doc = pymupdf.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "Abstract", fontsize=12)
    pg.insert_text((72, 96), "This paper studies forecasting with conformal intervals in detail.", fontsize=10)
    pg.insert_text((72, 130), "1 Introduction", fontsize=12)
    pg.insert_text((72, 154), "Conformal prediction provides finite-sample coverage guarantees.", fontsize=10)
    (drop / "ChL9UGEeT9.pdf").write_bytes(doc.tobytes())
    doc.close()

    meta_file = drop / "meta.json"
    meta_file.write_text(
        json.dumps([{"id": "ChL9UGEeT9", "title": "Impute or Forecast Directly", "venue": "ICLR 2027", "url": "https://openreview.net/forum?id=ChL9UGEeT9", "tags": ["time-series"]}]),
        encoding="utf-8",
    )
    store = ResearchStore(db_path=tmp_path / "test.db")
    res = pl.ingest_directory(drop, meta_path=meta_file, compute_embeddings=False, store=store)
    assert len(res) == 1 and res[0].status == "ok"
    assert res[0].paper_id == "openreview-ChL9UGEeT9"
    assert res[0].title == "Impute or Forecast Directly"
    assert "time-series" in res[0].tags


@pytest.mark.library("papers/doi-10.37943-23kfou5095.md", "papers/2503.16850.md", "papers/2507.15614.md")
def test_bm25_and_hybrid_rare_term_beats_common_word():
    """TODO #7 regression: 'Saint Venant equations' and 'Venant' must rank genuine Saint-Venant papers ahead of generic matches."""
    from research_kb.store import _extract_fts_terms, _sanitize_fts_and_query

    assert _extract_fts_terms("Saint Venant equations") == ["Saint", "Venant", "equations"]
    assert _sanitize_fts_and_query("the Saint Venant equations") == "Saint AND Venant AND equations"

    store = ResearchStore()
    with store._connect() as conn:  # taken from the library, so new papers do not make the test outdated
        rows = conn.execute("SELECT DISTINCT paper_id FROM sections WHERE content LIKE '%Venant%'")
        sv_papers = {r["paper_id"] for r in rows}
    for q in ("Saint Venant equations", "Venant"):
        bm25_ids = [h.paper_id for h in store.search(q, mode="bm25", top_k=len(sv_papers))]
        hyb_ids = [h.paper_id for h in store.search(q, mode="hybrid", top_k=5)]
        assert set(bm25_ids) == sv_papers, (q, bm25_ids)
        assert set(hyb_ids[:4]) <= sv_papers, (q, hyb_ids)  # search by meaning may add a neighbour topic
        assert set(hyb_ids[:4]).issubset(sv_papers), (q, hyb_ids)


def test_gemini_formula_dual_pass_catches_symbol_drift():
    from research_kb.gemini_pdf import compare_formula_passes

    # Whitespace / \left / \right differences pass cleanly
    a = "$$\n\\left( p_m + q \\right) = \\frac{1}{2} \\tag{1}\n$$"
    b = "$$(p_m + q) = \\frac{1}{2} \\tag{1}$$"
    assert compare_formula_passes(a, b) == []

    # Symbol drift (p -> \rho) is flagged with exact diff tokens
    c = "$$(\\rho_m + q) = \\frac{1}{2} \\tag{1}$$"
    diffs = compare_formula_passes(a, c)
    assert len(diffs) == 1
    assert diffs[0]["key"] == "1"
    assert "p" in diffs[0]["only_a"]
    assert "\\rho" in diffs[0]["only_b"]


def test_clean_pdf_bytes_strips_repeated_journal_headers_and_footers():
    import pymupdf

    from research_kb.cleaner import clean_pdf_bytes

    doc = pymupdf.open()
    for i in range(4):
        pg = doc.new_page(width=595, height=842)
        pg.insert_text((72, 48), "Journal of Hydrology Research · Vol. 12", fontsize=9)
        if i == 0:
            pg.insert_text((72, 110), "Abstract", fontsize=12)
            pg.insert_text((72, 134), "Unique hydrology abstract describing river discharge forecasting.", fontsize=10)
            pg.insert_text((72, 166), "1 Introduction", fontsize=12)
        pg.insert_text((72, 200), f"Body paragraph number {i + 1} with substantive modeling details about floods.", fontsize=10)
        pg.insert_text((72, 795), f"Copyright Publisher 2026 — Page {i + 1} of 4", fontsize=8)
    pdf_bytes = doc.tobytes()
    doc.close()

    body, _refs, abstract = clean_pdf_bytes(pdf_bytes)
    assert "Unique hydrology abstract" in abstract
    assert "Body paragraph number 1" in body
    assert "Body paragraph number 4" in body
    assert "Journal of Hydrology Research" not in body
    assert "Copyright Publisher" not in body


def test_sklearn_user_guide_toc_and_html_to_markdown(tmp_path):
    from research_kb.book_sklearn import html_page_to_markdown, parse_user_guide_toc

    docs = tmp_path / "html"
    (docs / "modules").mkdir(parents=True)
    (docs / "_images").mkdir(parents=True)
    img_file = docs / "_images" / "plot.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 1500)

    (docs / "user_guide.html").write_text(
        """<html><body><article class="bd-article">
        <div class="toctree-wrapper"><ul>
          <li><a href="supervised_learning.html">1. Supervised learning</a>
            <ul>
              <li><a href="modules/linear_model.html">1.1. Linear Models</a></li>
              <li><a href="modules/linear_model.html#ridge">1.1.2. Ridge</a></li>
            </ul>
          </li>
        </ul></div></article></body></html>""",
        encoding="utf-8",
    )
    chapters = parse_user_guide_toc(docs)
    assert len(chapters) == 1
    assert chapters[0].paper_id == "sklearn-01-supervised-learning"
    assert chapters[0].subpages == [("1.1. Linear Models", "modules/linear_model.html")]

    page_html = """<html><body><article class="bd-article">
      <h1>1.1. Linear Models<a class="headerlink" href="#lm">#</a></h1>
      <p>The residual uses <span class="math notranslate nohighlight">\\(w \\in \\mathbb{R}^p\\)</span>.</p>
      <div class="math notranslate nohighlight">\\[\\min_w \\|Xw - y\\|_2^2\\]</div>
      <div class="highlight-python"><pre>from sklearn.linear_model import Ridge
clf = Ridge(alpha=1.0)</pre></div>
      <table>
        <tr><th colspan="2">Summary</th></tr>
        <tr><td>Ridge</td><td>L2</td></tr>
      </table>
      <figure><img src="../_images/plot.png" alt="Plot"/><figcaption>Sample curve</figcaption></figure>
      <aside class="topic"><p class="topic-title">References:</p><ul><li>Hoerl and Kennard (1970). Ridge regression.</li></ul></aside>
    </article></body></html>"""

    figs: list = []
    refs: list = []
    md = html_page_to_markdown(page_html, docs / "modules", docs, chapters[0].paper_id, figs, refs, heading_shift=1)
    assert "## 1.1. Linear Models" in md
    assert "$w \\in \\mathbb{R}^p$" in md
    assert "$$\n\\min_w \\|Xw - y\\|_2^2\n$$" in md
    assert "```python\nfrom sklearn.linear_model import Ridge" in md
    assert "| Summary |  |" in md and "| --- | --- |" in md and "| Ridge | L2 |" in md
    assert len(figs) == 1 and "get_paper_figure('sklearn-01-supervised-learning', 1)" in md
    assert refs == ["Hoerl and Kennard (1970). Ridge regression."]


def test_gemini_check_ignores_pdf_text_quirks():
    from research_kb.gemini_pdf import check_against_pdf

    pdf_txt = ("Abstract\nThe coefﬁcient of cross-\nsectional ﬂow was 0.5 (Stefa´nska, 2020); see\n"
               "doi:10.1080/\n15732479.2021.1 for the 324 000 m2 mesh.")
    md = ("## Abstract\n\nThe coefficient of cross-sectional flow was 0.5 (Stefańska, 2020); see "
          "doi:10.1080/15732479.2021.1 for the 324 000 m2 mesh.\n\n## References\n\n[18] Stefańska, A. (2020).\n")
    c = check_against_pdf(md, pdf_txt)
    assert c.invented_numbers == [] and c.invented_words == []
    assert set(c.lost_words) <= {"stefa", "nska"}  # pieces of the name split by the loose accent


def test_gemini_check_ignores_names_in_references_but_not_numbers():
    from research_kb.gemini_pdf import check_against_pdf

    pdf_txt = "Abstract\nFlow was 0.5.\nReferences\nTorres, R., Snoeij, P., 2012. Remote Sens. 120, 9-24."
    md = "## Abstract\n\nFlow was 0.5.\n\n## References\n\n[1] Torres, R., Snoeijs, P., 2012. Remote Sens. 120, 9-25.\n"
    c = check_against_pdf(md, pdf_txt)
    assert c.invented_words == [] and c.invented_numbers == ["25"]


def test_excerpt_returns_only_matching_passages():
    from research_kb.excerpt import excerpt

    filler = "\n\n".join(f"Paragraph {i} about something unrelated to the question." for i in range(200))
    text = (
        "#### `alpha`\n\nAlpha limits the depth of the tree.\n\n" + filler
        + "\n\n| Field | Meaning |\n| --- | --- |\n| `beta` | Momentum of the optimizer |\n| `gamma` | Discount |\n\n"
        + "The loss is as follows:\n\n$$\nL = \\sum_i w_i\n$$\n\n" + filler
    )
    out, missing = excerpt(text, "alpha; beta; loss; zzqq", 1500)
    assert "limits the depth" in out  # the text under a matching heading comes along
    assert "| Field | Meaning |" in out and "Momentum" in out and "Discount" not in out
    assert "L = \\sum_i w_i" in out  # a formula stays with its introduction
    assert missing == ["zzqq"] and "[...]" in out and len(out) < len(text) / 10


@pytest.mark.library("papers/d2l-attention.md")
def test_long_section_can_be_read_to_the_end(tmp_path):
    from research_kb.store import ResearchStore

    store = ResearchStore()
    with store._connect() as conn:
        pid, order, full = conn.execute(
            "SELECT paper_id, sec_order, content FROM sections WHERE length(content) BETWEEN 30000 AND 60000 ORDER BY section_id LIMIT 1"
        ).fetchone()
    parts, offset = [], 0
    for _ in range(40):
        r = store.get_paper_section(pid, str(order), max_tokens=3000, offset=offset)
        parts.append(r["content"])
        if "next_offset" not in r:
            break
        offset = r["next_offset"]
    assert "".join(parts) == full
