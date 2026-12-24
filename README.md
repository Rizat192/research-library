# research-library

Личная библиотека документов: договоры, приказы, инструкции, сканы, фотографии страниц и научные статьи. Программа читает их на вашем компьютере, делает из картинок текст, находит нужное место и помогает Claude отвечать по вашим документам. (English: a local library of documents and papers for Claude Code; see [Install on other systems](#install-on-other-systems).)

В проекте нет чужих документов: библиотека сначала пустая.

## Установка на Mac

Нужны интернет, около 1,5 ГБ места и 15 минут. Дальше программа работает без интернета.

1. **Python.** Откройте [python.org/downloads/macos](https://www.python.org/downloads/macos/), скачайте верхний «macOS 64-bit universal2 installer» и установите его, соглашаясь на каждом шаге.
2. **Программа.** [Скачайте архив](https://github.com/Rizat192/research-library/archive/refs/heads/main.zip) и откройте его двойным щелчком. Появится папка `research-library-main`. Сразу перенесите её в свою личную папку (Finder → Переход → Личное) и больше не перемещайте.
3. **Первый запуск.** Откройте папку и дважды щёлкните `dashboard.command`. Mac скажет, что не может проверить файл. Это обычное предупреждение для программ не из App Store. Нажмите «Готово», откройте Системные настройки → Конфиденциальность и безопасность, прокрутите вниз и нажмите «Всё равно открыть». Это нужно один раз.
4. Откроется чёрное или белое окно «Терминал», в нём пойдёт установка: 5-15 минут. Потом в браузере сама откроется страница «Мои документы».

Потом для запуска достаточно двойного щелчка по `dashboard.command`. Окно «Терминал» не закрывайте, пока работаете: оно и есть программа.

## Как пользоваться

**Добавить.** Перетащите файлы на страницу «Мои документы»: PDF, JPG, PNG, TIFF или фото с iPhone. Файл Word сначала сохраните как PDF. Скан читается от нескольких секунд до минуты на страницу, страницу браузера можно закрыть.

**Проверить.** Каждый скан читают две разные программы. Где они прочитали по-разному, где число прочитано неуверенно, где не сходится контрольная цифра ИНН, ИИН или БИН или такой даты не бывает, место отмечено жёлтым. Нажмите «Проверить»: сверху увеличенный кусочек скана, под ним варианты. Нажмите правильный или впишите свой. Любое другое слово тоже можно исправить: щёлкните по нему в тексте. Исправления сохраняются сразу.

**Что важно знать.** Отмечены не все ошибки: иногда обе программы ошибаются одинаково. Суммы, даты и номера счетов, от которых что-то зависит, сверяйте с оригиналом, даже если они не жёлтые. Рукописный текст читается плохо.

**Найти.** Строка поиска на той же странице ищет по словам и по смыслу.

**Спросить Claude.** В приложении Claude откройте вкладку Code, выберите папку `research-library-main` и разрешите сервер `research-kb`. Теперь можно писать: «найди в моих документах, до какого числа действует договор аренды». Claude получает найденные отрывки, а не всю библиотеку. Непроверенные числа помечены для него знаком `[?]`.

**Убрать.** Кнопка «Убрать» вынимает документ из библиотеки. Оригинал и исправления остаются в папке `documents/.trash` (точка в начале имени: Finder показывает такие папки по Cmd+Shift+точка).

**Сохранить копию.** Всё ваше лежит в папке `documents` внутри программы: оригиналы и исправления. Копируйте её на внешний диск.

**Если что-то не работает.** Закройте окно «Терминал» и откройте `dashboard.command` снова. Если не помогло, откройте папку в Claude (вкладка Code) и напишите, что случилось.

## Научные статьи

Страница http://127.0.0.1:8765 показывает полную панель. Статьи добавляются по ссылке через Claude («добавь эту статью: ссылка») или командой:

```bash
source .venv/bin/activate
python cli.py ingest https://arxiv.org/abs/1706.03762 --tag transformers
python cli.py ingest-dir ~/Papers --tag my-project
```

`dashboard.command` включает поиск на многих языках. Если библиотека только английская, точнее ищет `python cli.py search-model english`.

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

`papers/` holds the full text in Markdown with LaTeX formulas, `cards/` short cards, `refs/` bibliographies, `figures/` pictures, `documents/` own documents with their recognised pages and corrections, and `index/research.db` the search index (SQLite FTS5 and local vectors, combined by reciprocal rank fusion). arXiv papers are taken from HTML, then LaTeX, then PDF, whichever passes the quality check. PDFs placed in `bookshelf/` appear on the Books page of the dashboard.

Claude starts from a search or a card and then opens single sections, so papers do not fill its context. For reading many papers at once there is the `paper-analyst` subagent in `.claude/agents/`.

Everything you add stays on your computer: `.gitignore` lets only the program itself into git. Links, title searches and `discover_papers` do contact arXiv, OpenReview, Hugging Face or OpenAlex, and models and OCR language files are downloaded from Hugging Face and GitHub.

A scan is read twice, by Tesseract and by PP-OCRv6 with a [Cyrillic model](https://huggingface.co/metrika-labs/PP-OCRv6_medium_rec_cyrillic_onnx) (Apache-2.0) on ONNX, and the readings are compared word by word. The text comes from the second one; words read differently wait for a person on the Documents page.

## Tests

```bash
python -m pytest -q
```

Tests that need a particular paper or book are skipped when it is not in your library. GitHub Actions runs the installer, the tests, an ingest and the dashboard on macOS.
