# research-library

A local library of research papers for Claude Code. You add papers, the program turns them into clean Markdown, indexes them on your computer, and Claude reads only the parts it needs through the `research-kb` MCP server. A dashboard in the browser shows what is inside.

The repository holds no papers: you start with an empty library and add your own.

## Быстрый старт на Mac

1. Поставьте Python 3.11 или новее: с [python.org](https://www.python.org/downloads/) или `brew install python@3.13`.
2. Скачайте проект:
   ```bash
   git clone https://github.com/Rizat192/research-library.git
   cd research-library
   ```
3. Дважды щёлкните `dashboard.command` в Finder или выполните `./dashboard.command`. В первый раз он сам всё установит (несколько минут), потом сразу открывает дашборд: http://127.0.0.1:8765
4. Добавьте статьи (вторая команда берёт все PDF из папки):
   ```bash
   source .venv/bin/activate
   python cli.py ingest https://arxiv.org/abs/1706.03762 --tag transformers
   python cli.py ingest-dir ~/Papers --tag my-project
   ```
   Обновите страницу дашборда, статьи появятся в списке.
   Назовите PDF по-человечески до загрузки: если в файле не записано название статьи, берётся имя файла.
5. Договоры, приказы, инструкции и сканы (PDF, JPG, PNG) добавляются так же. Если документы на русском или казахском, один раз включите многоязычный поиск (скачает около 240 МБ):
   ```bash
   python cli.py search-model multilingual
   ```
   Текст со скана читает программа распознавания: имена, числа и даты сверяйте с оригиналом.
6. Откройте эту папку в Claude Code и разрешите сервер `research-kb`. Теперь можно просить: «найди в библиотеке статьи про…» или «добавь эту статью: ссылка».

## Install on other systems

`python3 install.py` on Linux, `py install.py` on Windows, then `python dashboard/app.py` from the `.venv`. The installer creates `.venv`, writes `.mcp.json` and `.claude/launch.json` for your computer and creates an empty library. If you move the folder, delete `.venv`, `.mcp.json` and `.claude/launch.json` and run it again.

The first ingest or search downloads a small embedding model (`BAAI/bge-small-en-v1.5`) into `.cache/`. After that search works offline.

## Commands

Activate the environment first: `source .venv/bin/activate` (Windows: `.venv\Scripts\activate`).

```bash
python cli.py ingest <arXiv, OpenReview or Hugging Face link, or a PDF> --tag my-topic
python cli.py ingest-dir <folder with PDFs>      # titles and authors can come from a JSON file: --meta
python cli.py ingest-batch list.txt              # one link per line
python cli.py search "sparse attention long context"
python cli.py card 1706.03762                    # short summary card
python cli.py section 1706.03762 "Method"        # one section in full
python cli.py related 1706.03762
python cli.py note 1706.03762 "Baseline for my project" --tag my-project
python cli.py export-bib                         # BibTeX, IEEE or GOST
python cli.py audit                              # quality check of all papers
python cli.py stats
python dashboard/app.py
```

`python cli.py --help` lists the rest, for example importing the documentation of scikit-learn or the book Dive into Deep Learning.

**Hard PDFs** (journal layouts, formulas drawn as graphics): `python cli.py ingest-gemini paper.pdf` sends the PDF to Google Gemini for cleaning and checks the result against the text of the PDF. It needs your own `GEMINI_API_KEY`; Google may bill it. Without a key, paste `prompts/gemini_web.md` with the PDF into the Gemini web app and pass the answer with `--md paper.md`.

**Documents and scans:** a PDF without an abstract or a bibliography is taken for an ordinary document and every line is kept; `--kind paper` or `--kind document` overrides the guess. Pages without text (scans, photos) are read on your computer by Tesseract in Russian, Kazakh and English; the first scan downloads 13 MB of language files. Pages scanned sideways are turned. Such texts get `extraction_method: ocr` and a note to check numbers against the original, poor scans an extra warning. Handwriting is not supported. On 29 Russian office pages with scan effects a median page had about 2% wrong characters, and 89% of all words were found; small print in dense tables, dirty copies and crooked photos are read much worse, so scan at 300 dpi and flat.

**Search in other languages:** word search works in any language with spaces between words (Russian and Kazakh words also match in other forms). Search by meaning understands English by default; `python cli.py search-model multilingual` switches to a model for many languages and recomputes the index, `search-model english` goes back. For a library of English papers keep the default, it is more accurate there.

**Use from other projects:** run this inside the library folder once, and Claude Code sees the library everywhere:

```bash
claude mcp add --scope user research-kb -- "$PWD/.venv/bin/python" "$PWD/mcp_server/server.py"
```

## How it works

`papers/` holds the full text in Markdown with LaTeX formulas, `cards/` short cards, `refs/` bibliographies, `figures/` pictures, and `index/research.db` the search index (SQLite FTS5 and local vectors, combined by reciprocal rank fusion). arXiv papers are taken from HTML, then LaTeX, then PDF, whichever passes the quality check. PDFs placed in `bookshelf/` appear on the Books page of the dashboard.

Claude starts from a search or a card and then opens single sections, so papers do not fill its context. For reading many papers at once there is the `paper-analyst` subagent in `.claude/agents/`.

Everything you add stays on your computer: `.gitignore` lets only the program itself into git. Links, title searches and `discover_papers` do contact arXiv, OpenReview, Hugging Face or OpenAlex, and models and OCR language files are downloaded from Hugging Face and GitHub.

## Tests

```bash
python -m pytest -q
```

Tests that need a particular paper or book are skipped when it is not in your library. GitHub Actions runs the installer, the tests, an ingest and the dashboard on macOS.
