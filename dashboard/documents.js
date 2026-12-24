'use strict';
const main = document.getElementById('main');
const editor = document.getElementById('edit');
let timer = 0;      // refresh of the list while something is being read
let doc = null;     // the open document
let pageNo = 1;
let place = null;   // {p, l, w}: the word in the editor, indexes in doc.pages
let words = [];     // what was searched for
let skipped = new Set();

function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k in n) n[k] = v;
    else n.setAttribute(k, v);
  }
  n.append(...kids.filter((k) => k != null));
  return n;
}
const button = (text, onclick, cls = '') => el('button', { type: 'button', className: 'b ' + cls, textContent: text, onclick });
function plural(n, one, few, many) {
  const d = n % 10, h = n % 100;
  return `${n} ${d === 1 && h !== 11 ? one : d >= 2 && d <= 4 && (h < 12 || h > 14) ? few : many}`;
}
const places = (n) => plural(n, 'место', 'места', 'мест');
const pages = (n) => plural(n, 'страница', 'страницы', 'страниц');

async function api(path, body) {
  let r;
  try {
    r = await fetch('/api/docs' + path, body === undefined ? {} : {
      method: 'POST', headers: { 'X-Library': '1' }, body: body instanceof Blob ? body : JSON.stringify(body),
    });
  } catch {
    throw new Error('Программа закрыта. Откройте её ещё раз значком «Мои документы» и обновите эту страницу.');
  }
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || 'Ошибка');
  return data;
}
function say(text) {
  document.querySelector('.msg')?.remove();
  main.prepend(el('div', { className: 'msg', role: 'alert', textContent: text }));
}
const attempt = (fn) => async (...a) => { try { await fn(...a); } catch (e) { say(e.message); } };

/* ---------- list ---------- */

function searchForm(value = '') {
  const input = el('input', { type: 'search', name: 'q', placeholder: 'Найти в документах', value });
  input.setAttribute('aria-label', 'Найти в документах');
  return el('form', { onsubmit: (e) => { e.preventDefault(); location.hash = input.value.trim() ? '#q=' + encodeURIComponent(input.value.trim()) : ''; } },
    input, el('button', { className: 'b', textContent: 'Найти' }));
}

function showList() {
  const input = el('input', { type: 'file', multiple: true, hidden: true, accept: '.pdf,.jpg,.jpeg,.png,.tif,.tiff,.bmp,.heic,.heif' });
  input.onchange = () => { send([...input.files]); input.value = ''; };
  const drop = el('label', { className: 'drop', tabIndex: 0 }, el('strong', { textContent: 'Перетащите сюда документы или нажмите, чтобы выбрать' }),
    el('span', { className: 'muted', textContent: 'PDF, сканы и фотографии страниц. Распознавание идёт на этом компьютере.' }), input);
  drop.onkeydown = (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); } };
  main.replaceChildren(el('div', { className: 'top' }, el('h1', { textContent: 'Мои документы' }), searchForm()), drop, el('div', { id: 'list' }),
    el('p', { className: 'muted' }, 'Когда вы спрашиваете о документах Claude, ему передаются найденные отрывки. ', el('a', { href: '/', textContent: 'Полная панель библиотеки' })));
  refresh();
}
let over;
addEventListener('dragover', (e) => { e.preventDefault(); document.querySelector('.drop')?.classList.add('over'); clearTimeout(over); over = setTimeout(() => document.querySelector('.drop')?.classList.remove('over'), 200); });
addEventListener('drop', (e) => { e.preventDefault(); if (document.querySelector('.drop')) send([...e.dataTransfer.files]); });

async function send(files) {
  const notes = [];
  for (const [i, f] of files.entries()) {
    if (f.size > 300 * 1024 * 1024) { notes.push(`«${f.name}» больше 300 МБ: разделите его на части.`); continue; }
    say(`Добавляю ${i + 1} из ${files.length}: ${f.name}`);
    try {
      const r = await api('/upload?name=' + encodeURIComponent(f.name), f);
      if (r.already) notes.push(`«${f.name}» уже есть в библиотеке под именем «${r.title}».`);
    } catch (e) { notes.push(`«${f.name}»: ${e.message}`); }
  }
  document.querySelector('.msg')?.remove();
  if (notes.length) say(notes.join(' '));
  refresh();
}

async function refresh() {
  clearTimeout(timer);
  const list = document.getElementById('list');
  if (!list) return;
  let docs;
  try { docs = await api(''); } catch (e) { say(e.message); return; }
  if (!list.isConnected) return;
  // a row with an open question about removal must not disappear under the hand
  if (!list.querySelector('.asking')) {
    list.replaceChildren(...docs.map(row));
    if (!docs.length) list.append(el('p', { className: 'muted', textContent: 'Документов пока нет.' }));
  }
  if (docs.some((d) => d.status === 'waiting' || d.status === 'reading')) timer = setTimeout(refresh, 2000);
}

function row(d) {
  const name = el('div', { className: 'name' }, el('b', { textContent: d.title }));
  const n = el('div', { className: 'doc' }, name);
  if (d.status === 'waiting') name.append(el('span', { className: 'muted', textContent: 'Ждёт очереди' }));
  if (d.status === 'reading') name.append(el('span', { className: 'muted', textContent: `Читаю: готово ${d.done} из ${d.total}` }), el('progress', { max: d.total || 1, value: d.done }));
  if (d.status === 'error') {
    name.append(el('span', { className: 'bad', textContent: d.error || 'Не получилось прочитать' }));
    n.append(button('Попробовать ещё раз', attempt(async () => { await api('/retry', { id: d.id }); refresh(); })));
  }
  if (d.status === 'ready') {
    const state = d.to_check ? el('span', { className: 'warn', textContent: `Проверить: ${places(d.to_check)}` })
      : el('span', { className: 'good', textContent: d.scans ? 'Спорных мест нет' : 'Готово' });
    name.append(el('span', { className: 'muted', textContent: pages(d.total) + ' · ' }), state);
    if (d.poor.length) name.append(el('div', { className: 'muted', textContent: `Плохое качество скана, страницы: ${d.poor.join(', ')}. Там стоит прочитать всё.` }));
    if (d.to_check) n.append(button('Проверить', () => { location.hash = `#doc=${d.id}&check=1`; }, 'main'));
    n.append(button('Открыть', () => { location.hash = `#doc=${d.id}`; }));
  }
  const del = button('Убрать', () => {
    n.classList.add('asking');
    del.replaceWith(el('span', {}, 'Убрать из библиотеки? '),
      button('Да, убрать', attempt(async () => { await api('/remove', { id: d.id }); n.remove(); refresh(); })),
      button('Нет', () => { n.replaceWith(row(d)); refresh(); }));
  }, 'link');
  if (d.status !== 'reading') n.append(del);
  return n;
}

/* ---------- search ---------- */

async function showSearch(q) {
  const out = el('div', {}, el('p', { className: 'muted', textContent: 'Ищу…' }));
  main.replaceChildren(el('div', { className: 'top' }, button('← Документы', () => { location.hash = ''; }), el('h1', { textContent: 'Поиск' }), searchForm(q)), out);
  const hits = await api('/search?q=' + encodeURIComponent(q));
  words = terms(q);
  out.replaceChildren(...hits.map((h) => el('div', { className: 'doc' },
    el('div', { className: 'name' }, el('b', { textContent: h.title }), marked(h.snippet.replace(/<[^>]+>/g, ''))),
    button('Открыть', () => { location.hash = `#doc=${h.id}&q=${encodeURIComponent(q)}`; }))));
  if (!hits.length) out.append(el('p', { textContent: 'Ничего не найдено. Попробуйте другие слова.' }));
}
// the stem is enough: endings change
const terms = (q) => (q.toLowerCase().replace(/ё/g, 'е').match(/[\p{L}\p{N}]{2,}/gu) || []).map((t) => (t.length > 5 ? t.slice(0, -2) : t));
const isHit = (text) => { const t = text.toLowerCase().replace(/ё/g, 'е'); return words.some((x) => t.includes(x)); };
function marked(text) {
  const n = el('span');
  for (const part of text.split(/(\s+)/)) n.append(part.trim() && isHit(part) ? el('mark', { textContent: part }) : part);
  return n;
}

/* ---------- one document ---------- */

async function showDoc(id, q, check) {
  main.replaceChildren(el('p', { className: 'muted', textContent: 'Открываю…' }));
  doc = await api('/item?id=' + encodeURIComponent(id));
  words = terms(q || '');
  skipped = new Set();
  pageNo = 1;
  if (words.length) {
    const found = doc.pages.findIndex((p) => isHit(p.kind === 'scan' ? p.lines.flat().map((w) => w.text).join(' ') : p.parts.map((x) => x[2]).join(' ')));
    pageNo = found + 1 || 1;
  }
  if (check) return next();
  drawPage();
}

function open_places() {
  const out = [];
  doc.pages.forEach((p, pi) => p.kind === 'scan' && p.lines.forEach((ln, li) => ln.forEach((w, wi) => { if ('why' in w) out.push({ p: pi, l: li, w: wi }); })));
  return out;
}
const key = (a) => `${a.p}.${a.l}.${a.w}`;

function drawPage() {
  const p = doc.pages[pageNo - 1];
  const left = open_places().length;
  const go = (n) => { pageNo = n; closeEditor(); drawPage(); scrollTo(0, 0); };
  const prev = button('‹', () => go(pageNo - 1)), nextB = button('›', () => go(pageNo + 1));
  prev.title = 'Предыдущая страница'; nextB.title = 'Следующая страница';
  prev.disabled = pageNo <= 1; nextB.disabled = pageNo >= doc.pages.length;
  const top = el('div', { className: 'top' },
    button('← Документы', () => { location.hash = ''; }), el('h1', { textContent: doc.title }),
    left ? button(`Проверить: ${places(left)}`, () => { skipped = new Set(); next(); }, 'main') : el('span', { className: 'good', textContent: 'Спорных мест нет' }),
    el('span', { className: 'row' }, prev, `${pageNo} из ${doc.total}`, nextB),
    el('a', { className: 'b', href: '/api/docs/original?id=' + doc.id, target: '_blank', textContent: 'Оригинал' }),
    el('a', { className: 'b', href: '/api/docs/text?id=' + doc.id, textContent: 'Скачать текст' }));

  const img = el('img', { src: `/api/docs/page?id=${doc.id}&no=${pageNo}&v=${doc.sha256.slice(0, 8)}`, alt: `Страница ${pageNo}` });
  const sheet = el('div', { className: 'sheet' }, img);
  const text = el('div', { className: 'text' });
  if (p.kind === 'scan') {
    if (p.unsure && left) text.append(el('p', { className: 'warn', textContent: 'Скан плохого качества: сверьте всю страницу, строки могли потеряться.' }));
    let lastTop = -1e9, para = null;
    p.lines.map((ln, li) => ({ ln, li })).filter(({ ln }) => ln.length).sort((a, b) => a.ln[0].box[1] - b.ln[0].box[1]).forEach(({ ln, li }) => {
      const [x0, y0, , y1] = ln[0].box;
      if (para && Math.abs(y0 - lastTop) < 0.5 * (y1 - y0)) {
        const gap = el('span', { className: 'gap' });
        // cells of one row from left to right
        const before = [...para.children].find((c) => +c.dataset.x > x0);
        gap.dataset.x = x0;
        fill(gap, ln, li);
        para.insertBefore(gap, before || null);
      } else {
        const first = el('span');
        first.dataset.x = x0;
        fill(first, ln, li);
        para = el('p', {}, first);
        text.append(para);
        lastTop = y0;
      }
    });
    if (!p.lines.length) text.append(el('p', { className: 'muted', textContent: 'На этой странице текст не найден.' }));
  } else {
    for (const [, , t] of p.parts) { const n = marked(t); text.append(el('p', {}, n)); if (t.startsWith('|')) n.style.whiteSpace = 'pre-wrap'; }
    if (!p.parts.length) text.append(el('p', { className: 'muted', textContent: 'На этой странице нет текста.' }));
  }
  main.replaceChildren(top, el('div', { className: 'view' }, sheet, text));
  select();

  function fill(box, ln, li) {
    ln.forEach((w, wi) => {
      const at = { p: pageNo - 1, l: li, w: wi };
      if (w.text || w.why) {
        const cls = 'w' + ('why' in w ? ' q' : w.checked ? ' ok' : '') + (isHit(w.text) ? ' hit' : '');
        const s = el('span', { className: cls, tabIndex: 0, textContent: w.text || '□', title: w.why || (w.checked ? 'Проверено' : 'Нажмите, чтобы исправить') });
        s.dataset.k = key(at);
        s.onclick = () => edit(at);
        s.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); edit(at); } };
        box.append(s, ' ');
      }
      if ('why' in w) {
        const [x0, y0, x1, y1] = w.box;
        const b = el('button', { type: 'button', className: 'box', title: w.why, onclick: () => edit(at) });
        b.style.cssText = `left:${100 * x0 / p.w}%;top:${100 * y0 / p.h}%;width:${100 * (x1 - x0) / p.w}%;height:${100 * (y1 - y0) / p.h}%`;
        b.dataset.k = key(at);
        sheet.append(b);
      }
    });
  }
}

function select() {
  document.querySelectorAll('.now').forEach((n) => n.classList.remove('now'));
  if (place) document.querySelectorAll(`[data-k="${key(place)}"]`).forEach((n) => { n.classList.add('now'); n.scrollIntoView({ block: 'center' }); });
}

function next() {
  const left = open_places();
  const at = left.find((a) => !skipped.has(key(a)));
  if (at) { pageNo = at.p + 1; place = at; drawPage(); return edit(at); }
  closeEditor();
  drawPage();
  say(left.length ? `Все места просмотрены, пропущено: ${left.length}.` : 'Готово: все спорные места проверены.');
}

function closeEditor() { place = null; editor.hidden = true; select(); }

function edit(at) {
  place = at;
  const p = doc.pages[at.p], w = p.lines[at.l][at.w];
  const canvas = el('canvas');
  const input = el('input', { type: 'text', value: w.text, spellcheck: false, autocomplete: 'off' });
  input.setAttribute('aria-label', 'Что написано на самом деле');
  const save = attempt(async (text) => {
    const { left } = await api('/correct', { id: doc.id, page: at.p, line: at.l, word: at.w, text });
    const checking = 'why' in w;
    w.text = text.trim(); w.checked = true; delete w.why;
    if (checking) return next();
    closeEditor(); drawPage();
    return left;
  });
  const row1 = el('div', { className: 'row' });
  if ('why' in w) {
    const variants = [...new Set([w.text, w.alt].filter(Boolean))];
    variants.forEach((v) => row1.append(button(variants.length > 1 ? v : 'Верно: ' + v, () => save(v), 'pick')));
    row1.append(button('Здесь ничего не написано', () => save('')));
    if (!w.text) row1.lastChild.remove();
  }
  const left = open_places().length;
  editor.firstElementChild.replaceChildren(
    el('div', { className: 'row' }, el('b', { textContent: w.why || 'Исправить слово' }), el('span', { className: 'muted', textContent: `Осталось: ${places(left)}` }),
      el('span', { style: 'flex:1' }), 'why' in w ? button('Пропустить', () => { skipped.add(key(at)); next(); }, 'link') : null, button('Закрыть', closeEditor, 'link')),
    canvas,
    ...('why' in w ? [el('div', { className: 'muted', textContent: 'Сравните с картинкой и нажмите правильный вариант или впишите свой:' })] : []),
    row1,
    el('form', { className: 'row', style: 'margin-top:10px', onsubmit: (e) => { e.preventDefault(); save(input.value); } }, input, el('button', { className: 'b main', textContent: 'Сохранить' })));
  editor.hidden = false;
  select();
  input.focus();
  input.select();
  crop(canvas, p, w, at.p + 1);
}

/** The place in the scan, enlarged, with its neighbours on the line. */
function crop(canvas, p, w, no) {
  const img = new Image();
  img.onload = () => {
    if (!canvas.isConnected) return;
    const r = devicePixelRatio || 1, cw = canvas.clientWidth, ch = canvas.clientHeight;
    canvas.width = cw * r; canvas.height = ch * r;
    const c = canvas.getContext('2d');
    const [x0, y0, x1, y1] = w.box, h = y1 - y0;
    const scale = Math.min(ch / (h * 2.4), (cw * 0.9) / (x1 - x0));
    const sw = cw / scale, sh = ch / scale;
    const sx = Math.max(0, Math.min(p.w - sw, (x0 + x1) / 2 - sw / 2)), sy = (y0 + y1) / 2 - sh / 2;
    c.scale(r * scale, r * scale);
    c.imageSmoothingQuality = 'high';
    c.drawImage(img, -sx, -sy);
    c.lineWidth = 3 / scale;
    c.strokeStyle = '#0070f3';
    c.strokeRect(x0 - sx - 4, y0 - sy - 4, x1 - x0 + 8, h + 8);
  };
  img.src = `/api/docs/page?id=${doc.id}&no=${no}&v=${doc.sha256.slice(0, 8)}`;
}

/* ---------- address ---------- */

const route = attempt(async () => {
  clearTimeout(timer);
  closeEditor();
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get('doc')) return showDoc(h.get('doc'), h.get('q'), h.get('check'));
  if (h.get('q')) return showSearch(h.get('q'));
  showList();
});
// the program closes itself when no page is open
setInterval(() => fetch('/api/docs/ping').catch(() => {}), 60000);
addEventListener('hashchange', route);
addEventListener('keydown', (e) => { if (e.key === 'Escape') closeEditor(); });
route();
